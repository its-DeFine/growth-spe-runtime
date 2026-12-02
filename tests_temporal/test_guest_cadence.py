"""A disposable native Schedule, the guest service executable and the ordinary stage worker."""

import asyncio
import json
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec
from temporalio.testing import WorkflowEnvironment
from test_goals_budget import configure_first_cycle, first_cycle_inputs
from test_live_cycle import snapshot
from test_qualified_worker import authority  # noqa: F401

from spe_runtime.public_sources import ENDPOINTS
from spe_runtime.v2 import guest_cadence as clock
from spe_runtime.v2 import live_cycle
from spe_runtime.v2.contracts import Pin


def reserve_next(driver, previous_window):
    next_slot = previous_window + timedelta(days=3)

    class FixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return next_slot.astimezone(tz)

    with patch.object(clock, "datetime", FixtureDateTime), patch.object(live_cycle, "datetime", FixtureDateTime):
        return driver.reserve(next_slot, next_slot)


def test_retained_cycle_and_duplicate_edition_window(tmp_path):
    template = tmp_path / "runtime.json"
    template.write_text(json.dumps({"state_dir": "state"}))
    driver = clock.EditionDriver(template)
    now = datetime.now(UTC)
    path = driver.state / "current.json"
    live_cycle.save(path, {"cycle": "held-fixture", "started": (now - timedelta(days=2)).isoformat()})
    assert driver.reserve(now, now) == "held-fixture"
    assert live_cycle.read(path)["cycle"] == "held-fixture"
    live_cycle.save(path, {**live_cycle.read(path), "finished": "approved"})
    saved = {"sha256": "a" * 64}
    live_cycle.save(driver.state / "approved-edition.json", saved)
    assert driver.reserve(now, now) == "held-fixture"
    assert driver.reserve(now - timedelta(days=3), now - timedelta(days=3)) is None
    next_cycle = reserve_next(driver, now)
    assert next_cycle != "held-fixture" and live_cycle.read(path)["cycle"] == next_cycle
    assert driver.reserve(now, now) == "held-fixture"
    assert live_cycle.read(driver.state / "approved-edition.json") == saved
    for unresolved in ("knowledge: no signed output", "knowledge: rejected"):
        live_cycle.save(path, {**live_cycle.read(path), "finished": unresolved})
        with pytest.raises(ValueError, match="requires inspection"):
            reserve_next(driver, now + timedelta(days=3))
        assert live_cycle.read(path)["cycle"] == next_cycle


def fixture_model(tmp):
    # All model subprocesses in this isolated guest use this local synthetic executable.
    folder = tmp / "bin"
    folder.mkdir()
    binary = folder / "codex"
    binary.write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
req=json.loads(sys.stdin.read().split("\\n",1)[1])
if req.get("desk") == "spe":
    body = {{"fact_ids":[]}}
elif "desk" in req:
    body = {{"result": {{"desk":req["desk"],"coverage":{{"scope":"fixture","status":"partial","missing":["history"]}},
             "fact_ids":[],"proposals":[]}}, "returns":[]}}
elif "artifact_digest" in req:
    body = {{"outcome":"pass","findings":[]}}
elif "bundle" in req:
    body = {{"ideas":[]}}
elif "ideas" in req:
    body = {{"idea_ids":[]}}
else:
    raise ValueError("unexpected fixture call")
with Path({str(tmp / 'calls')!r}).open("a") as f:
    print(req.get("desk") or req.get("task") or "review",file=f)
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":json.dumps(body)}}}}))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":30,"output_tokens":12}}}}))
""")
    binary.chmod(0o700)
    return folder


@pytest.mark.skipif(not shutil.which("temporal"), reason="requires the installed Temporal CLI")
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_native_tick_preserves_real_pending_review_across_guest_worker_restart(tmp_path, authority, decision):  # noqa: F811
    cli = shutil.which("temporal")
    template = configure_first_cycle(tmp_path, authority)
    state = live_cycle.private_dir(template.parent / "state")
    config = live_cycle.read(template)
    config.update(source_catalog="livepeer-7", private_context_file="context.json")
    packet = template.parent / "context.json"
    packet.write_text(json.dumps({"context_id":"synthetic", "context_version":"1", "classification":"private",
                                  "sources":[{"id":"fixture"}], "premises":["Use the fixture inputs."]}))
    packet.chmod(0o600)
    folder = fixture_model(tmp_path)
    service_env = {**os.environ, "PATH": str(folder) + ":/usr/bin:/bin"}
    first_cycle_inputs(template, (authority[0] + timedelta(days=2)).isoformat())
    current = live_cycle.load_cycle(state, private_v1=True)
    live_cycle.bind_cycle_context(template, config, state, current)
    manifest = live_cycle.knowledge(state, current["cycle"],
                                    [snapshot(k, authority[0]) for k in ENDPOINTS], ("test-issuer",),
                                    private_context=Pin.model_validate(current["private_context"]))
    live_cycle.admit(template.parent, config, current, manifest)
    live_cycle.save(state / "approved-edition.json", manifest.prior_edition.model_dump())

    async def run():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli, ip="127.0.0.1") as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            live_cycle.save(template, config)
            name = config["server"]["task_queue"] + "-cadence-v1"
            service = None
            private_log = tmp_path / "service.log"

            async def start():
                with private_log.open("a") as output:
                    return await asyncio.create_subprocess_exec(sys.executable, "-m", "spe_runtime.v2.guest_cadence",
                                "--config", str(template), env=service_env, stdout=output, stderr=output)

            async def until(check, seconds=45):
                async with asyncio.timeout(seconds):
                    while True:
                        if service.returncode is not None:
                            pytest.fail(private_log.read_text())
                        value = await check()
                        if value:
                            return value
                        await asyncio.sleep(.15)

            async def registered():
                return name in private_log.read_text()

            async def pending():
                return next(state.glob("reports/*/pending-review.json"), None)

            async def overlapped():
                return (await rehearsal.describe()).info.num_actions_skipped_overlap

            try:
                service = await start()
                await until(registered)
                installed = await env.client.get_schedule_handle(name).describe()
                assert installed.schedule.state.paused and installed.info.next_action_times
                # Only this disposable schedule compresses days into seconds. Leave the installed policy intact.
                anchor = datetime.now(UTC) - timedelta(seconds=1)
                rehearsal = await env.client.create_schedule("rehearsal-clock", Schedule(
                    action=ScheduleActionStartWorkflow(clock.EditionClock.run, anchor.isoformat(),
                                                       id="rehearsal-tick", task_queue=name),
                    spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=2))]),
                    policy=installed.schedule.policy,
                ))
                path = await until(pending)
                held = live_cycle.read(path)
                await until(overlapped)
                action, = (await rehearsal.describe()).info.running_actions
                calls_before = (tmp_path / "calls").read_text()
                service.terminate()
                await asyncio.wait_for(service.wait(), 15)
                path.unlink()
                service = await start()
                await until(pending, 65)
                assert live_cycle.read(path) == held
                assert (await rehearsal.describe()).info.running_actions == [action]
                assert live_cycle.read(state / "current.json")["cycle"] == current["cycle"]
                assert (tmp_path / "calls").read_text() == calls_before
                await rehearsal.pause(note="Fixture complete")
                assert (await rehearsal.describe()).schedule.state.paused
                # The disposable signer represents an explicit fixture reviewer at the recovered gate.
                review = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "spe_runtime.v2.review_form", "--action", decision,
                    "--config", str(template.with_name("active.json")), "--pending", str(path), "--cli",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                output, _ = await asyncio.wait_for(review.communicate((decision + "\n").encode()), 25)
                assert review.returncode == 0, output.decode()
                tick = env.client.get_workflow_handle(action.workflow_id, run_id=action.first_execution_run_id)
                outcome = await asyncio.wait_for(tick.result(), 30)
                assert outcome["status"] == "completed" and outcome["cycle"] == current["cycle"]
                closed = live_cycle.read(state / "current.json")
                parent = live_cycle.read(state / "approved-edition.json")
                if decision == "reject":
                    assert closed["finished"] == "knowledge: rejected" and closed["rejection_receipt"]
                    assert set(closed["stages"]) == {"knowledge"}
                    assert parent == manifest.prior_edition.model_dump()
                else:
                    assert closed["finished"] == "no new opportunities"
                driver = clock.EditionDriver(template)
                assert driver.reserve(datetime.now(UTC), anchor) == current["cycle"]
                next_cycle = reserve_next(driver, anchor)
                assert next_cycle != current["cycle"] and live_cycle.read(state / "approved-edition.json") == parent
                sys.stdout.write(f"Natural tick {action.workflow_id} / {action.first_execution_run_id}; "
                                 f"same signed-review binding after service replacement; "
                                 f"{len(calls_before.splitlines())} fixture model calls unchanged. "
                                 f"Explicit fixture {decision} closed the edition; next window retained its parent.\n")
            except Exception:
                print(private_log.read_text())
                raise
            finally:
                if service and service.returncode is None:
                    service.terminate()
                    await asyncio.wait_for(service.wait(), 15)

    asyncio.run(run())
