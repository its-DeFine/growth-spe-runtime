"""SPE experiment cycle. The tester can replay both version histories."""

import asyncio
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from contracts import Approval, ApprovalRequest, WorkflowInput, WorkflowOutput, WorkflowState
    from opentelemetry.trace import get_tracer

    from spe_runtime.v2.native_state import decode, encode
    from spe_runtime.v2.native_workflow import (
        ACTIVITY_TIMELINE_PATCH,
        Gates,
        RunInput,
        StepInput,
        WorkloadRun,
        activity_presentation,
    )


CHILD_STAGES_PATCH = "spe-cycle-child-stages"
WAIT_STAGE_CANCEL_PATCH = "spe-cycle-wait-stage-cancellation"
STAGE_WORKFLOW = "spe.ab.stage"


class CycleGates(Gates):
    def __init__(self) -> None:
        super().__init__()
        self.stage = ""
        self.review = None
        self.inbox: list[Approval] = []
        self.seen: set[str] = set()

    async def wait(self, channel: str, payload: dict) -> dict:
        if channel != "human_approval":
            return await super().wait(channel, payload)
        self.review = {
            "stage": self.stage,
            "binding": payload["binding"],
            "reviewer_findings": payload["reviewer_findings"],
        }
        await self.wait_for_answer()
        answer = self.inbox.pop(0)
        return {"decision": answer["decision"], "envelope": answer["envelope_json"]}

    async def wait_for_answer(self) -> None:
        await workflow.wait_condition(lambda: bool(self.inbox))

    def signal(self, answer: Approval) -> None:
        if (not self.review or answer["stage"] != self.stage or len(self.inbox) >= 16
                or answer["delivery_id"] in self.seen or len(answer["envelope_json"]) > 16384):
            return
        self.seen.add(answer["delivery_id"])
        self.inbox.append(answer)

    def finished(self) -> None:
        self.review = None
        self.inbox.clear()


class StageExecution:
    def __init__(self) -> None:
        self.operation: WorkloadRun | None = None
        self.request: WorkflowInput
        self.version: int
        self.named_activities: bool
        self.gates: CycleGates

    async def boundary(self, stage: str, name: str, previous: dict | None = None) -> dict:
        request = StepInput(
            "cycle", "cycle", f"{name}/{stage}", encode(previous or {}), None,
            metadata={**self.request, "stage": stage},
        )
        activity_type, summary = activity_presentation(request) if self.named_activities else ("spe.step", None)
        value = await workflow.execute_activity(
            activity_type, request, summary=summary,
            result_type=dict, activity_id=f"{name}:{stage}",
            start_to_close_timeout=timedelta(seconds=8),
            schedule_to_close_timeout=timedelta(seconds=35),
            retry_policy=RetryPolicy(initial_interval=timedelta(milliseconds=250), maximum_attempts=3),
        )
        return decode(value)

    async def execute_stage(self, stage: str, kind: str, previous: dict | None) -> tuple[dict, dict]:
        self.gates.stage = stage
        prepared = await self.boundary(stage, "prepare", previous)
        # A version marker allows the newer implementation to keep the
        # original timeout on every run that began before the change.
        timeout = 15 if self.request["fault"] == "hold_desks" else 5 + (self.version - 1)
        operation = WorkloadRun(
            RunInput(
                kind, stage, encode(prepared["state"]), encode(prepared["context"]),
                desk_timeout_seconds=timeout, metadata={**self.request, "stage": stage},
                # A dead worker's attempt must expire before the fixture recovery wait.
                commit_timeout_seconds=10,
            ),
            self.gates, named_activities=self.named_activities,
        )
        self.operation = operation
        await operation.run()
        values = operation.values
        return values, await self.boundary(stage, "artifact", values)


@dataclass(frozen=True)
class StageInput:
    request: WorkflowInput
    stage: str
    kind: str
    version: int
    named_activities: bool
    previous: dict | None


class ChildGates(CycleGates):
    def __init__(self, stage_execution: StageExecution) -> None:
        super().__init__()
        self.execution = stage_execution

    async def wait_for_answer(self) -> None:
        parent = workflow.info().parent
        span = get_tracer(__name__).start_span("spe.review.wait", start_time=workflow.time_ns(), attributes={
            "spe.run.id": parent.workflow_id,
            "spe.ab.step": f"review-wait:{self.stage}",
        })
        try:
            handle = workflow.get_external_workflow_handle(parent.workflow_id, run_id=parent.run_id)
            route = self.execution.operation.values.get("day_route")
            await handle.signal("stage_review_pending", args=[self.review, route])
            await super().wait_for_answer()
        finally:
            span.end(end_time=workflow.time_ns())


@workflow.defn(name=STAGE_WORKFLOW)
class CycleStage(StageExecution):
    def __init__(self) -> None:
        super().__init__()
        self.gates = ChildGates(self)

    @workflow.signal(name="review")
    def review(self, answer: Approval) -> None:
        self.gates.signal(answer)

    @workflow.run
    async def run(self, request: StageInput) -> dict:
        self.request = request.request
        self.version = request.version
        self.named_activities = request.named_activities
        info = workflow.info()
        with get_tracer(__name__).start_as_current_span("spe.stage", attributes={
            "spe.run.id": info.parent.workflow_id,
            "spe.stage": request.stage,
            "temporal.workflow_id": info.workflow_id,
        }, start_time=workflow.time_ns()):
            values, artifact = await self.execute_stage(request.stage, request.kind, decode(request.previous))
            return {"values": encode(values), "artifact": artifact}


class Cycle(StageExecution):
    def __init__(self) -> None:
        super().__init__()
        self.gates = CycleGates()
        self.version = 1
        self.child_stages = False
        self.stage_waiting = False
        self.phase = "running"
        self.committed = {}
        self.artifacts = {}
        self.failures = []
        self.day_route = None
        self.decision = None
        self.criteria = {}
        self.route = None
        self.plan_schema_valid = False
        self.plan_rows = []

    @workflow.query(name="state")
    def state(self) -> WorkflowState:
        return {
            "schema": "spe.ab.state.v1", "version": self.version,
            "phase": "waiting_review" if self.gates.review and self.phase == "running" else self.phase,
            "day_route": self.day_route or (self.operation.values.get("day_route") if self.operation else None),
            "review": self.gates.review,
            "committed": self.committed,
        }

    @workflow.signal(name="review")
    def review(self, answer: Approval) -> None:
        self.gates.signal(answer)

    @workflow.signal
    def stage_review_pending(self, review: ApprovalRequest, day_route: str | None) -> None:
        if self.child_stages and review["stage"] == self.gates.stage:
            self.stage_waiting = True
            self.gates.review = review
            if day_route is not None:
                self.day_route = day_route

    async def child_stage(self, stage: str, kind: str, previous: dict | None) -> tuple[dict, dict]:
        self.gates.stage = stage
        launch = workflow.start_child_workflow(
            CycleStage.run, StageInput(self.request, stage, kind, self.version,
                                      self.named_activities, encode(previous)),
            id=f"{workflow.info().workflow_id}/{stage}", static_summary=f"SPE {stage}",
        )
        # Shield startup so cancellation can still obtain the handle and await the child.
        start = asyncio.create_task(launch) if workflow.patched(WAIT_STAGE_CANCEL_PATCH) else None
        handle = None
        try:
            handle = await asyncio.shield(start) if start is not None else await launch
            while not handle.done():
                await workflow.wait_condition(
                    lambda: handle.done() or (self.stage_waiting and bool(self.gates.inbox)),
                )
                if not handle.done():
                    self.stage_waiting = False
                    await handle.signal(CycleStage.review, self.gates.inbox.pop(0))
            result = await handle
        except asyncio.CancelledError:
            if start is not None:
                with suppress(ChildWorkflowError):
                    handle = await start
                    handle.cancel()
                    # The SDK's WAIT_CANCELLATION_COMPLETED default waits for
                    # the child to unwind and end its stage span.
                    await handle
            elif handle is not None:
                handle.cancel()
            raise
        finally:
            self.stage_waiting = False
            self.gates.finished()
        return decode(result["values"]), result["artifact"]

    async def stage(self, stage: str, kind: str, previous: dict | None = None) -> dict:
        if self.child_stages:
            values, artifact = await self.child_stage(stage, kind, previous)
        else:
            values, artifact = await self.execute_stage(stage, kind, previous)
        self.failures.extend(row.model_dump(mode="json") for row in values.get("failures", ()))
        if stage == "edition":
            self.day_route = values.get("day_route")
        decision = values.get("decision")
        if decision is not None:
            self.decision = decision.value
        if artifact:
            self.artifacts[stage] = artifact
            if decision is not None and decision.value == "approve":
                self.committed[stage] = artifact["sha256"]
        return values

    async def compose(self, request: WorkflowInput, version: int) -> WorkflowOutput:
        self.request = request
        self.version = version
        self.named_activities = workflow.patched(ACTIVITY_TIMELINE_PATCH)
        self.child_stages = workflow.patched(CHILD_STAGES_PATCH)
        span = nullcontext()
        if self.child_stages:
            span = get_tracer(__name__).start_as_current_span("spe.cycle", attributes={
                "spe.run.id": workflow.info().workflow_id,
            }, start_time=workflow.time_ns())
        with span:
            return await self.run_cycle(request, version)

    async def run_cycle(self, request: WorkflowInput, version: int) -> WorkflowOutput:
        try:
            edition = await self.stage("edition", "knowledge")
            if "edition" in self.committed:
                triage = await self.stage("triage", "opportunity", edition)
                self.route = triage["triage_routes"].get(request["fixture_id"])
                self.criteria = {
                    row.gate: row.verdict for row in triage["criteria"].get(request["fixture_id"], ())
                }
                if "triage" in self.committed:
                    plan = await self.stage("plan", "plan", triage)
                    self.plan_schema_valid = "plan" in self.artifacts
                    if row := plan.get("owner_plan"):
                        self.plan_rows = [row.model_dump(mode="json")]
            self.phase = "completed"
        except asyncio.CancelledError:
            self.phase = "cancelled"
            raise
        except (ActivityError, ChildWorkflowError):
            self.phase = "failed"
            raise
        return {
            "schema": "spe.ab.output.v1", "version": version,
            "day_route": self.day_route, "decision": self.decision, "route": self.route,
            "artifacts": self.artifacts, "committed": self.committed, "criteria": self.criteria,
            "plan_schema_valid": self.plan_schema_valid, "plan_rows": self.plan_rows, "failures": self.failures,
        }


@workflow.defn(name="spe.ab.cycle")
class CycleV1(Cycle):
    @workflow.run
    async def run(self, request: WorkflowInput) -> WorkflowOutput:
        return await self.compose(request, 1)


@workflow.defn(name="spe.ab.cycle")
class CycleV2(Cycle):
    @workflow.run
    async def run(self, request: WorkflowInput) -> WorkflowOutput:
        return await self.compose(request, 2 if workflow.patched("spe-cycle-desk-timeout-v2") else 1)
