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
from uuid import NAMESPACE_URL, uuid5

from temporalio import activity
from temporalio.api.common.v1 import Payloads, WorkflowExecution
from temporalio.api.workflowservice.v1 import SignalWorkflowExecutionRequest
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
from .edition_clock import ADVANCE, DAILY, UPDATE, EditionClock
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
        scope = reason = reason_role = None
        active_rows = {}
        visited_scopes = set()
        seen = set()
        info = activity.info()
        client = activity.client()

        async def publish(key, message):
            if key in seen:
                return
            # The service deduplicates this logical signal even if a replacement worker resends it.
            request = SignalWorkflowExecutionRequest(
                namespace=client.namespace, workflow_execution=WorkflowExecution(
                    workflow_id=info.workflow_id, run_id=info.workflow_run_id),
                identity=client.identity, signal_name=UPDATE,
                request_id=str(uuid5(NAMESPACE_URL, f"{info.workflow_run_id}/{key}")),
                input=Payloads(payloads=await client.data_converter.encode([message])),
            )
            try:
                await client.workflow_service.signal_workflow_execution(request, retry=True, timeout=timedelta(seconds=2))
            except RPCError:
                return  # Reporting cannot change the result of the edition.
            seen.add(key)
            status["summary"] = message

        while True:
            while True:
                try:
                    event = json.loads(receiver.recv(2048))
                except BlockingIOError:
                    break
                if "stage" in event:
                    if event["stage"] != status["stage"]:
                        scope = reason = reason_role = None
                    status.update(stage=event["stage"], agent_role=None, desk=None)
                if "milestone" in event:
                    await publish(event["milestone"], event["summary"])
                if event.get("no_shortlist"):
                    status["no_shortlist"] = True
                if "scope" in event:
                    scope = event["scope"]
                    visited_scopes.add(scope)
                if "reason" in event and reason is None:
                    # A later generic stage error must preserve the physical sender's failure and role.
                    reason = event["reason"]
                    reason_role = event.get("agent_role", status.get("agent_role"))
                if "active_row" in event:
                    rows = active_rows.setdefault(scope, {})
                    actor = {k: event.get(k) for k in ("agent_role", "desk")}
                    if event["active_row"] is not None:
                        rows[event["active_row"]] = actor
                    elif "finished_row" in event:
                        rows.pop(event["finished_row"], None)
                    else:
                        # Older (serialized) children finish without a row ID.
                        matches = [rowid for rowid, previous in rows.items() if previous == actor]
                        if len(matches) == 1:
                            rows.pop(matches[0])
                status.update((k, event[k]) for k in ("operation", "agent_role", "desk") if k in event)
            calls = edition_progress.counts(self.state, scope, active_rows.get(scope) if child.returncode is None else None,
                                            include_agents=True, supervisor_scopes=visited_scopes)
            if calls is not None:
                for key, message in calls.pop("supervisor_updates", ()):
                    await publish(key, message)
            status["active_agents"] = calls.pop("active_agents") if calls is not None else None
            status["calls"] = calls
            agents = status["active_agents"] or []
            if len(agents) == 1:
                status.update(agents[0])
            elif len(agents) > 1:
                roles = {agent["agent_role"] for agent in agents}
                status.update(agent_role=next(iter(roles)) if len(roles) == 1 else None, desk=None)
                if (status["stage"] == "opportunity" and calls["in_flight"] == 3
                        and roles == {"capability_scout", "buyer_scout", "market_transfer_scout"}):
                    await publish("opportunity/parallel", "Three Opportunity scouts are running at the same time.")
                if (status["stage"] == "knowledge" and calls["in_flight"] == 4
                        and {agent["desk"] for agent in agents} == edition_progress.DESKS):
                    await publish("knowledge/parallel", "Four Knowledge desks are running at the same time.")
            for index, replacement in enumerate((status["calls"] or {}).get("research_replacements", ())):
                if replacement["status"] == "accepted_measured_output":
                    role = (replacement["agent_role"] or "model").replace("_", " ")
                    message = (f"This edition accepted the {role} replacement reply. "
                               f"The first check refused it for exceeding the output limit. "
                               f"It used {replacement['measured_tokens']:,} measured tokens within its reservation. "
                               f"The earlier call still holds {replacement['original_tokens_held']:,} tokens "
                               "because its usage is unknown.")
                    await publish(f"{scope}/replacement/{index}/accepted-output", message)
                elif replacement["status"] == "completed":
                    message = "The authorized replacement call returned a reply."
                    if (measured := replacement["measured_tokens"]) is not None:
                        message += f" It used {measured} measured tokens."
                    message += f" The original call still holds {replacement['original_tokens_held']} tokens with unknown usage."
                    await publish(f"{scope}/replacement/{index}/completed", message)
            if child.returncode is not None:
                if child.returncode:
                    status["reason"] = reason or "stage_error_needs_inspection"
                    if reason_role:
                        status["agent_role"] = reason_role
                    await publish("stopped", edition_progress.stop_summary(status))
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
