"""Deterministic orchestration for SPE. All effects are scheduled as Activities."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutError

with workflow.unsafe.imports_passed_through():
    from .built import RESUME_RETRY
    from .design_workflow import run_design
    from .knowledge_desks import _failed_desk
    from .native_state import WorkflowState, decode, encode
    from .opportunity_scouts import SCOUT_ROLES, SHORTLIST_NODE
    from .review_authority import InterruptBinding, binding_digest
    from .routes import FINAL_REVIEW_TARGETS, DayRoute, FailureRoute, FinalReviewOutcome, ReviewerOutcome
    from .skeleton import DESK_TIMEOUT, DESKS


ACTIVITY_TIMELINE_PATCH = "spe-activity-timeline-labels"
MODEL_DEADLINE_PATCH = "spe-qualified-model-activity-deadlines-v1"
SUPERVISE_MODEL = "spe.supervise-model-step.v1"
SUPERVISOR_RECEIPT = "_spe_model_supervisor_receipt"
SUPERVISED_RESUME = "/supervised-resume"


def supervised_model_step(kind, step):
    return (
        (kind == "knowledge" and (step in ("reviewer", "reviewer_again") or step.startswith("desk/")))
        or (kind == "opportunity" and step in (*SCOUT_ROLES, SHORTLIST_NODE, "challenger", "triage", "reviewer"))
        or (kind == "plan" and step in ("plan_writer", "reviewer"))
    )


@dataclass(frozen=True)
class SupervisorInput:
    binding: str
    kind: str
    step: str
    original_activity_id: str
    proposal_id: str


@dataclass(frozen=True)
class RunInput:
    kind: str
    binding: str
    state: dict
    context: dict | None = None
    revisions: int = 0
    desk_timeout_seconds: float = 1800
    external_reviewer: bool = False
    retained: dict | None = None
    metadata: dict | None = None
    commit_timeout_seconds: float = 30


@dataclass(frozen=True)
class ReportInput:
    binding: str
    kind: str
    phase: str
    state: dict
    context: dict | None


@dataclass(frozen=True)
class StepInput:
    binding: str
    kind: str
    step: str
    state: dict
    context: dict | None
    response: Any = None
    metadata: dict | None = None


def activity_presentation(request: StepInput) -> tuple[str, str]:
    stage = (request.metadata or {}).get("stage", request.kind)
    step = request.step
    if request.kind == "cycle":
        step = step.split("/", 1)[0]
    if step.startswith("desk/"):
        desk = step.split("/", 1)[1].replace("_", " ")
        purpose = f"Analyze {desk} facts"
    elif step == "commit_edition" and stage == "triage":
        step, purpose = "commit_review", "Commit approved triage"
    elif step == "commit_edition" and stage == "plan":
        step, purpose = "enqueue_owner_plan", "Queue approved owner plan"
    elif step == "artifact" and request.kind == "cycle":
        step, purpose = "read_artifact", "Read back the artifact"
    else:
        purpose = {
            "prepare": "Bind inputs for this stage",
            "reviewer": "Run the reviewer agent",
            "reviewer_again": "Review the revised draft",
            "prepare_review": "Prepare the human review request",
            "final_review": "Verify the signed human decision",
        }.get(step, step.replace("_", " ").capitalize())
    return f"{stage}.{step.replace('/', '.')}", f"{stage.capitalize()} · {purpose}"


@dataclass(frozen=True)
class Gate:
    channel: str
    token: str
    payload: dict


@dataclass(frozen=True)
class Response:
    token: str
    body: Any


class Gates:
    def __init__(self) -> None:
        self.pending: Gate | None = None
        self.response: Response | None = None
        self.sequence = 0

    async def wait(self, channel: str, payload: dict) -> Any:
        self.sequence += 1
        self.pending = Gate(channel, f"{channel}/{self.sequence}", payload)
        try:
            await workflow.wait_condition(lambda: self.response is not None)
            return self.response.body
        finally:
            self.pending = None
            self.response = None

    def finished(self) -> None:
        pass

    def deliver(self, channel: str, response: Response) -> None:
        if (self.pending is None or channel != self.pending.channel
                or response.token != self.pending.token or self.response is not None):
            raise ApplicationError("No matching pending operation", type="StaleGate", non_retryable=True)
        self.response = response


class WorkloadRun:
    def __init__(self, request: RunInput, gates: Gates, *, named_activities: bool) -> None:
        self.request = request
        self.gates = gates
        self.named_activities = named_activities
        self.state = WorkflowState(request.kind, decode(request.state), retained=decode(request.retained))
        self.ordinal = 0

    @property
    def values(self) -> dict:
        return self.state.values

    def activity(self, name: str, *, values: dict | None = None, response: Any = None, desk=False, resume_id=None):
        if resume_id is None:
            self.ordinal += 1
        timeout = 150 if self.reports_enabled else 30
        if desk:
            timeout = self.request.desk_timeout_seconds
        elif name == "commit_edition":
            timeout = self.request.commit_timeout_seconds
        total = timeout * 4
        if self.reports_enabled:
            turns = 0
            if desk and timeout == DESK_TIMEOUT.total_seconds():
                turns = len(DESKS)
            elif name in SCOUT_ROLES:
                turns = len(SCOUT_ROLES)
            elif name in ("challenger", "triage"):
                turns = len(self.values.get("shortlist") or ())
            elif name in (SHORTLIST_NODE, "plan_writer", "spe_desk") or name.startswith("reviewer"):
                turns = 1
            if turns and workflow.patched(MODEL_DEADLINE_PATCH):
                # The shared provider lock serializes sibling desks/scouts. Challenger
                # and triage also call once per retained idea within the same Activity.
                timeout = turns * (DESK_TIMEOUT.total_seconds() + 30)
                total = timeout + 150
        request = StepInput(
            self.request.binding, self.request.kind, name,
            encode(self.values if values is None else values), self.request.context,
            encode(response), self.request.metadata,
        )
        activity_type, summary = activity_presentation(request) if self.named_activities else ("spe.step", None)
        return workflow.start_activity(
            activity_type, request, summary=summary,
            result_type=dict,
            activity_id=resume_id or (name.replace("/", ":") if desk
                         else f"{self.request.kind}/{name}/{self.ordinal}"),
            start_to_close_timeout=timedelta(seconds=timeout),
            schedule_to_close_timeout=timedelta(seconds=total),
            retry_policy=RetryPolicy(initial_interval=timedelta(milliseconds=250), maximum_attempts=3),
        )

    async def model_result(self, name, handle, **step_args):
        result = await handle
        receipt = result.pop(SUPERVISOR_RECEIPT, None)
        if not receipt or not self.reports_enabled or not supervised_model_step(self.request.kind, name):
            return result
        original, proposal = receipt
        decision = await workflow.execute_activity(
            SUPERVISE_MODEL,
            SupervisorInput(self.request.binding, self.request.kind, name, original, proposal),
            activity_id=original + "/supervisor", result_type=dict,
            summary="Check the blocked model step against its approved reservation",
            start_to_close_timeout=(DESK_TIMEOUT + timedelta(seconds=30)) * len(DESKS),
            schedule_to_close_timeout=(DESK_TIMEOUT + timedelta(seconds=30)) * len(DESKS) + timedelta(seconds=150),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if decision.get("status") == "approved" and decision.get("proposal_id") == proposal:
            result = await self.activity(name, **step_args, resume_id=original + SUPERVISED_RESUME)
            result.pop(SUPERVISOR_RECEIPT, None)
        return result

    async def step(self, name: str, *, response: Any = None) -> None:
        handle = self.activity(name, response=response)
        self.state.apply(decode(await self.model_result(name, handle, response=response)))

    async def sequence(self, *names: str) -> None:
        for name in names:
            await self.step(name)

    async def reviews(self, name: str) -> None:
        if self.request.external_reviewer:
            artifact = self.values.get("review_input")
            await self.gates.wait(
                "reviewer", {"node": name, "artifact_digest": artifact.artifact_digest if artifact else None}
            )
        await self.step(name)

    @property
    def reports_enabled(self) -> bool:
        return bool((self.request.metadata or {}).get("qualified_report"))

    async def publish_report(self, phase: str) -> None:
        await workflow.execute_activity(
            "spe.publish_report",
            ReportInput(self.request.binding, self.request.kind, phase, encode(self.values), self.request.context),
            summary="Write private run report", start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def final_review(self) -> None:
        if self.reports_enabled:
            await self.publish_report("awaiting_review")
        while True:
            payload = self.values["interrupt_payload"].model_dump(mode="json", by_alias=True)
            raw = await self.gates.wait("human_approval", payload)
            await self.step("final_review", response=raw)
            if (decision := self.values.get("decision")) is not None:
                await self.step(FINAL_REVIEW_TARGETS[decision])
                self.gates.finished()
                return

    async def desks(self) -> None:
        await self.step("route_day")
        if self.values["day_route"] in (DayRoute.QUIET_DAY, DayRoute.UNAVAILABLE):
            return

        async def finish(desk, handle):
            try:
                return decode(await self.model_result(f"desk/{desk}", handle, desk=True))
            except ActivityError as error:
                route = FailureRoute.DESK_TIMEOUT if isinstance(error.cause, TimeoutError) else FailureRoute.MODEL_UNCERTAIN
                return _failed_desk(self.values, desk, route)

        handles = [self.activity(f"desk/{desk}", desk=True) for desk in DESKS]
        updates = await asyncio.gather(*(finish(desk, handle) for desk, handle in zip(DESKS, handles)))
        for update in updates:
            self.state.apply(update)
        await self.step("join_desks")

    async def knowledge(self) -> None:
        for step in ("load_and_fetch", "operator_intake"):
            await self.step(step)
            if self.values["intake_target"]:
                return
        await self.desks()
        if self.values["day_route"] in (DayRoute.QUIET_DAY, DayRoute.UNAVAILABLE):
            return
        await self.step("seal_edition")
        if self.values["intake_target"] or self.values["artifact"] is None:
            return
        await self.reviews("reviewer")
        if self.values["intake_target"]:
            return
        if self.values["reviewer_result"].outcome is ReviewerOutcome.REVISE:
            await self.step("revise_for_agent")
            if self.values["reviewer_result"].outcome is ReviewerOutcome.REVISE:
                await self.reviews("reviewer_again")
                if self.values["intake_target"]:
                    return
        await self.step("prepare_review")
        await self.final_review()

    async def spe(self) -> None:
        await self.step("load_and_fetch")
        if self.values["intake_target"]:
            return
        await self.sequence("operator_intake", "check_after_intake")
        if self.values["spe_desk_ready"]:
            await self.step("spe_desk")
            if not self.values["intake_target"]:
                await self.step("seal_edition")

    async def shortlist(self) -> None:
        payload = {name: self.values[name] for name in ("bundle", "world_digest")}
        handles = [self.activity(role, values=payload) for role in SCOUT_ROLES]
        updates = await asyncio.gather(*(self.model_result(role, handle, values=payload)
                                         for role, handle in zip(SCOUT_ROLES, handles, strict=True)))
        for update in updates:
            self.state.apply(decode(update))
        await self.step(SHORTLIST_NODE)

    async def opportunity(self) -> None:
        await self.step("admit")
        if any(failure.node == "admit" for failure in self.values["failures"]):
            return
        await self.shortlist()
        await self.sequence("challenger", "challenge_join", "triage")
        if not self.values.get("shortlist") or self.values["case_refusals"]:
            return
        await self.reviews("reviewer")
        await self.step("prepare_review")
        await self.final_review()

    async def review(self) -> None:
        for ordinal in range(self.request.revisions + 1):
            await self.reviews(f"reviewer_{ordinal}")
            if (ordinal >= self.request.revisions
                    or self.values["reviewer_result"].outcome is not ReviewerOutcome.REVISE):
                break
            await self.step(f"agent_revision_{ordinal}")
            if self.values["reviewer_result"].outcome is not ReviewerOutcome.REVISE:
                break
        await self.step("prepare_review")
        await self.final_review()

    async def triage(self) -> None:
        await self.step("triage")
        if not self.values["case_refusals"]:
            await self.review()

    async def plan(self) -> None:
        if self.request.kind == "plan":
            await self.step("plan_writer")
            if self.values.get("review_input") is None:
                return
        else:
            await self.step("admit")
            artifact = self.values.get("artifact")
            review = self.values.get("review_input")
            if (self.values.get("proposable") is not True or artifact is None or review is None
                    or review.artifact_digest != artifact.pin.sha256
                    or artifact.output.pin.sha256 != artifact.pin.sha256):
                return
        await self.reviews("reviewer")
        await self.step("prepare_review")
        await self.final_review()

    async def gap(self) -> None:
        await self.step("admit_run")
        if self.values["route"] == "budget":
            await self.step("refuse_admission")
            return
        await self.step("pause")
        if self.values["route"] != "waiting":
            return
        raw = await self.gates.wait("knowledge_return", {"kind": "knowledge", "gap": self.values["gap"]})
        await self.step("ask_knowledge", response=raw)
        if self.values["route"] != "review":
            return
        while True:
            binding = self.values["binding"]
            raw = await self.gates.wait("human_approval", {
                "kind": "final_review", "binding": binding,
                "binding_digest": binding_digest(InterruptBinding.model_validate(binding)),
                "decisions": ["approve", "reject", "change"],
            })
            await self.step("final_review", response=raw)
            if self.values["route"] == "approve":
                await self.step("resume_once")
            if self.values["route"] != "retry":
                return

    async def standalone_final_review(self) -> None:
        await self.step("prepare")
        binding = self.values["binding"]
        while not self.values["decision"]:
            raw = await self.gates.wait("human_approval", {
                "binding": binding,
                "binding_digest": binding_digest(InterruptBinding.model_validate(binding)),
                "decisions": ["approve", "reject", "change"],
            })
            await self.step("final_review", response=raw)
        await self.step("apply_decision")

    async def built(self) -> None:
        steps = {
            "reporting": ("ingest", "draft"),
            "opportunities": ("draft",),
            "incentives": ("draft",),
            "discovery-incentives": ("discover", "design"),
        }
        for name in steps[self.request.kind]:
            await self.step(name)
            if self.values.get("last_failure") is not None:
                await self.step("refuse")
                return
        await self.step("review_request")
        while True:
            raw = await self.gates.wait("human_approval", self.values["review_request"])
            await self.step("review", response=raw)
            failure = self.values.get("last_failure")
            if failure is None:
                await self.step("record_approval" if self.values["review_outcome"] is FinalReviewOutcome.APPROVE
                                else "record_rejection")
                return
            if failure.route not in RESUME_RETRY:
                await self.step("refuse")
                return

    async def run(self) -> dict:
        kind = self.request.kind
        if kind.startswith("design_"):
            await run_design(self)
        elif kind == "knowledge":
            await self.knowledge()
        elif kind == "desks":
            await self.desks()
        elif kind == "intake":
            await self.step("operator_intake")
        elif kind == "spe":
            await self.spe()
        elif kind == "opportunity":
            await self.opportunity()
        elif kind == "shortlist":
            await self.shortlist()
        elif kind == "challenger":
            await self.sequence("challenger", "challenge_join")
        elif kind == "lever_join":
            await self.step("challenge_join")
        elif kind == "triage":
            await self.triage()
        elif kind in ("plan", "plan_review"):
            await self.plan()
        elif kind == "plan_loop":
            await self.step("project_due_targets")
        elif kind == "gap":
            await self.gap()
        elif kind == "review":
            await self.review()
        elif kind == "final_review":
            await self.standalone_final_review()
        else:
            await self.built()
        return self.state.output()


@workflow.defn(name="spe.workload")
class SPEWorkflow:
    def __init__(self) -> None:
        self.gates = Gates()
        self.operation: WorkloadRun | None = None

    @workflow.run
    async def run(self, request: RunInput) -> dict:
        self.operation = WorkloadRun(
            request, self.gates, named_activities=workflow.patched(ACTIVITY_TIMELINE_PATCH)
        )
        try:
            result = await self.operation.run()
        except (asyncio.CancelledError, ActivityError) as error:
            if self.operation.reports_enabled:
                try:
                    phase = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
                    await self.operation.publish_report(phase)
                except (ActivityError, asyncio.CancelledError):
                    # Preserve the original outcome if report storage is unavailable.
                    workflow.logger.warning("Could not write the terminal report")
            raise
        if self.operation.reports_enabled:
            await self.operation.publish_report("completed")
        return encode(result)

    @workflow.query
    def pending(self) -> Gate | None:
        return self.gates.pending

    @workflow.query
    def state(self) -> dict:
        return encode(self.operation.values) if self.operation is not None else {}

    @workflow.update
    def reviewer(self, response: Response) -> None:
        self.gates.deliver("reviewer", response)

    @workflow.update
    def human_approval(self, response: Response) -> None:
        self.gates.deliver("human_approval", response)

    @workflow.update
    def knowledge_return(self, response: Response) -> None:
        self.gates.deliver("knowledge_return", response)
