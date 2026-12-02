"""Run the shared matrix against the child topology and retain the focused B2 evidence."""

import asyncio
import difflib
import json
import signal
import sys
from pathlib import Path
from types import ModuleType
from urllib.parse import quote
from urllib.request import urlopen

from contracts import STAGES
from temporalio.api.enums.v1 import EventType as Event
from temporalio.api.enums.v1 import RetryState
from temporalio.client import WorkflowExecutionStatus

SHARED = Path(__file__).resolve().parent.parent / "shared"


def shared_suite(output):
    """Run the shared assertions and add the lane's focused cases before teardown."""
    path = SHARED / "suite.py"
    original = path.read_text()
    anchor = 'await self.case("history replay and V1 to V2", self.versioning)'
    if original.count(anchor) != 1:
        raise RuntimeError(f"Shared harness changed: {anchor}")
    text = original.replace(anchor, anchor + "\n            await self.focused()")
    (output / "shared-observer.diff").write_text("".join(difflib.unified_diff(
        original.splitlines(keepends=True), text.splitlines(keepends=True),
        fromfile=str(path), tofile="B2 shared observer",
    )))
    module = ModuleType("b2_shared_suite")
    module.__file__ = str(path)
    exec(compile(text, str(path), "exec"), module.__dict__)  # noqa: S102
    return module


def read_ui_history(url):
    with urlopen(url, timeout=2) as response:
        return json.load(response)


def adapted_suite(shared):
    class B2Suite(shared.Suite):
        def edition(self, handle):
            return self.client.get_workflow_handle(f"{handle.id}/edition")

        async def wait_for_desks(self, handle):
            attempts = await super().wait_for_desks(handle)
            for workflow_id in {row["workflow_id"] for row in attempts}:
                release = self.output / f"{workflow_id}.release"
                release.parent.mkdir(parents=True, exist_ok=True)
            return attempts

        async def child_tree(self):
            handle, _ = await self.start("child-tree")
            await self.finish_report(handle)
            history = await handle.fetch_history()
            started = [e.child_workflow_execution_started_event_attributes.workflow_execution
                       for e in history.events if e.event_type == Event.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED]
            assert [child.workflow_id for child in started] == [f"{handle.id}/{stage}" for stage in STAGES]
            ui_history = f"{shared.UI}api/v1/namespaces/default/workflows/{quote(handle.id, safe='')}/history"
            body = await asyncio.to_thread(read_ui_history, ui_history)
            (self.output / "relationships-ui-history.json").write_text(json.dumps(body, indent=2))
            from_ui = [e["childWorkflowExecutionStartedEventAttributes"]["workflowExecution"]["workflowId"]
                       for e in body["history"]["events"]
                       if "childWorkflowExecutionStartedEventAttributes" in e]
            assert from_ui == [child.workflow_id for child in started]
            for stage, child in zip(STAGES, started):
                child_handle = self.client.get_workflow_handle(child.workflow_id, run_id=child.run_id)
                desc = await child_handle.describe()
                assert desc.parent_id == handle.id
                assert desc.status == WorkflowExecutionStatus.COMPLETED
                assert await desc.static_summary() == f"SPE {stage}"
                (self.output / f"child-{stage}.history.json").write_text(
                    (await child_handle.fetch_history()).to_json(),
                )
            return {"parent": handle.id, "children": from_ui, "ui_history": ui_history}

        async def cancel(self, handle):
            await super().cancel(handle)
            spans = await self.rows("phoenix-spans.ndjson", handle)
            traces = {span["trace_id"] for span in spans}
            assert len(traces) == 1, traces
            ids = {span["span_id"] for span in spans}
            orphaned = [span["name"] for span in spans if span["parent_id"] and span["parent_id"] not in ids]
            assert not orphaned, f"Orphaned spans: {orphaned}"
            assert [span["name"] for span in spans if span["parent_id"] is None] == ["spe.cycle"]
            assert any(span["name"] == "spe.stage" for span in spans)
            activities = [span for span in spans if span["attributes"].get("temporal.activity_id")]
            assert activities
            history = (await handle.fetch_history()).events
            assert any(e.event_type == Event.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_CANCELED for e in history[:-1])
            child = self.edition(handle)
            assert (await child.describe()).status == WorkflowExecutionStatus.CANCELED
            (self.output / f"{child.id.replace('/', '-')}.history.json").write_text(
                (await child.fetch_history()).to_json(),
            )
            (self.output / f"{handle.id}.cancellation.json").write_text(json.dumps({
                "trace_id": traces.pop(), "span_count": len(spans), "activity_spans": len(activities),
                "child_status": "CANCELED", "effects": [],
            }, indent=2) + "\n")

        async def connected_trace(self):
            handle, _ = await self.start("connected-trace")
            await self.review(handle, "edition")
            # Reload the live cycle under a fresh worker during the human-review path.
            await self.stop(self.worker)
            self.worker_start(self.version)
            await self.finish_report(handle, first=1)
            spans = await self.rows("phoenix-spans.ndjson", handle)
            traces = {row["trace_id"] for row in spans}
            assert len(traces) == 1, traces
            roots = [row for row in spans if row["parent_id"] is None]
            assert len(roots) == 1 and roots[0]["name"] == "spe.cycle"
            ids = {row["span_id"] for row in spans}
            assert all(row["parent_id"] is None or row["parent_id"] in ids for row in spans)
            waits = {row["attributes"]["spe.ab.step"]: row["end_ns"] - row["start_ns"]
                     for row in spans if row["name"] == "spe.review.wait"}
            assert set(waits) == {f"review-wait:{stage}" for stage in STAGES}
            assert all(duration > 0 for duration in waits.values()), waits
            assert {row["attributes"]["temporal.workflow_id"] for row in spans
                    if row["name"] == "spe.stage"} == {
                        f"{handle.id}/{stage}" for stage in STAGES}
            return {"trace_id": traces.pop(), "span_count": len(spans), "review_wait_ns": waits}

        async def exhausted_desk(self):
            flag = self.output / "exhaust-spe"
            flag.touch()
            try:
                handle, _ = await self.start("exhausted-desk", fault="retry_once")
                await self.review(handle, "edition", "reject")
                value = await self.result(handle)
            finally:
                flag.unlink()
            assert value["decision"] == "reject"
            assert value["failures"] == [{"node": "desk", "route": "model_uncertain", "detail": "spe"}]
            attempts = await self.rows("attempts.ndjson", handle)
            assert [row["attempt"] for row in attempts if row["desk"] == "spe"] == [1, 2, 3]
            assert {row["desk"] for row in attempts if row["attempt"] == 1} == set(shared.DESKS)
            history = (await self.edition(handle).fetch_history()).events
            scheduled = {e.event_id: e.activity_task_scheduled_event_attributes for e in history
                         if e.event_type == Event.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED}
            failed = [e.activity_task_failed_event_attributes for e in history
                      if e.event_type == Event.EVENT_TYPE_ACTIVITY_TASK_FAILED]
            (exhausted,) = failed
            assert exhausted.retry_state == RetryState.RETRY_STATE_MAXIMUM_ATTEMPTS_REACHED
            assert scheduled[exhausted.scheduled_event_id].activity_id == "desk:spe"
            joined = next(a for a in scheduled.values() if a.activity_type.name == "edition.join_desks")
            inputs = await self.client.data_converter.decode(joined.input.payloads)
            from spe_runtime.v2.contracts import KnowledgeReturn

            returns = [KnowledgeReturn.model_validate_json(row["value"])
                       for row in inputs[0]["state"]["returns"]["value"]]
            assert [(row.desk, row.outcome) for row in returns] == [("spe", "gap")]
            await self.effects(handle, ())
            return {"attempts": 3, "failures": value["failures"],
                    "gap_return": returns[0].model_dump(mode="json")}

        async def stage_cost(self):
            test = self.spawn("stage-cost", [
                str(self.python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                "--basetemp", str(self.output / "cost-fixtures"),
                str(self.track / "tests_temporal/test_b2_stage_cost.py"),
            ])
            assert await asyncio.to_thread(test.wait, 30) == 0, "See stage-cost.log"
            return {"log": "stage-cost.log"}

        async def focused(self):
            await self.case("B2 stage cost", self.stage_cost)
            await self.case("B2 child tree", self.child_tree)
            await self.case("B2 connected trace", self.connected_trace)
            await self.case("B2 exhausted desk", self.exhausted_desk)
    return B2Suite


async def main(track, output, python, binary, case_filter):
    output = Path(output)
    shared = shared_suite(output)
    suite = adapted_suite(shared)(Path(track), output, Path(python), Path(binary), case_filter)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    await suite.run()
    return int(not suite.results or any(row["status"] != "pass" for row in suite.results.values()))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(*sys.argv[1:])))
