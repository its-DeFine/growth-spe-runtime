"""Typed records for the P1 contracts C1-C8 (P1-CONTRACTS.md section 2).

Every record is closed (extra fields rejected) and frozen. Validate external input with
``Model.model_validate_json`` so strict mode applies to JSON types.

Record-level rules from the contract text are model validators. Rules that compare two
records (pins, parents, slots) are pure ``check_*`` functions. They return rejection codes
and never raise; S2b maps every code to a ``FailureRoute`` value.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator


def is_none(value: object) -> bool:
    return value is None


# Narrow reading: the contract says release limits bound every string, but names no
# number. 256 characters is used until the C1 limits pin is written (open point 1).
ID_MAX = 256


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("Time must be UTC")
    return value


ID = Annotated[str, StringConstraints(min_length=1, max_length=ID_MAX)]
ResearchText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Version = ID
Time = Annotated[datetime, AfterValidator(_utc)]
NonNegInt = Annotated[int, Field(ge=0)]
NonNegDecimal = Annotated[Decimal, Field(ge=0)]


class Closed(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", populate_by_name=True)


class Pin(Closed):
    id: ID
    version: Version
    sha256: Hash


class Ref(Closed):
    pin: Pin
    private_path: ID
    rights_ref: Pin


class Context(Closed):
    """Shared run identity. LangGraph context, never graph state."""

    task_id: ID
    revision_id: ID
    coordination_id: ID
    release: Pin
    operation_id: ID
    run_id: ID
    attempt_id: ID
    thread_id: ID
    cutoff: Time
    learned_cutoff: Time


# ---------------------------------------------------------------- C1 config / release
class Storage(Closed):
    writer: Literal["single-host"]
    state_path: ID
    artifact_path: ID
    backup_policy: Pin


class Migration(Closed):
    from_: Version = Field(alias="from")
    to: Version
    mode: Literal["compatible", "drain"]


class Release(Closed):
    schema_: Literal["spe.release.v1"] = Field(alias="schema")
    pin: Pin
    base_commit: ID
    adopted_offline_commit: ID
    package_lock: Hash
    python: Version
    image_digest: Hash | None
    graph_versions: dict[ID, Version]
    state_schema: Version
    prompt_pins: list[Pin]
    tool_pins: list[Pin]
    model_selection_ref: Pin
    policy_refs: list[Pin]
    secret_refs: list[ID]
    storage: Storage
    limits: Pin
    migration: Migration
    valid_until: Time


# ---------------------------------------------------------------- C2 intake
class IntakeRecord(Closed):
    native_id: ID
    revision: ID
    origin_group: ID
    url: ID
    published_at: Time
    updated_at: Time | None
    fetched_at: Time
    learned_at: Time
    content: Ref
    deleted: bool


class Window(Closed):
    start: Time
    end: Time


class Coverage(Closed):
    status: Literal["complete", "partial", "unavailable"]
    scope: ID
    missing: list[ID]


class IntakeError(Closed):
    class_: ID = Field(alias="class")
    retry_after: Time | None


class Batch(Closed):
    schema_: Literal["spe.intake.v1"] = Field(alias="schema")
    pin: Pin
    source_id: ID
    connector: Pin
    policy: Pin
    mode: Literal["backfill", "incremental"]
    window: Window
    cutoff: Time
    learned_cutoff: Time
    cursor_before: ID | None
    cursor_after: ID | None
    records: list[IntakeRecord]
    coverage: Coverage
    errors: list[IntakeError]
    commit_id: ID | None

    @model_validator(mode="after")
    def _rules(self) -> Batch:
        if self.window.start > self.window.end:
            raise ValueError("window start after end")
        for record in self.records:
            # "A future-dated or learned-after-cutoff record cannot reach report"
            if record.published_at > self.cutoff or record.learned_at > self.learned_cutoff:
                raise ValueError("record after cutoff")
        if self.cursor_after is not None and self.commit_id is None:
            raise ValueError("cursor advanced before the page commit")
        if self.errors and (self.coverage.status == "complete" or self.cursor_after is not None):
            # "timeout at page7 must not advance to 8 or return complete/no-change"
            raise ValueError("failed page cannot be complete or advance the cursor")
        return self


# ---------------------------------------------------------------- C3 four-input bundle
class World(Closed):
    edition: Pin
    parent: Pin | None
    review: Pin
    as_of: Time


class Mandate(Closed):
    pin: Pin
    goal: ID
    questions: list[ID]
    as_of: Time
    expires: Time


class Program(Closed):
    id: ID
    rules: Ref
    eligibility: Ref
    funding_status: Literal["verified", "unknown", "unavailable"]
    available_amount: NonNegDecimal | None
    currency: ID
    verification: Ref | None

    @model_validator(mode="after")
    def _funding(self) -> Program:
        if self.funding_status == "verified":
            if self.available_amount is None or self.verification is None:
                raise ValueError("verified funding needs an amount and a verification ref")
        elif self.available_amount is not None:
            raise ValueError("unknown or unavailable funding has a null amount, never 0")
        return self


class Registry(Closed):
    pin: Pin
    as_of: Time
    expires: Time
    programs: list[Program]


class OutcomeItem(Closed):
    candidate: Pin
    outcome: ID
    evidence: list[Ref]
    revisit_trigger: ID


class Outcomes(Closed):
    pin: Pin
    as_of: Time
    items: list[OutcomeItem]


class Bundle(Closed):
    schema_: Literal["spe.bundle.v1"] = Field(alias="schema")
    context: Context
    world: World
    mandate: Mandate
    registry: Registry
    outcomes: Outcomes
    bundle_digest: Hash


# ---------------------------------------------------------------- C4 authenticated review
class ReviewRequest(Closed):
    schema_: Literal["spe.review.request.v1"] = Field(alias="schema")
    pin: Pin
    context: Context
    subject: Pin
    candidate: Pin | None
    parent_edition: Pin
    policy: Pin
    expected_role: Literal["chief-editor", "final-reviewer"]  # S14: final-reviewer is the new name
    continuation_id: ID
    issued: Time
    expires: Time

    @model_validator(mode="after")
    def _window(self) -> ReviewRequest:
        if self.expires <= self.issued:
            raise ValueError("request expires before it is issued")
        return self


class Actor(Closed):
    issuer: ID
    audience: ID
    subject: ID
    role: ID
    delegation: Pin | None


ReviewDecision = Literal["accept", "narrow", "supersede", "retract", "unknown", "reject", "request_evidence"]


class ReviewReceipt(Closed):
    schema_: Literal["spe.review.receipt.v1"] = Field(alias="schema")
    request: Pin
    subject: Pin
    candidate: Pin | None
    parent_edition: Pin
    actor: Actor
    decision: ReviewDecision
    approved_output: Pin | None
    issued: Time
    expires: Time
    revocation_version: ID
    auth_receipt: ID
    continuation_id: ID

    @model_validator(mode="after")
    def _rules(self) -> ReviewReceipt:
        if self.expires <= self.issued:
            raise ValueError("receipt expires before it is issued")
        if self.decision in ("accept", "narrow") and self.approved_output is None:
            raise ValueError("accept/narrow needs its own approved output digest")
        no_output = ("retract", "unknown", "reject", "request_evidence")
        if self.decision in no_output and self.approved_output is not None:
            raise ValueError("no approved output for retract/unknown/reject/request_evidence")
        return self


# ---------------------------------------------------------------- C5 model request / receipt
class Limits(Closed):
    requests: NonNegInt
    max_input_tokens: NonNegInt
    max_output_tokens: NonNegInt
    max_cost: NonNegDecimal
    currency: ID
    deadline: Time


class ModelRequest(Closed):
    schema_: Literal["spe.model.request.v1"] = Field(alias="schema")
    context: Context
    node_id: ID
    invocation_id: ID
    input: Ref
    prompt: Pin
    provider_route: Pin
    model_selection: Pin
    settings: Pin
    allowed_tools: list[Pin]
    processing_policies: list[Pin]
    limits: Limits
    intent_id: ID


class Usage(Closed):
    status: Literal["measured", "not_applicable", "unknown"]
    input_tokens: NonNegInt | None
    output_tokens: NonNegInt | None
    reason: ID | None

    @model_validator(mode="after")
    def _rules(self) -> Usage:
        counts = (self.input_tokens, self.output_tokens)
        if self.status == "unknown" and (counts != (None, None) or self.reason is None):
            raise ValueError("unknown usage has null counts and a reason")
        if self.status == "measured" and None in counts:
            raise ValueError("measured usage has both counts")
        zero = self.reason == "no_model_invoked" and all(c in (None, 0) for c in counts)
        if self.status == "not_applicable" and not zero:
            raise ValueError("not_applicable usage is zero with reason no_model_invoked")
        return self


class Cost(Closed):
    amount: NonNegDecimal | None
    currency: ID
    reason: ID | None

    @model_validator(mode="after")
    def _rules(self) -> Cost:
        if self.amount is None and self.reason is None:
            raise ValueError("unknown cost needs a reason")
        return self


class ModelReceipt(Closed):
    schema_: Literal["spe.model.receipt.v1"] = Field(alias="schema")
    invocation_id: ID
    input_sha256: Hash
    provider_request_id: ID | None
    resolved_model: ID | None
    outcome: Literal["completed", "failed_before_send", "uncertain", "rejected"]
    output: Ref | None
    usage: Usage
    cost: Cost
    started: Time
    ended: Time | None
    validation: Literal["accepted", "quarantined"]
    reconciliation: ID

    @model_validator(mode="after")
    def _rules(self) -> ModelReceipt:
        if self.outcome == "uncertain" and (self.output is not None or self.usage.status != "unknown"):
            raise ValueError("uncertain call: output unavailable, usage unknown")
        if self.outcome != "completed" and self.validation == "accepted":
            raise ValueError("only a completed call can be accepted")
        if self.validation == "accepted" and self.usage.status != "measured":
            raise ValueError("unmetered responses are quarantined")
        return self


# ---------------------------------------------------------------- C6 candidate / gap
class Candidate(Closed):
    schema_: Literal["spe.candidate.v1"] = Field(alias="schema")
    pin: Pin
    bundle: Pin
    state: Literal[
        "ready",
        "running",
        "waiting_knowledge",
        "waiting_review",
        "parked_unknown",
        "completed",
        "superseded",
        "parked_by_review",  # OP16 (S4-4e2): additive; v1 payloads without it still validate
    ]
    required_claims: list[Pin]
    gaps: list[Pin]
    parent_candidates: list[Pin]
    alternatives: list[ID]
    result: Pin | None

    @model_validator(mode="after")
    def _rules(self) -> Candidate:
        # parked_by_review keeps the evaluated result (ledger: park_by_review keeps it, S4-4e1).
        if (self.state in ("completed", "parked_by_review")) != (self.result is not None):
            raise ValueError("a result exists exactly when the candidate is completed or parked_by_review")
        if self.state == "waiting_knowledge" and not self.gaps:
            raise ValueError("waiting_knowledge needs at least one gap")
        return self


class MissionProposal(Closed):
    """Human work proposed for review. A reward needs separate authorization, earning and issuance records."""

    contributor_role: ResearchText
    contribution: ResearchText
    completion_evidence: ResearchText
    reviewer_role: ResearchText
    reward_kind: Literal["undecided", "cash", "platform_units", "venture_participation"]
    reward_proposal: ResearchText
    instrument_name: ResearchText | None = Field(default=None, exclude_if=is_none)
    venture: ResearchText | None = Field(default=None, exclude_if=is_none)
    governing_terms: ResearchText | None = Field(default=None, exclude_if=is_none)

    @model_validator(mode="after")
    def _reward_scope(self) -> MissionProposal:
        if self.reward_kind in ("platform_units", "venture_participation") and not self.instrument_name:
            raise ValueError("a proposed unit reward must name its instrument")
        if self.reward_kind == "venture_participation" and not (self.venture and self.governing_terms):
            raise ValueError("proposed participation must identify its venture and governing terms")
        return self


class PartnershipDesign(Closed):
    """A proposed exchange and the evidence needed to test it. All roles and resources are proposals."""

    beneficiary: ResearchText
    constraint: ResearchText
    exchange: ResearchText
    demand_path: ResearchText
    integration: Literal["existing_route", "integration_needed", "missing_capability"]
    basis: ResearchText
    owner_premise: ResearchText | None = Field(default=None, exclude_if=is_none)
    conjecture: ResearchText
    continuity: ResearchText
    cost_and_risk: ResearchText
    test_owner: ResearchText
    test_resources: ResearchText
    checkpoint: ResearchText
    mission_proposal: MissionProposal | None = Field(default=None, exclude_if=is_none)


class Gap(Closed):
    schema_: Literal["spe.gap.v1"] = Field(alias="schema")
    pin: Pin
    candidate: Pin
    edition: Pin
    affected_claim: Pin
    discriminator: ID
    research_lead_id: Hash | None = Field(default=None, exclude_if=is_none)
    supporting_lead_ids: tuple[Hash, ...] = Field(default=(), exclude_if=lambda x: not x)
    design: PartnershipDesign | None = Field(default=None, exclude_if=is_none)
    requested_scope: ResearchText
    knowledge_request: ResearchText
    assigned_desks: list[ID] = Field(min_length=1)
    answer: Pin | None
    review: Pin | None
    status: Literal["open", "review_pending", "resolved", "unknown"]
    resume_condition: ResearchText
    revisit_trigger: ResearchText
    expires: Time

    @model_validator(mode="after")
    def _rules(self) -> Gap:
        if (self.discriminator == "conditional_research") != (self.research_lead_id is not None):
            raise ValueError("A conditional research gap must name its selected lead")
        if self.status == "resolved" and (self.answer is None or self.review is None):
            raise ValueError("a resolved gap has a reviewed answer")
        if self.status == "review_pending" and self.answer is None:
            raise ValueError("review_pending needs an answer")
        return self


class KnowledgeReturn(Closed):
    """One desk's return for one gap (offline ledger 'Knowledge answer').

    The contract names the four join outcomes and the current-parent rule; the field names
    here are the narrow reading (open point 3).
    """

    gap: Pin
    desk: ID
    outcome: Literal["patch", "no_change", "gap", "timeout"]
    answer: Pin | None
    parent_edition: Pin

    @model_validator(mode="after")
    def _rules(self) -> KnowledgeReturn:
        if (self.outcome == "patch") != (self.answer is not None):
            raise ValueError("only a patch carries an answer")
        return self


class Continuation(Closed):
    id: ID
    candidate: Pin
    from_bundle: Pin
    to_bundle: Pin
    review_set: list[Pin]
    required_set_hash: Hash
    result: Pin | None
    state: Literal["reserved", "committed"]
    # Historical records predate the review-set identity component.
    review_set_hash: Hash | None = None

    @model_validator(mode="after")
    def _rules(self) -> Continuation:
        if (self.state == "committed") != (self.result is not None):
            raise ValueError("a result exists exactly when the continuation is committed")
        return self


# ---------------------------------------------------------------- C7 run / schedule
class Lock(Closed):
    host: ID
    lease_epoch: ID


class RunnerReceipt(Closed):
    runner: ID
    invocation: ID
    exit: int | None


class Run(Closed):
    schema_: Literal["spe.run.v1"] = Field(alias="schema")
    context: Context
    policy_epoch: Pin
    schedule: Pin
    due_slot: Time
    workload: Literal["knowledge", "opportunities"]
    admission_key: Hash
    lock: Lock
    state: Literal[
        "admitted",
        "running",
        "waiting_review",
        "waiting_knowledge",
        "parked_unknown",
        "failed",
        "completed",
    ]
    started: Time | None
    ended: Time | None
    checkpoint: ID | None
    runner_receipt: RunnerReceipt | None
    missed_slot: Literal["skip_record", "bounded_authorized_catchup"]
    delivery_pending: bool

    @model_validator(mode="after")
    def _rules(self) -> Run:
        if self.state in ("failed", "completed") and self.ended is None:
            raise ValueError("a finished run has an end time")
        if self.state == "admitted" and self.started is not None:
            raise ValueError("an admitted run has not started")
        return self


# ---------------------------------------------------------------- C8 artifact / eval / delivery
class Artifact(Closed):
    schema_: Literal["spe.artifact.v1"] = Field(alias="schema")
    pin: Pin
    context: Context
    kind: Literal[
        "report", "opportunities", "scenarios", "discovery_incentives", "operator_statement", "plan"
    ]
    intake: list[Pin]
    bundle: Pin | None
    output: Ref
    created: Time
    supersedes: Pin | None
    coverage: Pin
    review: Pin | None


class Reference(Closed):
    pin: Pin
    origin: Literal["independent_review"]
    author: ID


class Scorer(Closed):
    identity: ID
    version: Version
    independent: bool
    blind: bool


class Evaluation(Closed):
    schema_: Literal["spe.eval.v1"] = Field(alias="schema")
    pin: Pin
    dataset: Pin
    split: ID
    cutoffs: list[Time]
    exclusions: Ref
    arm_versions: list[Pin]
    rubric: Pin
    reference: Reference
    scorer: Scorer
    results: Ref
    usage: Usage
    cost: Cost
    review_minutes: NonNegDecimal | None
    limitations: list[ID]


class Delivery(Closed):
    schema_: Literal["spe.delivery.v1"] = Field(alias="schema")
    event_id: ID
    payload_sha256: Hash
    destination: Literal["phoenix_dataset", "phoenix_trace", "signoz_trace", "private_artifact", "owner_plan"]
    state: Literal["pending", "intent", "uncertain", "receiver_accepted", "readback_verified", "rejected"]
    attempt: NonNegInt
    receipt: Ref | None
    checked_at: Time | None
    error_class: ID | None

    @model_validator(mode="after")
    def _rules(self) -> Delivery:
        if self.state in ("receiver_accepted", "readback_verified") and self.receipt is None:
            raise ValueError("accepted/verified delivery needs a receiver receipt")
        if self.state == "readback_verified" and self.checked_at is None:
            raise ValueError("readback_verified needs the readback time")
        if self.state == "rejected" and self.error_class is None:
            raise ValueError("rejected delivery needs an error class")
        return self


# ---------------------------------------------------------------- relational checks
Rejection = Literal[
    "missing_image_digest",
    "policy_expired",
    "pin_mismatch",
    "subject_mismatch",
    "parent_stale",
    "receipt_expired",
    "actor_revoked",
    "role_mismatch",
    "synthetic_identity",
    "continuation_mismatch",
    "unsettled_gap",
    "unassigned_desk",
    "duplicate_slot",
]
REJECTIONS: tuple[str, ...] = Rejection.__args__


def check_release(release: Release, *, mode: Literal["prepare", "operate"], now: datetime) -> list[str]:
    """C1 admit_release. Preparation may lack an image; operation may not."""
    codes = []
    if mode == "operate" and release.image_digest is None:
        codes.append("missing_image_digest")
    if release.valid_until <= now:
        codes.append("policy_expired")
    return codes


def check_bundle(bundle: Bundle, *, expected: dict[str, Pin]) -> list[str]:
    """C3 bind_reviewed: all four inputs must match the exact pins, not the same name."""
    actual = {
        "world": bundle.world.edition,
        "mandate": bundle.mandate.pin,
        "registry": bundle.registry.pin,
        "outcomes": bundle.outcomes.pin,
    }
    return ["pin_mismatch"] if any(actual[k] != expected.get(k) for k in actual) else []


def check_receipt(
    request: ReviewRequest,
    receipt: ReviewReceipt,
    *,
    current_parent: Pin,
    now: datetime,
    revoked: frozenset[str] = frozenset(),
    mode: Literal["offline", "operate"] = "operate",
) -> list[str]:
    """C4 verify_current: receipt must bind this exact request, subject, parent and role."""
    codes = []
    if receipt.request != request.pin or receipt.subject != request.subject:
        codes.append("subject_mismatch")
    if receipt.candidate != request.candidate:
        codes.append("subject_mismatch")
    if receipt.parent_edition != request.parent_edition or receipt.parent_edition != current_parent:
        codes.append("parent_stale")
    if receipt.expires <= now or request.expires <= now:
        codes.append("receipt_expired")
    if receipt.revocation_version in revoked:
        codes.append("actor_revoked")
    if receipt.actor.role != request.expected_role:
        codes.append("role_mismatch")
    if mode == "operate" and receipt.actor.issuer.startswith("synthetic"):
        codes.append("synthetic_identity")
    if receipt.continuation_id != request.continuation_id:
        codes.append("continuation_mismatch")
    return sorted(set(codes))


def check_continuation(candidate: Candidate, gaps: list[Gap]) -> list[str]:
    """C6 commit_once gate: every gap of the candidate is resolved before one continuation."""
    by_pin = {g.pin: g for g in gaps}
    if any(by_pin.get(p) is None or by_pin[p].status != "resolved" for p in candidate.gaps):
        return ["unsettled_gap"]
    return []


def check_knowledge_return(ret: KnowledgeReturn, gap: Gap, *, current_edition: Pin) -> list[str]:
    """C6 join: only an assigned desk, only against the current parent edition."""
    codes = []
    if ret.gap != gap.pin or ret.desk not in gap.assigned_desks:
        codes.append("unassigned_desk")
    if ret.parent_edition != current_edition:
        codes.append("parent_stale")
    return codes


def check_admission(run: Run, admitted: list[Run]) -> list[str]:
    """C7 admit_slot: one admission per schedule, policy epoch and slot, whatever the operation ID."""
    slot = (run.schedule, run.policy_epoch, run.due_slot, run.workload)
    if any((r.schedule, r.policy_epoch, r.due_slot, r.workload) == slot for r in admitted):
        return ["duplicate_slot"]
    return []
