"""Standalone composition of the plan loop (S30 "left for S31"; as built: engineering/S17b.md).

Ports for the runtime's own composition, built only on existing stores and checks:

- ``ReviewedPlans`` resolves a plan digest to its immutable draft only when a recorded,
  matching human approval exists (content store plus the receipt consumption ledger).
- ``MeasurementEvidence`` reads a pinned measurement and attests a ``TargetCheck``: by its
  source pin, or by an operator receipt that binds the exact measurement body.
- ``watched_triggers`` maps reviewed W2 revisit predicates to catalogue slots.
- ``RequeueQueue`` hands each fired watch to W2 once, keyed by the stable watch identity.
- ``current_edition`` follows signed approvals only.

Nothing here schedules, sends or signs. The cadence runner (S19) calls these from a
workload port; it stays disabled by default. No host agent, chat service or network is used.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import model_validator

from ..contracts import digest
from .contracts import ID, Closed, Hash, NonNegDecimal, Pin, Time
from .interfaces import PlanDraft
from .knowledge import EditionDecision
from .knowledge_edition import CATALOGUE, EditionContent, EditionDraft
from .knowledge_intake import PinnedInputUnavailable, StatementReceiptAdapter
from .operator_intake import (
    OUTCOME_SLOT,
    Fact,
    Intake,
    OperatorRegistry,
    OperatorStatement,
    SlotSpec,
    check_statement,
)
from .plan_loop import ActionTarget, OperatorEvidence, TargetCheck, WatchedTrigger
from .receipt_verifier import envelope_digest
from .review_authority import ConsumptionRecord, SignedReviewReceipt
from .routes import FinalReviewOutcome, TriageRoute


# ---------------------------------------------------------------- 1. reviewed plans
class PlanApproval(Closed):
    """Stored link from a sealed plan to the signed envelope that approved it."""

    plan: Pin
    review: Pin
    receipt_id: ID
    receipt_digest: Hash


class PlanNotApproved(ValueError):
    pass


def _approves(envelope: SignedReviewReceipt, artifact_digest: str, kind: str) -> bool:
    output = envelope.receipt.approved_output
    return (
        envelope.binding.kind == kind
        and envelope.binding.artifact_digest == artifact_digest
        and envelope.receipt.decision == "accept"
        and output is not None
        and output.sha256 == artifact_digest
    )


def _approves_plan(content, envelope, plan):
    if _approves(envelope, plan.sha256, "plan"):
        return True
    from .item_review import REVIEW_PIN, ItemReview, plan_items, selected_plan

    receipt = envelope.receipt
    if (envelope.binding.kind != "plan" or receipt.decision != "supersede" or receipt.approved_output != plan
            or receipt.subject.sha256 != envelope.binding.artifact_digest
            or not receipt.candidate or receipt.candidate.id != REVIEW_PIN):
        return False
    ballot = content.get(receipt.candidate, ItemReview)
    proposal = content.get(receipt.subject, PlanDraft)
    keep = {ident for ident, choice in ballot.choices.items() if choice.selected}
    return (ballot.subject == receipt.subject and ballot.research is None
            and ballot.choices.keys() == plan_items(proposal).keys() and 0 < len(keep) < len(ballot.choices)
            and content.get(plan, PlanDraft) == selected_plan(proposal, receipt.subject, keep))


def record_plan_approval(content: EditionContent, state: Mapping) -> Pin:
    """Store the approval of a finished plan operation. Any other end state is refused."""
    artifact, row = state.get("artifact"), state.get("owner_plan")
    try:
        envelope = SignedReviewReceipt.model_validate_json(state.get("receipt_envelope") or "")
    except ValueError:
        raise PlanNotApproved("the plan operation holds no signed decision") from None
    if (
        state.get("decision") not in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE)
        or artifact is None
        or row is None
        or state.get("approved_digest") != artifact.pin.sha256
        or row.payload_sha256 != artifact.pin.sha256
        or envelope.receipt_id != state.get("receipt_id")
        or envelope_digest(envelope) != state.get("receipt_digest")
        or not _approves_plan(content, envelope, artifact.pin)
    ):
        raise PlanNotApproved("the signed decision does not approve this sealed plan")
    content.get(artifact.pin, PlanDraft)  # the sealed body must still match its pin
    return content.put(
        "plan-approval",
        PlanApproval(
            plan=artifact.pin,
            review=content.put("plan-review", envelope),
            receipt_id=envelope.receipt_id,
            receipt_digest=envelope_digest(envelope),
        ),
    )


@dataclass(frozen=True)
class ReviewedPlans:
    """The S30 ``ReviewedPlan`` port. A pinned draft alone is never enough.

    ``approvals`` lists stored ``PlanApproval`` pins; ``consumed`` is the verifier's
    consumption ledger. The receipt was verified when it was consumed at the interrupt;
    here the stored envelope must be that consumed one and must approve this exact plan.
    """

    content: EditionContent
    approvals: Callable[[], Iterable[Pin]]
    consumed: Callable[[], Iterable[ConsumptionRecord]]

    def __call__(self, plan_id: str) -> PlanDraft:
        used = {(record.receipt_id, record.envelope_digest) for record in self.consumed()}
        for pin in self.approvals():
            try:
                record = self.content.get(pin, PlanApproval)
                if record.plan.sha256 != plan_id:
                    continue
                envelope = self.content.get(record.review, SignedReviewReceipt)
                plan = self.content.get(record.plan, PlanDraft)
            except PinnedInputUnavailable:
                continue
            if (
                record.review.sha256 == record.receipt_digest == envelope_digest(envelope)
                and envelope.receipt_id == record.receipt_id
                and (record.receipt_id, record.receipt_digest) in used
                and _approves_plan(self.content, envelope, record.plan)
            ):
                return plan
        raise PlanNotApproved("no recorded human approval binds this plan")


# ---------------------------------------------------------------- 2. measurements
class Measurement(Closed):
    """The full measurement body. A source pin or an operator receipt binds all of it."""

    target: ActionTarget
    observed_at: Time
    result: Literal["met", "not_met", "unknown"]
    measured_value: NonNegDecimal | None = None
    reason: ID | None = None

    def check(self, **evidence: Pin | OperatorEvidence) -> TargetCheck:
        return TargetCheck(
            target=self.target,
            observed_at=self.observed_at,
            result=self.result,
            measured_value=self.measured_value,
            reason=self.reason,
            **evidence,
        )


# Only this reader lets an operator statement carry an outcome; checked intake still refuses it.
MEASUREMENT_CATALOGUE = (
    SlotSpec(slot=OUTCOME_SLOT, model="spe", value_type="target_check", public_allowed=False),
)
_TARGET_KEYS = ("plan_id", "idea_id", "order", "goal_id", "measure", "target", "due_at", "stop_rule")


@dataclass(frozen=True)
class MeasurementEvidence:
    """Pinned measurement reader and the ``EditionFollowup.verify_evidence`` port.

    Source route: the pin is the digest of the measurement body. Operator route: a signed
    statement with one ``spe.outcomes`` claim; the receipt binds the statement digest, and
    the claim must equal the typed check exactly. ``now`` is the round's learned cutoff.
    """

    content: EditionContent
    registry: OperatorRegistry | None = None
    receipts: StatementReceiptAdapter | None = None
    statements: Callable[[str], Pin] | None = None
    now: datetime | None = None

    def from_source(self, pin: Pin) -> TargetCheck:
        return self.content.get(pin, Measurement).check(source=pin)

    def from_operator(self, pin: Pin) -> TargetCheck:
        if self.registry is None or self.receipts is None or self.now is None:
            raise ValueError("operator measurement evidence is not configured")
        statement = self.content.get(pin, OperatorStatement)
        codes = check_statement(
            statement,
            registry=self.registry,
            verifier=self.receipts,
            now=self.now,
            catalogue=MEASUREMENT_CATALOGUE,
        )
        if codes or statement.kind != "fact" or len(statement.claims) != 1 or statement.said_at > self.now:
            raise ValueError(f"operator measurement refused: {','.join(codes) or 'statement_invalid'}")
        (claim,) = statement.claims
        value = dict(claim.value) if isinstance(claim.value, dict) else {}
        if claim.supersedes is not None or not set(_TARGET_KEYS) <= set(value):
            raise ValueError("operator measurement refused: statement_invalid")
        target = {key: value.pop(key) for key in _TARGET_KEYS}
        body = {"target": {**target, "order": int(target["order"])}, "observed_at": claim.as_of.isoformat()}
        check = Measurement.model_validate_json(json.dumps({**body, **value})).check(
            operator=OperatorEvidence(
                statement_id=statement.statement_id,
                receipt_digest=self.receipts.receipt_digest(statement.mark),
            )
        )
        if check.fact().value != claim.value:
            raise ValueError("operator measurement refused: body is not the signed claim")
        return check

    def verify(self, check: TargetCheck) -> bool:
        try:
            if check.source is not None:
                return self.from_source(check.source) == check
            if check.operator is None or self.statements is None:
                return False
            return self.from_operator(self.statements(check.operator.statement_id)) == check
        except (KeyError, OSError, ValueError):
            return False


# ---------------------------------------------------------------- 3. watches and re-queue
class RevisitRule(Closed):
    predicate: ID
    slot: ID


class RevisitMap(Closed):
    """Reviewed table: one revisit predicate text to one catalogue slot."""

    version: ID
    rules: tuple[RevisitRule, ...]

    @model_validator(mode="after")
    def _known_slots(self) -> RevisitMap:
        known = {spec.slot for spec in CATALOGUE.slots}
        predicates = [rule.predicate for rule in self.rules]
        if len(set(predicates)) != len(predicates) or any(rule.slot not in known for rule in self.rules):
            raise ValueError("each predicate maps once, to a catalogue slot")
        return self


# S27: the revisit trigger of a parked or rejected idea becomes a watched slot.
WATCHED_ROUTES = frozenset({TriageRoute.NEEDS_RESEARCH, TriageRoute.REJECT})


def slot_digests(facts: Iterable[Fact]) -> dict[str, str]:
    """One digest per slot over its supported facts; an empty slot has no entry."""
    rows: dict[str, list[list]] = {}
    for fact in facts:
        if fact.status == "supported":
            rows.setdefault(fact.slot, []).append([fact.fact_id, fact.value, fact.as_of.isoformat()])
    return {slot: digest(sorted(items, key=lambda item: item[0])) for slot, items in rows.items()}


def watch_id(watch: WatchedTrigger) -> str:
    """Stable identity; equal to the event the plan loop records in ``fired``."""
    return digest(watch.model_dump(mode="json"))


def watched_triggers(
    body: Mapping, committed_digest: str, mapping: RevisitMap, slot_values: Mapping[str, str]
) -> tuple[tuple[WatchedTrigger, ...], tuple[str, ...]]:
    """Watches for the parked and rejected ideas of one approved triage body.

    Returns the watches and the idea IDs whose predicate has no reviewed slot. Those are
    reported, never guessed. ``slot_values`` are the digests of the edition the triage read.
    """
    if digest(body) != committed_digest:
        raise ValueError("the triage body is not the approved one")
    slots = {rule.predicate: rule.slot for rule in mapping.rules}
    ideas = {row["idea"]["id"]: Pin(**row["idea"]) for row in body["candidates"]}
    watches, unresolved = [], []
    for idea_id in sorted(body["routes"]):
        if body["routes"][idea_id] not in WATCHED_ROUTES:
            continue
        slot = slots.get(body["revisit_triggers"].get(idea_id))
        if slot is None or idea_id not in ideas:
            unresolved.append(idea_id)
            continue
        watches.append(WatchedTrigger(idea=ideas[idea_id], slot=slot, baseline=slot_values.get(slot)))
    return tuple(watches), tuple(unresolved)


class RequeueRow(Closed):
    watch_id: Hash
    idea: Pin
    slot: ID
    state: Literal["pending", "consumed"] = "pending"


@dataclass
class RequeueQueue:
    """Durable in the final design (unique watch key in SQLite); in memory on fixtures."""

    rows: dict[str, RequeueRow] = field(default_factory=dict)

    def offer(self, loop_state: Mapping) -> tuple[RequeueRow, ...]:
        """Queue the fired watches of the checkpointed plan-loop state, each identity once."""
        watches = {watch_id(watch): watch for watch in loop_state.get("watched", ())}
        added = []
        for event in loop_state.get("fired", ()):
            watch = watches.get(event)
            if watch is None or event in self.rows:
                continue
            self.rows[event] = RequeueRow(watch_id=event, idea=watch.idea, slot=watch.slot)
            added.append(self.rows[event])
        return tuple(added)

    def consume(self, start: Callable[[RequeueRow], None]) -> tuple[RequeueRow, ...]:
        """Hand each pending row to W2, then mark it. A consumed row is never handed over again.

        ``start`` must be idempotent on ``watch_id`` (use it as the W2 thread key): if it is
        interrupted, the row stays pending and the replay calls it with the same identity.
        """
        done = []
        for key in sorted(self.rows):
            row = self.rows[key]
            if row.state != "pending":
                continue
            start(row)
            self.rows[key] = row.model_copy(update={"state": "consumed"})
            done.append(self.rows[key])
        return tuple(done)


# ---------------------------------------------------------------- 4. current edition
def current_edition(content: EditionContent, genesis: Pin, decisions: Iterable[EditionDecision]) -> Pin:
    """Follow signed approvals from ``genesis``. Drafts, rejections and changes never advance it."""
    following: dict[str, Pin] = {}
    for record in decisions:
        artifact = record.artifact
        if (
            record.decision != FinalReviewOutcome.APPROVE
            or artifact.review is None
            or artifact.supersedes is None
            or record.approved_digest != artifact.pin.sha256
        ):
            continue
        try:
            envelope = content.get(artifact.review, SignedReviewReceipt)
        except PinnedInputUnavailable:
            continue
        if envelope_digest(envelope) != record.receipt_digest or not _approves(
            envelope, artifact.pin.sha256, envelope.binding.kind
        ):
            continue
        if following.setdefault(artifact.supersedes.sha256, artifact.pin) != artifact.pin:
            raise ValueError("two approved editions share one parent")
    current, seen = genesis, set()
    while current.sha256 in following and current.sha256 not in seen:
        seen.add(current.sha256)
        current = following[current.sha256]
    return current



def accepted_edition_intake(content: EditionContent, edition: Pin) -> tuple[Intake, ...]:
    """Read checked intake only through the caller's current approved edition pin."""
    return tuple(content.get(ref, Intake) for ref in content.get(edition, EditionDraft).accepted)
