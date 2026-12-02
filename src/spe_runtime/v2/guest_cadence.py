"""The guest's native Temporal clock for the ordinary, private three-stage edition."""

import argparse
import asyncio
import json
import os
import signal
import socket
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from temporalio import activity
from temporalio.client import (
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleCalendarSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleRange,
    ScheduleSpec,
    ScheduleState,
)
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.worker import Worker

from . import edition_progress
from .edition_clock import ADVANCE, DAILY, EditionClock
from .live_cycle import RunnerBusy, load_cycle, read, runner_lease, scheduled_terminal
from .private_context import external_location
from .qualified_worker import private_dir, write_immutable
from .runtime_config import Server

CATCHUP = timedelta(hours=2)


def default_anchor():
    now = datetime.now(UTC)
    today = datetime.combine(now.date(), time(17), UTC)
    return today if today > now else today + timedelta(days=1)


def utc_anchor(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0) or stamp.time() != time(17):
        raise ValueError("Use a dated anchor at exactly 17:00 UTC.")
    return stamp


class EditionDriver:
    def __init__(self, template):
        self.template = template.resolve()
        external_location(self.template)
        self.config = read(self.template)
        self.state = self.template.parent / self.config["state_dir"]
        external_location(self.state)
        private_dir(self.state)

    def reserve(self, slot, window):
        """The slot binding survives lost activity responses, worker replacement and later editions."""
        from ..source_catalog import DEFAULT_CATALOG

        key = window.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        record = private_dir(self.state / "cadence-slots") / (key + ".txt")
        with runner_lease(self.state):
            if record.exists():
                return record.read_text()
            if datetime.now(UTC) - slot > CATCHUP:
                return None
            path = self.state / "current.json"
            current = read(path) if path.exists() else {}
            if current.get("finished") and not scheduled_terminal(current):
                raise ValueError("Previous edition requires inspection.")
            if not current or current.get("finished"):
                current = load_cycle(self.state, new=bool(current), private_v1=True,
                                     source_catalog=self.config.get("source_catalog", DEFAULT_CATALOG))
            cycle = current["cycle"]
            write_immutable(record, cycle.encode())
            return cycle

    @activity.defn(name=ADVANCE)
    async def advance(self, slot: str, window: str) -> dict:
        try:
            cycle = self.reserve(datetime.fromisoformat(slot), datetime.fromisoformat(window))
        except RunnerBusy:
            # An independently launched runner holds the ordinary state. Never replace it.
            return {"status": "runner_busy", "slot": slot}
        except (KeyError, OSError, ValueError):
            raise ApplicationError("Edition reservation needs inspection.", non_retryable=True) from None
        if cycle is None:
            return {"status": "missed_slot", "slot": slot}
        current = read(self.state / "current.json")
        if current["cycle"] != cycle:
            return {"status": "already_processed", "slot": slot, "cycle": cycle}
        receiver, sender = socket.socketpair(type=socket.SOCK_DGRAM)
        with receiver, sender:
            receiver.setblocking(False)
            sender.setblocking(False)
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "spe_runtime.v2.live_cycle", "--config", str(self.template),
                "--v1", "--expected-cycle", cycle, "--progress-fd", str(sender.fileno()),
                pass_fds=(sender.fileno(),), start_new_session=True,
            )
            try:
                return await self.monitor(child, receiver, cycle, slot)
            finally:
                if child.returncode is None:
                    os.killpg(child.pid, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(child.wait(), 5)
                    except TimeoutError:
                        os.killpg(child.pid, signal.SIGKILL)
                        await child.wait()

    async def monitor(self, child, receiver, cycle, slot):
        status = {"cycle": cycle, "stage": None, "operation": "reserved", "agent_role": None}
        scope = active_row = reason = None
        seen = set()
        info = activity.info()
        handle = activity.client().get_workflow_handle(info.workflow_id, run_id=info.workflow_run_id)
        while True:
            while True:
                try:
                    event = json.loads(receiver.recv(2048))
                except BlockingIOError:
                    break
                if "stage" in event:
                    if event["stage"] != status["stage"]:
                        scope = None
                    status.update(stage=event["stage"], agent_role=None, desk=None)
                    active_row = None
                    milestone = (event["stage"], event["operation"])
                    if milestone not in seen:
                        seen.add(milestone)
                        try:
                            await handle.signal(EditionClock.milestone, args=milestone, rpc_timeout=timedelta(seconds=2))
                        except RPCError:
                            pass  # The heartbeat and terminal result still report the observed state.
                if "reason" in event:
                    # A native stage may subsequently report only a generic stopped state.
                    reason = reason or event["reason"]
                if "active_row" in event:
                    active_row = event["active_row"]
                    if active_row is not None:
                        reason = None
                if "scope" in event:
                    scope = event["scope"]
                status.update((k, event[k]) for k in ("operation", "agent_role", "desk") if k in event)
            status["calls"] = edition_progress.counts(self.state, scope,
                                                    active_row if child.returncode is None else None)
            if child.returncode is not None:
                if child.returncode:
                    status["reason"] = reason or "stage_error_needs_inspection"
                    raise ApplicationError(
                        f"{status['stage'] or 'edition'} / {status['operation']}: {status['reason'].replace('_', ' ')}",
                        status, non_retryable=True,
                    )
                return {"status": "completed", "slot": slot, "cycle": cycle, "progress": status}
            activity.heartbeat(dict(status))
            try:
                await asyncio.wait_for(child.wait(), 2)
            except TimeoutError:
                continue


async def register(client, queue, anchor=None):
    name = queue + "-cadence-v1"
    first = anchor or default_anchor()
    expected = Schedule(
        action=ScheduleActionStartWorkflow(EditionClock.run, first.isoformat(), id=name, task_queue=name),
        spec=ScheduleSpec(calendars=[ScheduleCalendarSpec(hour=[ScheduleRange(17)])],
                          start_at=first, time_zone_name="UTC"),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=CATCHUP, pause_on_failure=True),
        state=ScheduleState(paused=True, note="Awaiting activation"),
    )
    try:
        handle = await client.create_schedule(name, expected)
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(name)
    actual = (await handle.describe()).schedule
    action = actual.action
    if (not isinstance(action, ScheduleActionStartWorkflow) or action.workflow != DAILY or action.id != name
            or action.task_queue != name or len(action.args) != 1 or actual.policy != expected.policy):
        raise ValueError("Existing schedule target or policy differs. Inspect its saved definition.")
    saved, = await client.data_converter.decode(action.args)
    first = utc_anchor(saved)
    if ((anchor and first != anchor) or actual.spec.start_at != first or actual.spec.end_at
            or actual.spec.time_zone_name != "UTC" or actual.spec.intervals or actual.spec.cron_expressions
            or actual.spec.skip or actual.spec.jitter or len(actual.spec.calendars) != 1):
        raise ValueError("Existing schedule timing differs. Inspect its saved definition.")
    calendar, = actual.spec.calendars
    for field in ("second", "minute", "hour", "day_of_month", "month", "year", "day_of_week"):
        if tuple(getattr(calendar, field)) != tuple(getattr(expected.spec.calendars[0], field)):
            raise ValueError("Existing daily clock differs. Inspect its saved definition.")
    print(f"Schedule {name}, first edition anchor {first.isoformat()}, paused={actual.state.paused}", flush=True)
    return handle


async def serve(template, anchor):
    driver = EditionDriver(template)
    server = Server.model_validate(driver.config["server"])
    if server.auth != "local-dev":
        raise ValueError("The guest edition clock requires its dedicated loopback Temporal service.")
    client = await server.connect()
    schedule = await register(client, server.task_queue, anchor)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    async with Worker(client, task_queue=schedule.id, workflows=[EditionClock], activities=[driver.advance],
                      max_heartbeat_throttle_interval=timedelta(seconds=5)):
        await stopped.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--anchor", type=utc_anchor, help="First edition date at 17:00 UTC")
    args = parser.parse_args()
    os.umask(0o077)
    asyncio.run(serve(args.config, args.anchor))


if __name__ == "__main__":
    main()
