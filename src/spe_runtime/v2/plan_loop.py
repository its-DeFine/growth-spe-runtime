"""Decision intake and deterministic cadence projection for reviewed plans."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict

from pydantic import Field, model_validator

from ..contracts import digest
from .execution import Workload
from .contracts import ID, Closed, Hash, NonNegDecimal, Pin, Time
from .interfaces import PlanDraft, PlanText
from .operator_intake import (
    DECISION_SLOT,
    OUTCOME_SLOT,
    Fact,
    Intake,
    OperatorQuestion,
    OperatorStatement,
    command_like,
    statement_digest,
    take_in,
)


class PlanDecision(Closed):
    plan_id: Hash
    idea_id: ID | None = None
    decision: Literal["yes", "no", "change"]
    reason: ID


# The port resolves only reviewed drafts and verifies their immutable content pin.
ReviewedPlan = Callable[[str], PlanDraft]


def decision_from_value(value, reviewed_plan: ReviewedPlan) -> PlanDecision:
    decision = PlanDecision.model_validate(value)
    plan = reviewed_plan(decision.plan_id)
    if digest(plan.model_dump(mode="json", by_alias=True)) != decision.plan_id:
        raise ValueError("plan digest mismatch")
    if decision.idea_id is not None and not any(idea.idea.id == decision.idea_id for idea in plan.ideas):
        raise ValueError("unknown plan idea")
    return decision


def check_decisions(statement: OperatorStatement, reviewed_plan: ReviewedPlan) -> None:
    """S28 semantic check, run before a signed statement can enter the accepted store."""
    if command_like(statement.text):
        raise ValueError("command text is not a plan decision")
    scopes = set()
    for claim in statement.claims:
        decision = decision_from_value(claim.value, reviewed_plan)
        if command_like(decision.reason):
            raise ValueError("command text is not a plan decision reason")
        scope = (decision.plan_id, decision.idea_id)
        if claim.slot != DECISION_SLOT or scope in scopes or claim.supersedes is not None:
            raise ValueError("invalid decision claim")
        scopes.add(scope)


class ActionTarget(Closed):
    plan_id: Hash
    idea_id: ID
    order: int = Field(ge=1)
    goal_id: ID
    measure: PlanText
    target: NonNegDecimal
    due_at: Time
    stop_rule: ID
    comparison: Literal["at_least"] = "at_least"

    @property
    def question_id(self) -> str:
        return f"oq:target:{digest([self.plan_id, self.idea_id, self.order])}"


class OperatorEvidence(Closed):
    statement_id: ID
    receipt_digest: Hash


class TargetCheck(Closed):
    target: ActionTarget
    observed_at: Time
    result: Literal["met", "not_met", "unknown"]
    measured_value: NonNegDecimal | None = None
    reason: ID | None = None
    source: Pin | None = None
    operator: OperatorEvidence | None = None
    slot: Literal["spe.outcomes"] = OUTCOME_SLOT

    @model_validator(mode="after")
    def _complete(self) -> TargetCheck:
        if self.observed_at < self.target.due_at or (self.source is None) == (self.operator is None):
            raise ValueError("target check needs due-date observation and exactly one evidence binding")
        if self.result == "unknown":
            if self.measured_value is not None or not (self.reason or "").strip():
                raise ValueError("unknown needs a reason and no measured value")
        elif self.measured_value is None:
            raise ValueError("known result needs a measured value")
        elif (self.measured_value >= self.target.target) != (self.result == "met"):
            raise ValueError("classification contradicts the pinned minimum target")
        return self

    def fact(self) -> Fact:
        target = self.target
        value = {
            "plan_id": target.plan_id,
            "idea_id": target.idea_id,
            "order": str(target.order),
            "goal_id": target.goal_id,
            "measure": target.measure,
            "target": str(target.target),
            "due_at": target.due_at.isoformat(),
            "stop_rule": target.stop_rule,
            "result": self.result,
        }
        if self.measured_value is not None:
            value["measured_value"] = str(self.measured_value)
        if self.reason:
            value["reason"] = self.reason
        return Fact(
            fact_id=f"target:{digest(self.model_dump(mode='json'))}",
            model="spe",
            slot=self.slot,
            value=value,
            as_of=self.observed_at,
            provenance="sourced" if self.source else "operator_stated",
            source_pin=self.source.sha256 if self.source else None,
            statement_id=self.operator.statement_id if self.operator else None,
            receipt_digest=self.operator.receipt_digest if self.operator else None,
        )


class WatchedTrigger(Closed):
    idea: Pin
    slot: ID
    baseline: Hash | None = None


class LoopState(TypedDict, total=False):
    now: Time
    decision_facts: tuple[Fact, ...]
    checks: tuple[TargetCheck, ...]
    watched: tuple[WatchedTrigger, ...]
    slot_values: dict[str, Hash]
    questions: tuple[OperatorQuestion, ...]
    fired: tuple[str, ...]
    requeue: tuple[Pin, ...]
    next_plan: tuple[TargetCheck, ...]


LOOP_CHECKPOINT_TYPES = (Fact, TargetCheck, WatchedTrigger, OperatorQuestion)


def selected_targets(
    facts: tuple[Fact, ...],
    reviewed_plan: ReviewedPlan,
    now: datetime,
    *,
    accepted: tuple[Intake, ...] = (),
) -> Iterator[ActionTarget]:
    verified: dict[str, Fact] = {}
    for record in accepted:
        statement = record.statement
        if (
            statement.kind != "plan_decision"
            or statement.mark.kind != "signed"
            or statement.mark.statement_digest != statement_digest(statement)
            or statement.said_at > now
        ):
            continue
        check_decisions(statement, reviewed_plan)
        expected = take_in(statement, receipt_digest=digest(statement.mark.model_dump(mode="json")))
        if expected == (record.facts, record.read_back):
            verified.update((fact.fact_id, fact) for fact in record.facts)
    latest: dict[tuple[str, str | None], tuple[datetime, str, str]] = {}
    for fact in facts:
        if (
            verified.get(fact.fact_id) != fact
            or fact.slot != DECISION_SLOT
            or fact.model != "spe"
            or fact.provenance != "operator_stated"
            or fact.status != "supported"
            or fact.as_of > now
        ):
            continue
        decision = decision_from_value(fact.value, reviewed_plan)
        key = (decision.plan_id, decision.idea_id)
        entry = (fact.as_of, fact.fact_id, decision.decision)
        if key not in latest or latest[key] < entry:
            latest[key] = entry
    for plan_id in sorted({key[0] for key in latest if key[1] is None}):
        if latest[plan_id, None][2] != "yes":
            continue
        for idea in reviewed_plan(plan_id).ideas:
            choice = latest.get((plan_id, idea.idea.id))
            if choice is not None and choice[2] != "yes":
                continue
            for action in idea.actions:
                yield ActionTarget(
                    plan_id=plan_id,
                    idea_id=idea.idea.id,
                    order=action.order,
                    goal_id=idea.goal_id,
                    measure=action.measure,
                    target=action.target,
                    due_at=action.due_at,
                    stop_rule=idea.stop_rule,
                )


def project(
    state: LoopState,
    reviewed_plan: ReviewedPlan,
    verify_evidence: Callable[[TargetCheck], bool] | None = None,
    *,
    accepted: tuple[Intake, ...] = (),
) -> LoopState:
    now = state["now"]
    targets = {
        target.question_id: target
        for target in selected_targets(state.get("decision_facts", ()), reviewed_plan, now, accepted=accepted)
    }
    checks = {}
    for candidate in state.get("checks", ()):
        check = TargetCheck.model_validate(candidate.model_dump())
        if verify_evidence is None or not verify_evidence(check):
            raise ValueError("target evidence not verified")
        qid = check.target.question_id
        if targets.get(qid) != check.target or check.observed_at > now:
            raise ValueError("check does not match a due target of the selected plan")
        if qid in checks and checks[qid] != check:
            raise ValueError("conflicting target checks")
        checks[qid] = check

    questions = tuple(
        OperatorQuestion(
            question_id=qid,
            slot=OUTCOME_SLOT,
            text=f"Was the target {target.target} for {target.measure} reached?",
            status="closed" if qid in checks else "open",
        )
        for qid, target in sorted(targets.items())
        if target.due_at <= now
    )
    fired = set(state.get("fired", ()))
    requeue: dict[str, Pin] = {}
    values = state.get("slot_values", {})
    for watch in state.get("watched", ()):
        event = digest(watch.model_dump(mode="json"))
        if watch.slot in values and values[watch.slot] != watch.baseline and event not in fired:
            requeue[watch.idea.id] = watch.idea
            fired.add(event)
    return {
        "questions": questions,
        "next_plan": tuple(checks[qid] for qid in sorted(checks) if checks[qid].result != "met"),
        "fired": tuple(sorted(fired)),
        "requeue": tuple(requeue[key] for key in sorted(requeue)),
    }


@dataclass(frozen=True)
class EditionFollowup:
    """Project admitted evidence into a draft; the existing review graph still decides approval.

    The evidence port verifies the source pin or checks that the operator receipt binds
    the measurement itself. An unverified body must not become an edition fact.
    """

    reviewed_plan: ReviewedPlan
    verify_evidence: Callable[[TargetCheck], bool]

    def prepare(
        self,
        *,
        now: datetime,
        facts: tuple[Fact, ...],
        checks: tuple[TargetCheck, ...],
        previous: tuple[OperatorQuestion, ...],
        accepted: tuple[Intake, ...] = (),
    ) -> tuple[tuple[Fact, ...], tuple[OperatorQuestion, ...]]:
        state = project(
            {"now": now, "decision_facts": facts, "checks": checks},
            self.reviewed_plan,
            self.verify_evidence,
            accepted=accepted,
        )
        closed = {q.question_id for q in previous if q.status == "closed"}
        questions = {q.question_id: q for q in previous if q.slot != OUTCOME_SLOT or q.status == "closed"}
        for question in state["questions"]:
            if question.question_id not in closed:
                questions[question.question_id] = question
        return tuple(check.fact() for check in dict.fromkeys(checks)), tuple(
            questions[key] for key in sorted(questions)
        )


def build_plan_loop(
    reviewed_plan: ReviewedPlan,
    *,
    verify_evidence: Callable[[TargetCheck], bool] | None = None,
    accepted_intake: Callable[[], tuple[Intake, ...]] = tuple,
) -> Workload:
    """Compile with the cadence caller's checkpointer; this graph does not schedule itself."""
    return Workload(
        "plan_loop", LoopState,
        {"project_due_targets": lambda state: project(
            state, reviewed_plan, verify_evidence, accepted=accepted_intake()
        )},
    )
