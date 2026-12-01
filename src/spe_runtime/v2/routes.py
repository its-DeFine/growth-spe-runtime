"""Typed routes for the v2 graphs (S2b).

Every route value maps to one declared target node. Routers return a value; they never
raise. A failure or a rejection is a ``FailureRoute`` value, not an exception.
"""

from __future__ import annotations

from enum import StrEnum

from .contracts import REJECTIONS, Batch, Candidate, Gap, ReviewDecision


class DayRoute(StrEnum):
    """W1 Knowledge/reporting: what today's committed intake allows."""

    QUIET_DAY = "quiet_day"  # complete coverage, no new or changed record
    REPORT = "report"  # complete coverage with new or changed records
    PARTIAL = "partial"  # some source partial: report what is covered, name the gap
    UNAVAILABLE = "unavailable"  # every source unavailable: no report, record the miss


class GapRoute(StrEnum):
    """W1->W2 gap loop: what one candidate's gaps allow."""

    CONTINUE = "continue"  # every gap resolved under the current edition
    WAIT_KNOWLEDGE = "wait_knowledge"  # at least one gap open
    WAIT_REVIEW = "wait_review"  # answers returned, review pending
    PARK_UNKNOWN = "park_unknown"  # at least one gap unknown


class ChiefOutcome(StrEnum):
    """C4 review decisions, one route each."""

    ACCEPT = "accept"
    NARROW = "narrow"
    SUPERSEDE = "supersede"
    RETRACT = "retract"
    UNKNOWN = "unknown"
    REJECT = "reject"
    REQUEST_EVIDENCE = "request_evidence"  # OP1: ask a desk for targeted evidence (W1 only)


class IncentiveFit(StrEnum):
    """W2 incentive reviewer, "4 · Return" (OP3): which existing incentive, if any, fits."""

    VERIFIED_FIT = "verified_fit"
    NO_FIT = "no_fit"  # a recorded result, not a failure
    UNKNOWN = "unknown"  # the fit needs a Knowledge answer: raise a gap


class FailureRoute(StrEnum):
    """Every contract rejection code plus runtime failures, each a route value."""

    MISSING_IMAGE_DIGEST = "missing_image_digest"
    POLICY_EXPIRED = "policy_expired"
    PIN_MISMATCH = "pin_mismatch"
    SUBJECT_MISMATCH = "subject_mismatch"
    PARENT_STALE = "parent_stale"
    RECEIPT_EXPIRED = "receipt_expired"
    ACTOR_REVOKED = "actor_revoked"
    ROLE_MISMATCH = "role_mismatch"
    SYNTHETIC_IDENTITY = "synthetic_identity"
    CONTINUATION_MISMATCH = "continuation_mismatch"
    UNSETTLED_GAP = "unsettled_gap"
    UNASSIGNED_DESK = "unassigned_desk"
    DUPLICATE_SLOT = "duplicate_slot"
    SOURCE_TIMEOUT = "source_timeout"
    MODEL_UNCERTAIN = "model_uncertain"
    LOOKUP_REFUSED = "lookup_refused"  # Opportunities asked for a new fact: raise a gap
    DESK_TIMEOUT = "desk_timeout"
    DELIVERY_UNCERTAIN = "delivery_uncertain"


DAY_TARGETS: dict[DayRoute, str] = {
    DayRoute.QUIET_DAY: "record_quiet_day",
    DayRoute.REPORT: "draft_report",
    DayRoute.PARTIAL: "draft_partial_report",
    DayRoute.UNAVAILABLE: "record_missed_day",
}

GAP_TARGETS: dict[GapRoute, str] = {
    GapRoute.CONTINUE: "commit_continuation",
    GapRoute.WAIT_KNOWLEDGE: "request_knowledge",
    GapRoute.WAIT_REVIEW: "request_review",
    GapRoute.PARK_UNKNOWN: "park_candidate",
}

CHIEF_TARGETS: dict[ChiefOutcome, str] = {
    ChiefOutcome.ACCEPT: "commit_edition",
    ChiefOutcome.NARROW: "commit_edition",  # narrowed output has its own approved digest
    ChiefOutcome.SUPERSEDE: "supersede_edition",
    ChiefOutcome.RETRACT: "retract_edition",
    ChiefOutcome.UNKNOWN: "park_candidate",
    ChiefOutcome.REJECT: "record_rejection",
    ChiefOutcome.REQUEST_EVIDENCE: "desk",  # OP1: record_review sends to the W1 desk
}

# OP3 option (a), Chief: routed out of the incentive_reviewer node in W2.evaluate_candidate.
INCENTIVE_TARGETS: dict[IncentiveFit, str] = {
    IncentiveFit.VERIFIED_FIT: "challenge_join",
    IncentiveFit.NO_FIT: "challenge_join",
    IncentiveFit.UNKNOWN: "request_knowledge",
}

FAILURE_TARGETS: dict[FailureRoute, str] = {
    FailureRoute.MISSING_IMAGE_DIGEST: "refuse_admission",
    FailureRoute.POLICY_EXPIRED: "refuse_admission",
    FailureRoute.DUPLICATE_SLOT: "record_duplicate",
    FailureRoute.PIN_MISMATCH: "refuse_bundle",
    FailureRoute.SUBJECT_MISMATCH: "record_rejection",
    FailureRoute.RECEIPT_EXPIRED: "request_review",
    FailureRoute.PARENT_STALE: "request_review",
    FailureRoute.ACTOR_REVOKED: "record_rejection",
    FailureRoute.ROLE_MISMATCH: "record_rejection",
    FailureRoute.SYNTHETIC_IDENTITY: "record_rejection",
    FailureRoute.CONTINUATION_MISMATCH: "record_rejection",
    FailureRoute.UNSETTLED_GAP: "request_knowledge",
    FailureRoute.UNASSIGNED_DESK: "record_rejection",
    FailureRoute.LOOKUP_REFUSED: "request_knowledge",
    FailureRoute.DESK_TIMEOUT: "request_knowledge",
    FailureRoute.SOURCE_TIMEOUT: "record_missed_day",
    FailureRoute.MODEL_UNCERTAIN: "quarantine_and_reconcile",
    FailureRoute.DELIVERY_UNCERTAIN: "quarantine_and_reconcile",
}

ROUTE_TABLES = {
    "DayRoute": DAY_TARGETS,
    "GapRoute": GAP_TARGETS,
    "ChiefOutcome": CHIEF_TARGETS,
    "FailureRoute": FAILURE_TARGETS,
    "IncentiveFit": INCENTIVE_TARGETS,
}

# The declared node set: every node a route may lead to. S3 draws these; S9-S13 build them.
DECLARED_NODES: frozenset[str] = frozenset(
    {
        "record_quiet_day",
        "draft_report",
        "draft_partial_report",
        "record_missed_day",
        "commit_continuation",
        "request_knowledge",
        "request_review",
        "park_candidate",
        "commit_edition",
        "supersede_edition",
        "retract_edition",
        "record_rejection",
        "refuse_admission",
        "record_duplicate",
        "refuse_bundle",
        "quarantine_and_reconcile",
        "desk",
        "challenge_join",
    }
)

assert {r.value for r in ChiefOutcome} == set(ReviewDecision.__args__)
assert set(REJECTIONS) <= {r.value for r in FailureRoute}


def route_day(intake: tuple[Batch, ...] | list[Batch]) -> DayRoute:
    """Quiet day is a route, not an empty report or an error."""
    status = {b.coverage.status for b in intake}
    if not intake or status == {"unavailable"}:
        return DayRoute.UNAVAILABLE
    if status != {"complete"}:
        return DayRoute.PARTIAL
    if not any(b.records for b in intake):
        return DayRoute.QUIET_DAY
    return DayRoute.REPORT


def route_gap(candidate: Candidate, gaps: tuple[Gap, ...] | list[Gap]) -> GapRoute:
    """Unknown parks the candidate; open waits for Knowledge; answered waits for review."""
    by_pin = {g.pin: g for g in gaps}
    status = {by_pin[p].status if p in by_pin else "open" for p in candidate.gaps}
    if "unknown" in status:
        return GapRoute.PARK_UNKNOWN
    if "open" in status:
        return GapRoute.WAIT_KNOWLEDGE
    if "review_pending" in status:
        return GapRoute.WAIT_REVIEW
    return GapRoute.CONTINUE


def route_chief(decision: str) -> ChiefOutcome:
    return ChiefOutcome(decision)


def route_failure(code: str) -> FailureRoute:
    return FailureRoute(code)


# --- S9: triage, operator-statement and two-layer review routes -------------------------------
# Additive. These enums are not drawn in the S3 proposed pictures yet, so they live in
# PLANNED_ROUTE_TABLES (targets in PLANNED_NODES) and ROUTE_TABLES / DECLARED_NODES stay the
# drawn set. S12, S13, S28 and S29 build the nodes and move a table into ROUTE_TABLES when its
# picture draws it. ALL_ROUTE_TABLES is every route the runtime knows.


class TriageRoute(StrEnum):
    """S25/S26 triage of one W2 idea by its gate results (S13 builds the node)."""

    GOOD = "good"  # every gate passes: the idea goes to the plan writer
    NEEDS_RESEARCH = "needs_research"  # no gate fails, at least one unknown: the gap loop
    REJECT = "reject"  # any gate fails: recorded with the failing gate, never proposed


class OperatorRoute(StrEnum):
    """S23 operator-statement intake: what one signed or marked statement does (S28)."""

    ACCEPTED = "accepted"  # valid, no conflict: taken in with this run's sources
    REFUSED = "refused"  # schema, receipt, slot, type, credential or replay check failed
    DISPUTED = "disputed"  # conflicts with a sourced fact: both kept, one open question
    RETRACT = "retract"  # a correction: new edition, the old fact retracted, never edited
    NEW_ROUND = "new_round"  # arrived after a run started: one operator-triggered round
    CHARTER_SOURCE_NOT_OPERATOR = "charter_source_not_operator"


class PortFailureRoute(StrEnum):
    """A pinned Knowledge input cannot currently be read."""

    PINNED_INPUT_UNAVAILABLE = "pinned_input_unavailable"


class ReviewerOutcome(StrEnum):
    """S31 layer (i): the in-graph reviewer agent node (model role ``reviewer``)."""

    PASS = "pass"  # no finding blocks: the draft and findings go to the final reviewer
    REVISE = "revise"  # a fixable finding: back to the drafter, bounded by the caller
    ESCALATE = "escalate"  # a finding the node cannot settle: to the final reviewer, flagged


class FinalReviewOutcome(StrEnum):
    """S31 layer (ii): the human final reviewer at the ``interrupt()`` (S5/S14 receipt)."""

    APPROVE = "approve"
    REJECT = "reject"
    CHANGE = "change"


TRIAGE_TARGETS: dict[TriageRoute, str] = {
    TriageRoute.GOOD: "write_plan",
    TriageRoute.NEEDS_RESEARCH: "request_knowledge",
    TriageRoute.REJECT: "record_rejection",
}

OPERATOR_TARGETS: dict[OperatorRoute, str] = {
    OperatorRoute.ACCEPTED: "take_in_statement",
    OperatorRoute.REFUSED: "refuse_statement",
    OperatorRoute.DISPUTED: "raise_open_question",
    OperatorRoute.RETRACT: "retract_fact",
    OperatorRoute.NEW_ROUND: "start_operator_round",
    OperatorRoute.CHARTER_SOURCE_NOT_OPERATOR: "stop_with_alarm",
}

PORT_FAILURE_TARGETS: dict[PortFailureRoute, str] = {
    PortFailureRoute.PINNED_INPUT_UNAVAILABLE: "wait_again",
}

REVIEWER_TARGETS: dict[ReviewerOutcome, str] = {
    ReviewerOutcome.PASS: "final_review",
    ReviewerOutcome.REVISE: "revise_draft",
    ReviewerOutcome.ESCALATE: "final_review",
}

FINAL_REVIEW_TARGETS: dict[FinalReviewOutcome, str] = {
    FinalReviewOutcome.APPROVE: "commit_edition",
    FinalReviewOutcome.REJECT: "record_rejection",
    FinalReviewOutcome.CHANGE: "revise_draft",
}

PLANNED_ROUTE_TABLES = {
    "TriageRoute": TRIAGE_TARGETS,
    "OperatorRoute": OPERATOR_TARGETS,
    "PortFailureRoute": PORT_FAILURE_TARGETS,
    "ReviewerOutcome": REVIEWER_TARGETS,
    "FinalReviewOutcome": FINAL_REVIEW_TARGETS,
}

ALL_ROUTE_TABLES = {**ROUTE_TABLES, **PLANNED_ROUTE_TABLES}

PLANNED_NODES: frozenset[str] = frozenset(
    {
        "write_plan",
        "take_in_statement",
        "refuse_statement",
        "raise_open_question",
        "retract_fact",
        "start_operator_round",
        "stop_with_alarm",
        "wait_again",
        "final_review",
        "revise_draft",
    }
)

assert not PLANNED_NODES & DECLARED_NODES
assert set().union(*(set(t.values()) for t in PLANNED_ROUTE_TABLES.values())) <= (
    PLANNED_NODES | DECLARED_NODES
)

GateResult = str  # "pass" | "fail" | "unknown" (S26 CriterionResult.result)


def route_triage(gates: dict[str, GateResult]) -> TriageRoute:
    """S26 rule: any fail -> reject; no fail and any unknown -> needs_research; else good.

    No gate result at all is not a pass: it is ``needs_research``.
    """
    results = set(gates.values())
    if not results <= {"pass", "fail", "unknown"}:
        return TriageRoute.REJECT  # an unreadable gate result never lets an idea through
    if "fail" in results:
        return TriageRoute.REJECT
    if "unknown" in results or not results:
        return TriageRoute.NEEDS_RESEARCH
    return TriageRoute.GOOD


def route_operator(
    *,
    valid: bool,
    correction: bool = False,
    conflicts_with_source: bool = False,
    run_started: bool = False,
    charter_source_not_operator: bool = False,
) -> OperatorRoute:
    """S23 intake order: refuse first, then correction, conflict, timing, accept.

    An invalid charter source stops with an alarm. A refused statement never reaches the later checks; a correction retracts even when it
    conflicts; timing applies only to a valid, plain statement (S28 may split timing out).
    """
    if charter_source_not_operator:
        return OperatorRoute.CHARTER_SOURCE_NOT_OPERATOR
    if not valid:
        return OperatorRoute.REFUSED
    if correction:
        return OperatorRoute.RETRACT
    if conflicts_with_source:
        return OperatorRoute.DISPUTED
    if run_started:
        return OperatorRoute.NEW_ROUND
    return OperatorRoute.ACCEPTED


def route_pinned_input(*, available: bool) -> PortFailureRoute | None:
    return None if available else PortFailureRoute.PINNED_INPUT_UNAVAILABLE


def route_reviewer(*, blocking: int, fixable: int, revisions_left: int) -> ReviewerOutcome:
    """Reviewer node: a blocking finding, or a fixable one with no revision left, escalates."""
    if blocking or (fixable and revisions_left <= 0):
        return ReviewerOutcome.ESCALATE
    if fixable:
        return ReviewerOutcome.REVISE
    return ReviewerOutcome.PASS


def route_final_review(decision: str) -> FinalReviewOutcome:
    return FinalReviewOutcome(decision)
