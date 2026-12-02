"""Pinned Knowledge drafts: coverage, provenance, and an explicit parent delta."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads
from unicodedata import normalize
from typing import Literal, TypeVar

from ..contracts import digest
from .contracts import ID, Artifact, Closed, Context, Hash, Pin, Ref
from .interfaces import Desk, DeskResult, EditionView, KnowledgeState, ReviewerFinding, SlotCoverage
from .knowledge_intake import STOP_WITH_ALARM, WAIT_AGAIN, IntakeUpdate, PinnedInputUnavailable
from .operator_intake import (
    CHARTER_SLOTS,
    FIXTURE_CATALOGUE,
    OUTCOME_SLOT,
    Charter,
    Fact,
    Intake,
    OperatorQuestion,
    SlotSpec,
    _value_fits,
    charter_from_facts,
    is_truth,
    reconcile_charter_questions,
    truth_is_current,
    truth_slot,
)
from .plan_loop import EditionFollowup, TargetCheck, selected_targets
from .routes import FailureRoute
from .state import Failure


class WorldModelSlot(SlotSpec):
    desk: Desk
    freshness_days: int
    money: bool = False


class SlotCatalogue(Closed):
    version: Literal["world-model-slots.v1"] = "world-model-slots.v1"
    slots: tuple[WorldModelSlot, ...]


SPE_MONEY = frozenset(
    {
        "spe.treasury.balance",
        "spe.endowment.principal",
        "spe.endowment.yield_rule",
        "spe.endowment.draw_rule",
        "spe.budget.approved",
        "spe.budget.spent",
        "spe.budget.model_run_cap",
    }
)
_EXTRA = (
    ("spe.treasury.as_of_block", "decimal"),
    ("spe.endowment.principal", "decimal"),
    ("spe.endowment.yield_rule", "text"),
    ("spe.endowment.draw_rule", "text"),
    ("spe.budget.spent", "decimal"),
    ("spe.budget.model_run_cap", "decimal"),
    ("spe.tools.runtime", "text"),
    ("spe.tools.data_access", "text"),
    ("spe.tools.model_access", "text"),
    ("spe.people.owner", "text"),
    ("spe.people.availability", "text"),
    ("spe.limits.hold", "text"),
)


def _catalogue_slot(spec: SlotSpec) -> WorldModelSlot:
    desk = {"spe": "spe", "livepeer": "livepeer", "world": "market_competitor"}[spec.model]
    return WorldModelSlot(
        **spec.model_dump(),
        desk=desk,
        freshness_days={"spe": 7, "livepeer": 3, "world": 30}[spec.model],
        money=spec.slot in SPE_MONEY,
    )


CATALOGUE = SlotCatalogue(
    slots=(
        *map(_catalogue_slot, FIXTURE_CATALOGUE),
        *(
            _catalogue_slot(
                SlotSpec(
                    slot=slot, model="spe", value_type=kind, public_allowed=not slot.startswith("spe.people.")
                )
            )
            for slot, kind in _EXTRA
        ),
        WorldModelSlot(
            slot="world.technology.video",
            model="world",
            desk="world_technology",
            freshness_days=30,
            value_type="text",
        ),
    )
)


# Keep the catalogue used by existing pinned fixtures byte-for-byte identical.
TRUTH_CATALOGUE = SlotCatalogue(slots=(*CATALOGUE.slots, *(
    _catalogue_slot(SlotSpec(slot=truth_slot(view), model=view, value_type="truth", public_allowed=False))
    for view in ("world", "livepeer", "spe")
)))


class EditionDraft(Closed):
    parent: Pin | None
    catalogue: Pin
    facts: tuple[Pin, ...]
    accepted: tuple[Pin, ...]
    questions: tuple[OperatorQuestion, ...]
    charter: Charter
    coverage: Pin
    update_record: Pin | None
    desk_results: tuple[DeskResult, ...] = ()
    desk_failures: tuple[Failure, ...] = ()
    revision_findings: tuple[ReviewerFinding, ...] = ()
    pending_update: Pin | None = None

    def wire(self) -> dict:
        body = self.model_dump(mode="json", by_alias=True)
        for key in ("desk_results", "desk_failures", "revision_findings", "pending_update"):
            if not body[key]:
                del body[key]
        return body


class FactReason(Closed):
    fact_id: ID
    before: Fact | None
    after: Fact
    inputs: tuple[ID, ...]
    reason: str


class UpdateRecord(Closed):
    parent_digest: Hash
    new_inputs: tuple[ID, ...]
    changes: tuple[FactReason, ...]


class InvalidEdition(ValueError):
    pass


class CharterSourceNotOperator(InvalidEdition):
    pass


Value = TypeVar("Value", bound=Closed)


@dataclass(frozen=True)
class EditionContent:
    """Content-addressed storage. Writes are idempotent; reads verify the pin."""

    read: Callable[[Pin], bytes]
    write: Callable[[Pin, bytes], None]

    def get(self, pin: Pin, schema: type[Value]) -> Value:
        try:
            value = schema.model_validate_json(self.read(pin))
            if digest(self._wire(value)) != pin.sha256:
                raise ValueError
            return value
        except (KeyError, ValueError, OSError):
            raise PinnedInputUnavailable() from None

    @staticmethod
    def _wire(value: Closed) -> dict:
        return (
            value.wire() if isinstance(value, EditionDraft) else value.model_dump(mode="json", by_alias=True)
        )

    def put(self, name: str, value: Closed) -> Pin:
        body = self._wire(value)
        pin = Pin(id=name, version="1", sha256=digest(body))
        self.write(pin, dumps(body, separators=(",", ":")).encode())
        return pin

    def accept(self, intake: Intake) -> Pin:
        return self.put("operator-intake", intake)


def _index(facts: Iterable[Fact]) -> dict[str, Fact]:
    indexed: dict[str, Fact] = {}
    specs = {spec.slot: spec for spec in TRUTH_CATALOGUE.slots}
    for fact in facts:
        spec = specs.get(fact.slot)
        if spec is None or spec.model != fact.model or fact.fact_id in indexed:
            raise InvalidEdition("fact_slot_or_identity_invalid")
        if fact.status == "unknown":
            if fact.value is not None:
                raise InvalidEdition("unknown_fact_not_null")
        elif not _value_fits(fact.value, spec.value_type):
            raise InvalidEdition("fact_value_invalid")
        indexed[fact.fact_id] = fact
    return indexed


def validate_update(parent: Pin, before: Iterable[Fact], after: Iterable[Fact], update: UpdateRecord) -> None:
    if update.parent_digest != parent.sha256:
        raise InvalidEdition("wrong_update_parent")
    old, new = _index(before), _index(after)
    if old.keys() - new.keys():
        raise InvalidEdition("fact_removed_without_retraction")
    changed = {key for key, fact in new.items() if old.get(key) != fact}
    if {reason.fact_id for reason in update.changes} != changed or len(update.changes) != len(changed):
        raise InvalidEdition("missing_or_duplicate_fact_reason")
    for change in update.changes:
        key = change.fact_id
        if (
            change.before != old.get(key)
            or change.after != new[key]
            or not change.reason.strip()
            or not change.inputs
            or not set(change.inputs) <= set(update.new_inputs)
        ):
            raise InvalidEdition("invalid_fact_reason")


def coverage_for(facts: Iterable[Fact], *, now: datetime) -> tuple[SlotCoverage, ...]:
    by_slot: dict[str, list[Fact]] = {}
    indexed = _index(facts)
    catalogue = TRUTH_CATALOGUE if any(is_truth(f) for f in indexed.values()) else CATALOGUE
    for fact in indexed.values():
        if fact.status != "retracted" and (not is_truth(fact) or truth_is_current(fact, now)):
            by_slot.setdefault(fact.slot, []).append(fact)
    rows = []
    for spec in catalogue.slots:
        active = by_slot.get(spec.slot, [])
        supported = [f for f in active if f.status == "supported"]
        if any(f.status == "disputed" for f in active):
            status = "disputed"
        elif supported:
            fresh = any(now - f.as_of <= timedelta(days=spec.freshness_days) for f in supported)
            status = "filled" if fresh or spec.value_type == "truth" else "stale"
        else:
            status = "unknown" if active or spec.money else "empty"
        rows.append(
            SlotCoverage(
                model=spec.model,
                slot=spec.slot,
                desk=spec.desk,
                status=status,
                fact_ids=tuple(sorted(f.fact_id for f in active)),
            )
        )
    return tuple(rows)


def initial_money_facts(now: datetime) -> tuple[Fact, ...]:
    catalogue_digest = digest(CATALOGUE.model_dump(mode="json"))
    return tuple(
        Fact(
            fact_id=f"initial:{spec.slot}",
            slot=spec.slot,
            model=spec.model,
            value=None,
            as_of=now,
            provenance="sourced",
            source_pin=catalogue_digest,
            status="unknown",
        )
        for spec in CATALOGUE.slots
        if spec.money
    )


def derive_charter(facts: Iterable[Fact], accepted: tuple[Intake, ...]) -> Charter:
    statements = {record.statement.statement_id: record.statement for record in accepted}
    checked = {fact.fact_id: fact for record in accepted for fact in record.facts}
    winners: dict[tuple[str, str], Fact] = {}
    for fact in sorted(facts, key=lambda f: (f.as_of, f.fact_id)):
        if fact.slot not in CHARTER_SLOTS:
            continue
        if fact.provenance != "operator_stated":
            raise CharterSourceNotOperator("charter_source_not_operator")
        if fact.status != "supported":
            continue
        if checked.get(fact.fact_id) != fact:
            raise CharterSourceNotOperator("charter_source_not_operator")
        value = fact.value
        identity = value["id"] if isinstance(value, dict) else ""
        winners[fact.slot, identity] = fact
    goals_and_limits = [f for f in winners.values() if f.slot != "spe.charter.priority"]
    try:
        charter = charter_from_facts(goals_and_limits, statements)
        priority = winners.get(("spe.charter.priority", ""))
        if priority is None:
            return charter
        # The original checked priority fact stays intact; only the view omits unknown IDs.
        known = {goal.id for goal in charter.goals}
        ordered = tuple(dict.fromkeys(item for item in priority.value if item in known))
        return Charter(goals=charter.goals, red_lines=charter.red_lines, priority=ordered)
    except ValueError as exc:
        if str(exc) == "charter_source_not_operator":
            raise CharterSourceNotOperator("charter_source_not_operator") from None
        raise InvalidEdition("charter_fact_invalid") from None


def _equivalent_value(a: Fact, b: Fact) -> bool:
    if a.slot == "spe.treasury.address":
        return str(a.value).lower() == str(b.value).lower()
    return Decimal(str(a.value)) == Decimal(str(b.value))


def checked_source_facts(facts: tuple[Fact, ...], *, cutoff: datetime) -> tuple[Fact, ...]:
    public_slots = {spec.slot for spec in CATALOGUE.slots if spec.public_allowed}
    for fact in _index(facts).values():
        if fact.slot in CHARTER_SLOTS:
            raise CharterSourceNotOperator("charter_source_not_operator")
        if fact.provenance != "sourced" or fact.slot not in public_slots:
            raise InvalidEdition("source_provenance_invalid")
        if fact.as_of > cutoff:
            raise InvalidEdition("fact_after_cutoff")
    return facts


def fact_source(content: EditionContent, fact: Fact) -> str:
    # Older live editions also retain this exact public record. Its content pin
    # includes the fetch time and cursor, so use the publisher's record identity.
    if fact.provenance == "sourced" and fact.fact_id.startswith("observation:"):
        raw = content.read(Pin(id="observation", version="1", sha256=fact.source_pin))
        if sha256(raw).hexdigest() != fact.source_pin:
            raise PinnedInputUnavailable("Public source record differs from its pin")
        record = loads(raw)["record"]
        feed = fact.fact_id.split(":", 2)[1]
        return f"{feed}/{record['record_id']}"
    return fact.source_pin or fact.statement_id or dumps(sorted(fact.input_fact_ids))


def value_fingerprint(fact: Fact) -> str:
    def normalized(value):
        if isinstance(value, str):
            return " ".join(normalize("NFC", value).split())
        if isinstance(value, list):
            return [normalized(item) for item in value]
        if isinstance(value, dict):
            return {k: normalized(v) for k, v in value.items()}
        return value

    value = normalized(fact.value)
    spec = next((s for s in CATALOGUE.slots if s.slot == fact.slot), None)
    if value is not None and spec and spec.value_type == "decimal":
        # Decimal equality is exact, including trailing zeros. Avoid context rounding.
        number = Decimal(value).as_tuple()
        digits = "".join(map(str, number.digits))
        significant = digits.rstrip("0")
        value = [number.sign, significant, number.exponent + len(digits) - len(significant)] if significant else 0
    if fact.slot == "spe.treasury.address" and isinstance(value, str):
        value = value.lower()
    return digest(value)


def reconcile(
    parent: Pin,
    before: tuple[Fact, ...],
    incoming: tuple[Fact, ...],
    new_records: tuple[Intake, ...],
    questions: tuple[OperatorQuestion, ...],
    *,
    source_identity: Callable[[Fact], str] = lambda fact: fact.source_pin,
    outcome_facts: tuple[Fact, ...] = (),
    pending: tuple[FactReason, ...] = (),
    cutoff: datetime | None = None,
) -> tuple[tuple[Fact, ...], UpdateRecord, tuple[OperatorQuestion, ...]]:
    old = _index(before)
    facts = dict(old)
    causes: dict[str, set[str]] = {}
    inputs: set[str] = set()

    def record(fact: Fact, source: str) -> None:
        previous = facts.get(fact.fact_id)
        if previous is not None:
            # Re-reading a source must not undo the reconciliation status on its fact.
            if previous.model_copy(update={"status": fact.status}) != fact:
                raise InvalidEdition("fact_identity_conflict")
            return
        facts[fact.fact_id] = fact
        causes.setdefault(fact.fact_id, set()).add(source)

    if pending:
        fresh = {(f.slot, source_identity(f)) for f in incoming}
        for change in pending:
            fact = change.after
            if old.get(fact.fact_id) != change.before or (cutoff and fact.as_of > cutoff):
                continue
            if fact.provenance == "sourced" and (fact.slot, source_identity(fact)) in fresh:
                continue
            facts[fact.fact_id] = fact
            causes.setdefault(fact.fact_id, set()).update(change.inputs)
            inputs.update(change.inputs)

    seen = set()
    live_records = {}
    for fact in sorted(before, key=lambda f: (f.as_of, f.fact_id)):
        if fact.provenance == "sourced":
            source = fact.slot, source_identity(fact)
            seen.add((*source, value_fingerprint(fact)))
            if fact.fact_id.startswith("observation:"):
                live_records[source] = fact.fact_id

    for fact in incoming:
        source = fact.slot, source_identity(fact)
        identity = (*source, value_fingerprint(fact))
        if identity in seen:
            continue
        seen.add(identity)
        if fact.fact_id.startswith("observation:"):
            ident = live_records.setdefault(source, fact.fact_id)
            if ident in facts:
                # The publisher edited this record. Keep its edition identity
                # so reviewers see the old and new values side by side.
                facts[ident] = fact.model_copy(update={"fact_id": ident})
                causes.setdefault(ident, set()).add(fact.source_pin)
                inputs.add(fact.source_pin)
                continue
        inputs.add(fact.source_pin)
        record(fact, fact.source_pin)

    for fact in outcome_facts:
        evidence = fact.source_pin or fact.statement_id
        if evidence is None:
            raise InvalidEdition("outcome_evidence_missing")
        inputs.add(evidence)
        record(fact, evidence)

    for item in new_records:
        statement_id = item.statement.statement_id
        inputs.add(statement_id)
        for fact in item.facts:
            record(fact, statement_id)
    for item in new_records:
        statement_id = item.statement.statement_id
        for claim, fact in zip(item.statement.claims, item.facts, strict=True):
            if claim.supersedes is None:
                if item.statement.kind == "correction":
                    raise InvalidEdition("correction_missing_target")
                continue
            target = facts.get(claim.supersedes)
            if (
                target is None
                or target.slot != fact.slot
                or target.fact_id == fact.fact_id
                or target.as_of > fact.as_of
                or target.statement_id == statement_id
            ):
                raise InvalidEdition("invalid_supersession")
            facts[target.fact_id] = target.model_copy(update={"status": "retracted"})
            causes.setdefault(target.fact_id, set()).add(statement_id)

    if cutoff is not None:
        for key, fact in facts.items():
            expired = ((is_truth(fact) and not truth_is_current(fact, cutoff))
                       or (fact.treasury and cutoff >= fact.treasury.until))
            if fact.status == "supported" and expired:
                facts[key] = fact.model_copy(update={"status": "expired"})
                inputs.add(fact.statement_id)
                causes.setdefault(key, set()).add(fact.statement_id)

    by_question = {question.question_id: question for question in questions}
    for slot in ("spe.treasury.address", "spe.treasury.balance"):
        active = [f for f in facts.values() if f.slot == slot and f.status in {"supported", "disputed"}]
        disputed: dict[str, set[str]] = {}
        for source in (f for f in active if f.provenance == "sourced"):
            for operator in (f for f in active if f.provenance == "operator_stated"):
                if not _equivalent_value(source, operator):
                    disputed.setdefault(source.fact_id, set()).update(causes.get(operator.fact_id, ()))
                    disputed.setdefault(operator.fact_id, set()).update(causes.get(source.fact_id, ()))
        for fact in active:
            status = "disputed" if fact.fact_id in disputed else "supported"
            if status != fact.status:
                facts[fact.fact_id] = fact.model_copy(update={"status": status})
                evidence = set(disputed.get(fact.fact_id, ())) or inputs
                causes.setdefault(fact.fact_id, set()).update(evidence)
        key = f"oq:conflict:{slot}"
        if disputed or key in by_question:
            by_question[key] = OperatorQuestion(
                question_id=key,
                slot=slot,
                text=f"Please reconcile the sourced and operator-stated values for {slot}.",
                status="open" if disputed else "closed",
            )

    reasons = {
        "retracted": "The new operator statement supersedes this fact.",
        "expired": "The signed expiry time has passed.",
        "disputed": "The sourced and operator-stated values disagree.",
        "supported": "The pinned inputs support this fact without an active conflict.",
        "unknown": "The pinned input does not establish a value.",
    }
    after = tuple(facts[key] for key in sorted(facts))
    update = UpdateRecord(
        parent_digest=parent.sha256,
        new_inputs=tuple(sorted(inputs)),
        changes=tuple(
            FactReason(
                fact_id=f.fact_id,
                before=old.get(f.fact_id),
                after=f,
                inputs=tuple(sorted(causes.get(f.fact_id, ()))),
                reason=reasons[f.status],
            )
            for f in after
            if f != old.get(f.fact_id)
        ),
    )
    validate_update(parent, before, after, update)
    return after, update, tuple(by_question[key] for key in sorted(by_question))


class CoverageTable(Closed):
    rows: tuple[SlotCoverage, ...]


def narrow_edition(content: EditionContent, draft: EditionDraft, keep: set[str], cutoff: datetime,
                   *, pending: frozenset[str] = frozenset()):
    """Apply only the selected delta to its actual parent. Keep immutable evidence intact."""
    update = content.get(draft.update_record, UpdateRecord)
    parent = content.get(draft.parent, EditionDraft)
    before = tuple(content.get(pin, Fact) for pin in parent.facts)
    facts = _index(before)
    if not keep <= {c.fact_id for c in update.changes}:
        raise InvalidEdition("Selection includes an unknown fact")
    changes = tuple(c for c in update.changes if c.fact_id in keep)
    facts.update((c.fact_id, c.after) for c in changes)
    after = tuple(facts[key] for key in sorted(facts))
    inputs = tuple(sorted({source for c in changes for source in c.inputs}))
    narrowed = update.model_copy(update={"changes": changes, "new_inputs": inputs})
    validate_update(draft.parent, before, after, narrowed)
    pending_update = None
    if pending:
        remaining = tuple(c for c in update.changes if c.fact_id in pending)
        pending_update = content.put("pending-update", update.model_copy(update={
            "changes": remaining, "new_inputs": tuple(sorted({s for c in remaining for s in c.inputs})),
        }))

    # "accepted" records verified intake and protects statement IDs against replay.
    # The facts in this edition determine which of those claims the owner kept.
    accepted = tuple(content.get(p, Intake) for p in draft.accepted)
    charter = derive_charter(after, accepted)
    coverage = coverage_for(after, now=cutoff)
    questions = reconcile_charter_questions(charter, draft.questions)
    questions = tuple(q.model_copy(update={"status": "closed"})
                      if q.question_id.startswith("oq:conflict:")
                      and not any(f.slot == q.slot and f.status == "disputed" for f in after)
                      else q for q in questions)
    catalogue = TRUTH_CATALOGUE if any(is_truth(f) for f in after) else CATALOGUE
    return draft.model_copy(update={
        "facts": tuple(content.put("fact", f) for f in after),
        "charter": charter, "questions": questions,
        "catalogue": content.put(catalogue.version, catalogue),
        "coverage": content.put("coverage", CoverageTable(rows=coverage)),
        "update_record": content.put("update-record", narrowed),
        "pending_update": pending_update,
        "desk_results": tuple(row.model_copy(update={"fact_ids": tuple(i for i in row.fact_ids if i in facts)})
                              for row in draft.desk_results),
    })


def fact_review_key(content, fact):
    return digest([fact.slot, fact_source(content, fact), value_fingerprint(fact), fact.status])


@dataclass(frozen=True)
class EditionSealNode:
    content: EditionContent
    rights: Pin
    source_facts: Callable[[KnowledgeState], tuple[Fact, ...]]
    followup: EditionFollowup | None = None
    target_checks: Callable[[KnowledgeState], tuple[TargetCheck, ...]] | None = None

    rejected: frozenset[str] = frozenset()

    def has_plan_followup(self, state: KnowledgeState, *, context: Context) -> bool:
        if self.followup is None:
            return False
        try:
            if self.target_checks is not None and self.target_checks(state):
                return True
            parent = self.content.get(state["prior_edition"], EditionDraft)
            before = tuple(self.content.get(pin, Fact) for pin in parent.facts)
            accepted = tuple(self.content.get(pin, Intake) for pin in parent.accepted)
            due = {
                target.question_id
                for target in selected_targets(before, self.followup.reviewed_plan, context.cutoff, accepted=accepted)
                if target.due_at <= context.cutoff
            }
            known = {q.question_id for q in parent.questions if q.slot == OUTCOME_SLOT}
            return bool(due - known)
        except (KeyError, OSError, ValueError):
            # Let the normal seal path record the unavailable or invalid input.
            return True

    def __call__(
        self, state: KnowledgeState, *, context: Context, model_port=None, tracer=None
    ) -> IntakeUpdate:
        parent_pin = state["prior_edition"]
        try:
            parent = self.content.get(parent_pin, EditionDraft)
            before = tuple(self.content.get(pin, Fact) for pin in parent.facts)
            new_pins = tuple(row.read_back_ref for row in state.get("statements", ()) if row.read_back_ref)
            new_records = tuple(self.content.get(pin, Intake) for pin in new_pins)
            accepted_pins = tuple(dict.fromkeys((*parent.accepted, *new_pins)))
            accepted = tuple(self.content.get(pin, Intake) for pin in accepted_pins)
            incoming = checked_source_facts(self.source_facts(state), cutoff=context.cutoff)
            pending = self.content.get(parent.pending_update, UpdateRecord).changes if parent.pending_update else ()

            def source_identity(fact):
                return fact_source(self.content, fact)

            questions = parent.questions
            outcome_facts = ()
            if self.followup is not None:
                # Reconcile checked decisions first; an invalid supersession cannot open a question.
                decisions, _, _ = reconcile(parent_pin, before, incoming, new_records, questions,
                                            source_identity=source_identity, pending=pending)
                try:
                    outcome_facts, questions = self.followup.prepare(
                        now=context.cutoff,
                        facts=decisions,
                        checks=self.target_checks(state) if self.target_checks else (),
                        previous=questions,
                        accepted=accepted,
                    )
                except ValueError as exc:
                    raise InvalidEdition(str(exc)) from exc
            facts, update, questions = reconcile(
                parent_pin, before, incoming, new_records, questions, source_identity=source_identity,
                outcome_facts=outcome_facts, pending=pending, cutoff=context.cutoff
            )
            charter = derive_charter(facts, accepted)
            questions = reconcile_charter_questions(charter, questions)
            coverage = coverage_for(facts, now=context.cutoff)
            catalogue = TRUTH_CATALOGUE if any(is_truth(f) for f in facts) else CATALOGUE
            catalogue_pin = self.content.put(catalogue.version, catalogue)
            fact_refs = tuple(self.content.put("fact", fact) for fact in facts)
            coverage_ref = self.content.put("coverage", CoverageTable(rows=coverage))
            update_ref = self.content.put("update-record", update)
            draft = EditionDraft(
                parent=parent_pin,
                catalogue=catalogue_pin,
                facts=fact_refs,
                accepted=accepted_pins,
                questions=questions,
                charter=charter,
                coverage=coverage_ref,
                update_record=update_ref,
                desk_results=tuple(row.model_copy(update={"proposals": ()})
                                   for row in state.get("desk_results", ())),
                desk_failures=state.get("failures", ()),
            )
            if self.rejected:
                keep = {c.fact_id for c in update.changes
                        if fact_review_key(self.content, c.after) not in self.rejected}
                if len(keep) != len(update.changes):
                    draft = narrow_edition(self.content, draft, keep, context.cutoff)
                    coverage_ref, fact_refs, update_ref = draft.coverage, draft.facts, draft.update_record
                    coverage = self.content.get(coverage_ref, CoverageTable).rows
                    questions = draft.questions
            edition = self.content.put("knowledge-edition", draft)
        except CharterSourceNotOperator:
            return {"artifact": None, "intake_target": STOP_WITH_ALARM}
        except InvalidEdition as exc:
            return {
                "artifact": None,
                "failures": (
                    Failure(route=FailureRoute.SUBJECT_MISMATCH, node="seal_edition", detail=str(exc)),
                ),
            }
        except (KeyError, OSError, ValueError):
            return {"artifact": None, "intake_target": WAIT_AGAIN}

        artifact = Artifact(
            schema="spe.artifact.v1",
            pin=edition,
            context=context,
            kind="report",
            intake=[batch.pin for batch in state.get("intake", ())],
            bundle=None,
            output=Ref(pin=edition, private_path=edition.sha256, rights_ref=self.rights),
            created=context.cutoff,
            supersedes=parent_pin,
            coverage=coverage_ref,
            review=None,
        )
        return {
            "artifact": artifact,
            "edition_view": EditionView(
                edition=edition,
                parent=parent_pin,
                coverage=coverage,
                fact_refs=fact_refs,
                update_record=update_ref,
            ),
            "operator_question_ids": tuple(q.question_id for q in questions if q.status == "open"),
            "intake_target": None,
        }
