"""Declarations shared by the Knowledge, Opportunity and Plan graph packages."""

from __future__ import annotations

from operator import attrgetter
from typing import Annotated, Literal, Protocol, TypedDict

from opentelemetry.trace import Tracer
from pydantic import Field, StringConstraints, model_validator

from .contracts import (
    ID,
    ResearchText,
    PartnershipDesign,
    Artifact,
    Batch,
    Closed,
    Context,
    Coverage,
    Delivery,
    Gap,
    Hash,
    KnowledgeReturn,
    NonNegDecimal,
    NonNegInt,
    Pin,
    Time,
    is_none,
)
from .evaluation import UsageRecord
from .model_port import MeteredCallPort
from .review_authority import InterruptBinding
from .routes import (
    FINAL_REVIEW_TARGETS,
    DayRoute,
    FinalReviewOutcome,
    OperatorRoute,
    ReviewerOutcome,
    TriageRoute,
)
from .state import (
    Failure,
    KnowledgeInput,
    KnowledgeOutput,
    OpportunityInput,
    _union,
    merge_batches,
    merge_deliveries,
    merge_failures,
    merge_gaps,
    merge_returns,
)

Desk = Literal["livepeer", "world_technology", "market_competitor", "spe"]
DeskRole = Literal["desk_analyst"]
LeverKind = Literal["operator", "tool", "application", "no_incentive"]
WorldModel = Literal["world", "livepeer", "spe"]
ReviewWorkload = Literal["knowledge", "opportunity", "plan"]

FINAL_TARGETS_BY_WORKLOAD: dict[ReviewWorkload, dict[FinalReviewOutcome, str]] = {
    "knowledge": FINAL_REVIEW_TARGETS,
    "opportunity": FINAL_REVIEW_TARGETS,
    "plan": FINAL_REVIEW_TARGETS,
}


class ProposedFact(Closed):
    statement: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class DeskResult(Closed):
    desk: Desk
    coverage: Coverage
    fact_ids: tuple[ID, ...]
    proposals: tuple[ProposedFact, ...] = Field(default=(), max_length=10, exclude_if=lambda rows: not rows)


class SlotCoverage(Closed):
    model: WorldModel
    slot: ID
    desk: Desk
    status: Literal["filled", "stale", "disputed", "unknown", "empty"]
    fact_ids: tuple[ID, ...]


class EditionView(Closed):
    edition: Pin
    parent: Pin
    coverage: tuple[SlotCoverage, ...]
    fact_refs: tuple[Pin, ...]
    update_record: Pin


class StatementDisposition(Closed):
    statement_id: ID
    statement_digest: Hash
    route: OperatorRoute
    refusal_code: ID | None = None
    read_back_ref: Pin | None = None


class ResearchTest(Closed):
    """A hypothesis and private, no-spend test based on selected Knowledge leads."""

    lead_id: Hash
    supporting_lead_ids: tuple[Hash, ...] = Field(default=(), exclude_if=lambda ids: not ids)
    hypothesis: ResearchText
    missing_evidence: ResearchText
    free_test: ResearchText
    stop_rule: ResearchText


class ScoutIdea(Closed):
    idea: Pin
    world_digest: Hash
    evidence: tuple[Pin, ...]
    design: PartnershipDesign | None = Field(default=None, exclude_if=is_none)
    research_test: ResearchTest | None = Field(default=None, exclude_if=is_none)


class SelectionDecision(Closed):
    disposition: Literal["retained", "merged", "deferred", "excluded"]
    reason: ResearchText
    merge_into: ID | None = Field(default=None, exclude_if=is_none)


class CandidateDecision(SelectionDecision):
    submitted_id: ID | None = Field(default=None, exclude_if=is_none)
    candidate_id: ID
    origin: ID
    candidate_digest: Hash
    candidate: ScoutIdea | None = Field(default=None, exclude_if=is_none)


class ScoutNote(Closed):
    role: ID
    reason: ResearchText


class ScoutOccurrence(Closed):
    submitted_pin: Pin | None = Field(default=None, exclude_if=is_none)
    origin: ID
    candidate: ScoutIdea


class LeverComparison(Closed):
    idea_id: ID
    lever: LeverKind
    rule_ids: tuple[ID, ...] = Field(min_length=1)
    rules_as_of: Time
    evidence: tuple[Pin, ...]
    result: Literal["pass", "fail", "unknown"]


class ChallengeRecord(Closed):
    idea_id: ID
    counter_reason: Annotated[str, Field(min_length=1)]
    evidence: tuple[Pin, ...] = Field(min_length=1)
    response: Annotated[str, Field(min_length=1)]
    outcome: Literal["pass", "fail", "unknown"]


class CaseForSuccess(Closed):
    idea_id: ID
    world_digest: Hash
    goal_id: ID
    route: TriageRoute
    reasons: tuple[Pin, ...]
    against_reasons: tuple[Pin, ...]
    cost: NonNegDecimal | None
    budget: NonNegDecimal | None
    currency: ID | None
    owner: ID | None
    stop_rule: ID | None
    blocking_gaps: tuple[Gap, ...]
    revisit_trigger: ID


class ReviewerInput(Closed):
    artifact_digest: Hash
    rubric_ref: Pin
    evidence_refs: tuple[Pin, ...]


class ReviewerFinding(Closed):
    check_id: ID
    detail: str = Field(min_length=1)
    severity: Literal["note", "fixable", "blocking"]
    evidence_refs: tuple[Pin, ...]


class ReviewerResult(Closed):
    outcome: ReviewerOutcome
    findings: tuple[ReviewerFinding, ...]


class FinalReviewInterrupt(Closed):
    binding: InterruptBinding
    binding_digest: Hash
    decisions: tuple[Literal["approve"], Literal["reject"], Literal["change"]]
    status: Literal["awaiting_review"] = "awaiting_review"
    reviewer_findings: tuple[ReviewerFinding, ...]


class FinalReviewResume(Closed):
    decision: FinalReviewOutcome
    envelope: str = Field(min_length=1)


PlanText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PlanAction(Closed):
    order: Annotated[int, Field(ge=1)]
    action: PlanText
    evidence_refs: tuple[Pin, ...] = Field(min_length=1)
    measure: PlanText
    target: NonNegDecimal
    due_at: Time


class ProposedTerms(Closed):
    """Planning suggestions from the editor. An evidence pin is a claim to check, never a verdict."""

    proposal: ID
    goal_id: ID
    owner: ID | None
    cost: NonNegDecimal | None
    currency: ID | None
    offer_ref: Pin | None
    stop_rule: ID
    actions: tuple[PlanAction, ...] = Field(max_length=12)


class PlanIdea(Closed):
    idea: Pin
    goal_id: ID
    reasons: tuple[Pin, ...] = Field(min_length=1)
    against_reasons: tuple[Pin, ...]
    cost: NonNegDecimal
    budget: NonNegDecimal
    currency: ID
    owner: ID
    stop_rule: ID
    actions: tuple[PlanAction, ...] = Field(min_length=1)
    design: PartnershipDesign | None = Field(default=None, exclude_if=is_none)
    target_evidence: Pin | None = Field(default=None, exclude_if=is_none)
    triage_result: Pin | None = Field(default=None, exclude_if=is_none)
    rubric_result: Pin | None = Field(default=None, exclude_if=is_none)
    decision_asked: Literal["yes/no/change"] = "yes/no/change"

    @model_validator(mode="after")
    def _ordered_actions(self) -> PlanIdea:
        if tuple(action.order for action in self.actions) != tuple(range(1, len(self.actions) + 1)):
            raise ValueError("actions must be numbered in execution order")
        return self


class PlanDecisionLine(Closed):
    idea_id: ID
    ask: Literal["yes/no/change"] = "yes/no/change"


class PlanDraft(Closed):
    decision_line: tuple[PlanDecisionLine, ...]
    schema_: Literal["spe.plan.v1"] = Field(alias="schema")
    dated_at: Time
    world_digest: Hash
    goal_id: ID | None
    unknown_slots: NonNegInt
    ideas: tuple[PlanIdea, ...] = Field(max_length=3)
    research: tuple[Gap, ...]
    rejected_count: NonNegInt
    rejection_reasons: tuple[ID, ...]
    limits: tuple[ID, ...]
    operator_fact_refs: tuple[Pin, ...]
    selected_from: Pin | None = Field(default=None, exclude_if=is_none)

    @model_validator(mode="after")
    def _decision_matches_recommendations(self) -> PlanDraft:
        selected_research = self.selected_from is not None and self.selected_from.id == "plan" and bool(self.research)
        if self.goal_id is None and (self.ideas or not (
                selected_research or any(g.discriminator == "conditional_research" for g in self.research))):
            raise ValueError("Only a conditional research plan can omit a charter goal")
        ids = tuple(idea.idea.id for idea in self.ideas)
        if tuple(line.idea_id for line in self.decision_line) != ids or len(set(ids)) != len(ids):
            raise ValueError("decision line must name each distinct recommended idea in order")
        return self


class PlanSettings(Closed):
    w2_cycle_days: Annotated[int, Field(gt=0)] = 3
    changed_only: Literal[True] = True
    max_ideas: Annotated[int, Field(ge=1, le=3)] = 3
    sink: Literal["off", "file", "email"] = "off"


class PlanArtifact(Artifact):
    kind: Literal["plan"]


class OwnerPlanRow(Delivery):
    destination: Literal["owner_plan"]


class OwnerPlanSink(Protocol):
    def deliver(self, row: OwnerPlanRow, artifact: PlanArtifact, /) -> OwnerPlanRow: ...


class ObservationLinks(TypedDict):
    trace_id: str | None
    span_id: str | None


merge_usage = _union("merge_usage", attrgetter("invocation_id", "step_id"))
merge_desks = _union("merge_desks", attrgetter("desk"))
merge_scouts = _union("merge_scouts", attrgetter("idea.id"))
merge_levers = _union("merge_levers", attrgetter("idea_id", "lever"))
merge_challenges = _union("merge_challenges", attrgetter("idea_id"))

UsageLedger = Annotated[tuple[UsageRecord, ...], merge_usage]


class ReviewUpdate(TypedDict, total=False):
    review_input: ReviewerInput
    reviewer_result: ReviewerResult
    usage: UsageLedger


class FinalReviewUpdate(TypedDict, total=False):
    interrupt_payload: FinalReviewInterrupt
    decision: FinalReviewOutcome | None
    approved_digest: Hash | None
    receipt_id: ID | None
    receipt_digest: Hash | None
    receipt_envelope: str | None
    refusals: tuple[tuple[ID, ...], ...]


class KnowledgeDeskUpdate(TypedDict, total=False):
    day_route: DayRoute
    desk_results: Annotated[tuple[DeskResult, ...], merge_desks]
    returns: Annotated[tuple[KnowledgeReturn, ...], merge_returns]
    usage: UsageLedger
    failures: Annotated[tuple[Failure, ...], merge_failures]


class KnowledgeEditionUpdate(TypedDict, total=False):
    deliveries: Annotated[tuple[Delivery, ...], merge_deliveries]
    intake: Annotated[tuple[Batch, ...], merge_batches]
    artifact: Artifact | None
    operator_question_ids: tuple[ID, ...]
    statements: tuple[StatementDisposition, ...]
    statement_digests: dict[ID, Hash]
    edition_view: EditionView


class KnowledgeGraphInput(KnowledgeInput):
    operator_inbox_ref: Pin
    prior_edition: Pin


class KnowledgeGraphOutput(KnowledgeOutput):
    edition_view: EditionView | None
    statements: tuple[StatementDisposition, ...]
    usage: UsageLedger


class ReviewState(ReviewUpdate, FinalReviewUpdate, total=False):
    pass


class KnowledgeState(
    KnowledgeGraphInput, KnowledgeDeskUpdate, KnowledgeEditionUpdate, ReviewUpdate, FinalReviewUpdate
):
    pass


class ShortlistUpdate(TypedDict, total=False):
    proposed_terms: dict[ID, ProposedTerms]
    scout_notes: Annotated[tuple[ScoutNote, ...], _union("merge_scout_notes", attrgetter("role"))]
    scout_occurrences: Annotated[tuple[ScoutOccurrence, ...], _union("merge_occurrences", attrgetter("origin"))]
    scout_exclusions: Annotated[tuple[CandidateDecision, ...], _union("merge_exclusions", attrgetter("origin"))]
    candidate_decisions: tuple[CandidateDecision, ...]
    scout_ideas: Annotated[tuple[ScoutIdea, ...], merge_scouts]
    shortlist: tuple[ScoutIdea, ...]
    usage: UsageLedger
    failures: Annotated[tuple[Failure, ...], merge_failures]


class ChallengeUpdate(TypedDict, total=False):
    comparisons: Annotated[tuple[LeverComparison, ...], merge_levers]
    usage: UsageLedger
    failures: Annotated[tuple[Failure, ...], merge_failures]
    challenges: Annotated[tuple[ChallengeRecord, ...], merge_challenges]


class TriageUpdate(TypedDict, total=False):
    triage_routes: dict[ID, TriageRoute]
    cases: tuple[CaseForSuccess, ...]
    gaps: Annotated[tuple[Gap, ...], merge_gaps]
    artifact: Artifact | None


class OpportunityGraphInput(OpportunityInput):
    world_digest: Hash


class OpportunityGraphOutput(TypedDict):
    triage_routes: dict[ID, TriageRoute]
    cases: tuple[CaseForSuccess, ...]
    gaps: tuple[Gap, ...]
    artifact: Artifact | None
    usage: UsageLedger
    failures: tuple[Failure, ...]


class OpportunityState(
    OpportunityGraphInput, ShortlistUpdate, ChallengeUpdate, TriageUpdate, ReviewUpdate, FinalReviewUpdate
):
    pass


class PlanGraphInput(TypedDict):
    world_digest: Hash
    charter_ref: Pin
    cases: tuple[CaseForSuccess, ...]
    settings: PlanSettings
    w2_cycle_id: ID
    w2_input_digest: Hash
    last_completed_plan_input_digest: Hash | None


class PlanDraftUpdate(TypedDict, total=False):
    draft: PlanDraft | None
    artifact: PlanArtifact | None
    research: tuple[Gap, ...]
    operator_question_ids: tuple[ID, ...]
    usage: UsageLedger
    failures: Annotated[tuple[Failure, ...], merge_failures]


class OutboxUpdate(TypedDict, total=False):
    owner_plan: OwnerPlanRow | None


class PlanGraphOutput(TypedDict):
    draft: PlanDraft | None
    owner_plan: OwnerPlanRow | None
    research: tuple[Gap, ...]
    operator_question_ids: tuple[ID, ...]
    usage: UsageLedger
    failures: tuple[Failure, ...]


class PlanState(PlanGraphInput, PlanDraftUpdate, ReviewUpdate, FinalReviewUpdate, OutboxUpdate):
    pass


class KnowledgeDeskNode(Protocol):
    def __call__(
        self,
        state: KnowledgeState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> KnowledgeDeskUpdate: ...


class KnowledgeEditionNode(Protocol):
    def __call__(
        self,
        state: KnowledgeState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> KnowledgeEditionUpdate: ...


class ScoutNode(Protocol):
    def __call__(
        self,
        state: OpportunityState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> ShortlistUpdate: ...


class ChallengerNode(Protocol):
    def __call__(
        self,
        state: OpportunityState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> ChallengeUpdate: ...


class TriageNode(Protocol):
    def __call__(
        self,
        state: OpportunityState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> TriageUpdate: ...


class PlanWriterNode(Protocol):
    def __call__(
        self, state: PlanState, *, context: Context, model_port: MeteredCallPort, tracer: Tracer | None = None
    ) -> PlanDraftUpdate: ...


class OutboxNode(Protocol):
    def __call__(
        self, state: PlanState, *, context: Context, model_port: MeteredCallPort, tracer: Tracer | None = None
    ) -> OutboxUpdate: ...


class ReviewerNode(Protocol):
    def __call__(
        self,
        state: ReviewState,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> ReviewUpdate: ...


class FinalReviewNode(Protocol):
    def __call__(
        self,
        state: FinalReviewUpdate,
        *,
        context: Context,
        model_port: MeteredCallPort,
        tracer: Tracer | None = None,
    ) -> FinalReviewUpdate: ...
