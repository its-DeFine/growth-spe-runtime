"""Replay and compatibility proof using the pinned Temporal SDK and local server."""

import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from conftest import CLONE, LAB, SHARED
from temporalio import activity
from temporalio.api.enums.v1 import EventType as Event
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

if not LAB:
    pytest.skip("shared Temporal lab assets are not installed", allow_module_level=True)

from contracts import STAGES
from fixture_port import RecordedModel
from support import approval, cycle_input, cycle_worker, local_server, review_at, set_run_env, start_cycle

from ab_fixture import pin, verifier
from spe_runtime.v2.native_state import decode, wire_json
from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker, make_worker, start_workload
from spe_runtime.v2.native_workflow import Response, SPEWorkflow
from spe_runtime.v2.receipt_verifier import build_final_review_graph
from spe_runtime.v2.review_authority import InterruptBinding

CHILD_STARTED = Event.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED


@asynccontextmanager
async def process(*args, log, env=None):
    with log.open("ab") as output:
        child = await asyncio.create_subprocess_exec(*args, stdout=output, stderr=output, env=env)
        try:
            yield child
        finally:
            if child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), timeout=5)
                except TimeoutError:
                    child.kill()
                    await child.wait()


def test_pending_flat_runs_resume_on_current_v2_and_duplicate_delivery_commits_once(tmp_path):
    set_run_env(tmp_path)
    old = tmp_path / "73bde03"
    old.mkdir()
    commit = "73bde03cd712c8da75d748e57fc9b89bf5b66552"
    archive = os.environ.get("SPE_AB_BASELINE_ARCHIVE")
    baseline = Path(archive).read_bytes() if archive else subprocess.check_output(
        ["git", "archive", commit], cwd=CLONE
    )
    with tarfile.open(fileobj=io.BytesIO(baseline)) as stream:
        assert stream.pax_headers.get("comment") == commit
        stream.extractall(old, filter="data")
    env_vars = {**os.environ, "PYTHONPATH": os.pathsep.join((str(old / "src"), str(SHARED)))}
    queue = "b2-old-pending"

    async def pending_review(handle, stage):
        return await asyncio.wait_for(review_at(handle, stage, rpc_timeout=timedelta(seconds=15)), timeout=40)

    async def approve_stage(handle, index):
        answer = approval(await pending_review(handle, STAGES[index]), index)
        await handle.signal("review", answer)
        await handle.signal("review", answer)

    async def scenario():
        async with local_server(tmp_path, port=7233) as env:
            pending = []
            for version in (1, 2):
                async with process(
                    sys.executable, str(old / "ab_worker.py"), "--address", "127.0.0.1:7233",
                    "--task-queue", queue, "--version", str(version),
                    log=tmp_path / f"baseline-v{version}.log", env=env_vars,
                ):
                    handle = await start_cycle(env.client, queue)
                    for index in (0, 1):
                        await approve_stage(handle, index)
                    before = await pending_review(handle, "plan")
                    # The exact run is still blocked when the old process stops.
                    assert before["stage"] == "plan"
                    history = await handle.fetch_history()
                    pending.append((handle, history.run_id, version, approval(before, 2)))

            current_env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(CLONE / "src"), str(SHARED)))}
            journal = ActivityJournal(tmp_path / "activity-journal.db")
            async with process(
                sys.executable, str(CLONE / "ab_worker.py"), "--address", "127.0.0.1:7233",
                "--task-queue", queue, "--version", "2",
                log=tmp_path / "current-v2.log", env=current_env,
            ):
                for handle, run_id, version, answer in pending:
                    start_options = {
                        "id": handle.id,
                        "task_queue": queue,
                        "id_reuse_policy": WorkflowIDReusePolicy.REJECT_DUPLICATE,
                    }
                    with pytest.raises(WorkflowAlreadyStartedError):
                        await env.client.start_workflow("spe.ab.cycle", cycle_input(handle.id), **start_options)
                    await handle.signal("review", answer)
                    await handle.signal("review", answer)
                    result = await asyncio.wait_for(handle.result(), timeout=25)
                    assert result["version"] == version and set(result["committed"]) == set(STAGES)
                    history = await handle.fetch_history()
                    assert history.run_id == run_id
                    assert not any(event.event_type == CHILD_STARTED for event in history.events)
                    assert not any(
                        event.HasField("marker_recorded_event_attributes")
                        and b"spe-cycle-child-stages" in event.marker_recorded_event_attributes.SerializeToString()
                        for event in history.events
                    )
                    with pytest.raises(WorkflowAlreadyStartedError):
                        await env.client.start_workflow("spe.ab.cycle", cycle_input(handle.id), **start_options)
                    with closing(journal.connect()) as db:
                        effects = db.execute(
                            "SELECT stage, digest FROM effects WHERE operation=?", (handle.id,)
                        ).fetchall()
                    assert len(effects) == 3 and dict(effects) == result["committed"]
                    observed = [json.loads(line) for line in (tmp_path / "effects.ndjson").read_text().splitlines()]
                    assert [row["stage"] for row in observed if row["workflow_id"] == handle.id] == list(STAGES)
                    print(f"73bde03 V{version} resumed on current V2: same run, inline, three single commits")

    asyncio.run(scenario())


class CountedModel(RecordedModel):
    def __init__(self, run_dir):
        super().__init__()
        self.invocations = run_dir / "target-model-invocations.txt"

    def invoke(self, call, request):
        if call.role == "desk_analyst" and request.get("desk") == "livepeer":
            with self.invocations.open("a") as out:
                out.write(call.call_id + "\n")
                out.flush()
                os.fsync(out.fileno())
        return super().invoke(call, request)


async def crash_worker(address, run_dir):
    peers_done = threading.Condition()
    finished = set()

    def wrap_step(request, step):
        if not request.step.startswith("desk/"):
            return step

        def run(values, runtime):
            if request.step == "desk/livepeer":
                # Isolate the fault: let every peer finish its model work before killing the process.
                with peers_done:
                    assert peers_done.wait_for(lambda: len(finished) == 3, timeout=4)
                result = step(values, runtime)
                # Verify the recording replied successfully, but do not return to journal.run.
                if result.get("desk_results") and activity.info().attempt == 1:
                    os.kill(os.getpid(), signal.SIGKILL)
                return result

            result = step(values, runtime)
            with peers_done:
                finished.add(request.step)
                peers_done.notify_all()
            return result

        return run

    client = await Client.connect(address)
    worker, _ = cycle_worker(
        client, run_dir, "b2-model-kill", model_for=lambda _: CountedModel(run_dir), wrap_step=wrap_step,
    )
    await worker.run()


def test_worker_kill_after_model_reply_before_journal_does_not_resend(tmp_path):
    set_run_env(tmp_path)
    target = tmp_path / "target-model-invocations.txt"

    async def scenario():
        async with local_server(tmp_path) as env:
            async with process(sys.executable, __file__, env.client.service_client.config.target_host, str(tmp_path),
                               log=tmp_path / "killed-worker.log") as worker:
                handle = await start_cycle(env.client, "b2-model-kill")
                assert await asyncio.wait_for(worker.wait(), timeout=25) == -signal.SIGKILL
            call_id, = target.read_text().splitlines()
            child = env.client.get_workflow_handle(f"{handle.id}/edition")
            history = await child.fetch_history()
            key = sha256(wire_json(("default", child.id, history.run_id, "desk:livepeer")).encode()).hexdigest()
            replacement, journal = cycle_worker(
                env.client, tmp_path, "b2-model-kill", model_for=lambda _: CountedModel(tmp_path),
            )
            import sqlite3

            from spe_runtime.contracts import digest
            ledger = tmp_path / "state" / digest(handle.id) / "model-edition.db"
            with closing(sqlite3.connect(ledger)) as db:
                row = db.execute("SELECT usage, response FROM calls WHERE id=?", (call_id,)).fetchone()
            assert row and all(row), "model reply must survive the process kill"
            with closing(journal.connect()) as db:
                assert not db.execute("SELECT 1 FROM steps WHERE id=?", (key,)).fetchone()
            async with replacement:
                for index, stage in enumerate(STAGES):
                    review = await asyncio.wait_for(
                        review_at(handle, stage, rpc_timeout=timedelta(seconds=15)), timeout=30,
                    )
                    await handle.signal("review", approval(review, index))
                result = await asyncio.wait_for(handle.result(), timeout=25)
                assert set(result["committed"]) == set(STAGES) and not result["failures"]
            assert target.read_text().splitlines() == [call_id]
            with closing(journal.connect()) as db:
                assert db.execute("SELECT count(*) FROM steps WHERE id=?", (key,)).fetchone() == (1,)
            attempts = [json.loads(line) for line in (tmp_path / "attempts.ndjson").read_text().splitlines()]
            assert [r["attempt"] for r in attempts if r["desk"] == "livepeer"] == [1, 2]
            print("SIGKILL recovery PASS: one adapter invocation, durable reply, one journal row after retry")

    asyncio.run(scenario())


def test_standalone_native_human_approval_update_accepts_signed_receipt(tmp_path):
    binding = InterruptBinding(
        workflow_version="b2-test", task_id="task", revision_id="rev", operation_id="update",
        artifact_digest=pin("artifact").sha256, kind="report", policy_digest=pin("policy").sha256,
    )
    journal = ActivityJournal(tmp_path / "update-journal.db")
    workload = build_final_review_graph(verifier(journal.receipt_ledger("standalone")), binding)

    async def await_pending(handle):
        while not (gate := await handle.query(SPEWorkflow.pending)):
            await asyncio.sleep(.05)
        return gate

    async def scenario():
        async with local_server(tmp_path) as env:
            worker = make_worker(env.client, "b2-update", ActivityWorker(journal, {"test": workload}))
            async with worker:
                handle = await start_workload(env.client, "b2-update", "b2-update", "test", workload, {})
                gate = await asyncio.wait_for(await_pending(handle), timeout=15)
                assert gate.channel == "human_approval"
                answer = approval({"binding": gate.payload["binding"], "stage": "edition"}, 0)
                await handle.execute_update(SPEWorkflow.human_approval, Response(
                    gate.token, {"decision": answer["decision"], "envelope": answer["envelope_json"]},
                ))
                result = decode(await asyncio.wait_for(handle.result(), timeout=15))
                assert result["decision"] == "approve" and result["applied"] == 1
                assert len(journal.receipt_ledger("standalone").records()) == 1
                print("Native Update PASS: signed approval applied and consumed once")

    asyncio.run(scenario())


if __name__ == "__main__":
    asyncio.run(crash_worker(sys.argv[1], Path(sys.argv[2])))
