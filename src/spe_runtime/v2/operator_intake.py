"""S28 operator intake on fixtures (S23 operator input, S24 charter slots).

Design: S23 (operator input) and S24 (SPE goals and limits); as built: engineering note S28.

The runtime's own way in. It stands alone: standard library and pydantic only.

- Adapter B (``write_statement`` and ``python -m spe_runtime.v2.operator_intake say``) takes a
  statement or a document, signs or marks it through ``StatementSigner`` and writes it to the
  inbox. Without a signer it writes an unsigned mark, which intake refuses (fail closed).
- Adapter A (``StatementInbox``) reads statement files from an inbox directory. It never
  writes there.
- ``check_statement`` runs the S23 checks (no model). ``take_in`` turns an accepted statement
  into ``operator_stated`` facts and a ``ReadBack``. It never creates an action record.
- ``Charter`` and ``reconcile_charter_questions`` give the S24 ``spe.charter`` slots.

The receipt check sits behind ``OperatorReceiptVerifier``; S14 builds the real verifier
(``receipt_verifier.verify_operator_receipt``). This module opens no network socket and has
no endpoint; the optional loopback endpoint is a later step. W1 entry points for S12:
``StatementInbox.pending``, ``take_in`` and ``reconcile_charter_questions``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol

from pydantic import Field, ValidationError, model_validator

from ..contracts import digest
from .contracts import ID, Closed, Hash, Time

SCHEMA = "spe.operator_statement.v1"
EMPTY_CHARTER_TEXT = "to be provided by the owner"
Kind = Literal["fact", "correction", "goal_or_limit", "plan_decision"]
Provenance = Literal["sourced", "operator_stated", "derived"]
ValueType = Literal[
    "decimal",
    "text",
    "date",
    "address",
    "charter_goal",
    "charter_priority",
    "charter_red_line",
    "plan_decision",
    "target_check",
    "truth",
]
Model = Literal["world", "livepeer", "spe"]

# Refusal codes. PROPOSED for S9 routes; not in contracts.REJECTIONS or routes.py.
S28_CODES: tuple[str, ...] = (
    "charter_source_not_operator",
    "credential_like_text",
    "kind_slot_mismatch",
    "operator_unknown",
    "receipt_missing",
    "slot_not_operator_writable",
    "slot_unknown",
    "statement_invalid",
    "statement_replayed",
    "value_type_invalid",
)
# Reused S5/S14 codes: receipt_expired, signature_invalid, subject_mismatch, trust_unavailable.


# ---------------------------------------------------------------- slot catalogue (fixture)
class SlotSpec(Closed):
    slot: ID
    model: Model
    value_type: ValueType
    operator_allowed: bool = True
    public_allowed: bool = True


DECISION_SLOT = "spe.decisions"
OUTCOME_SLOT = "spe.outcomes"

# Fixture subset of the S22 catalogue. S22/S12 own the versioned catalogue file.
FIXTURE_CATALOGUE: tuple[SlotSpec, ...] = (
    SlotSpec(slot="spe.treasury.balance", model="spe", value_type="decimal"),
    SlotSpec(slot="spe.treasury.address", model="spe", value_type="address"),
    SlotSpec(slot="spe.budget.approved", model="spe", value_type="decimal", public_allowed=True),
    SlotSpec(slot="spe.people.role", model="spe", value_type="text", public_allowed=False),
    SlotSpec(slot="spe.charter.goal", model="spe", value_type="charter_goal", public_allowed=False),
    SlotSpec(slot="spe.charter.priority", model="spe", value_type="charter_priority", public_allowed=False),
    SlotSpec(slot="spe.charter.red_line", model="spe", value_type="charter_red_line", public_allowed=False),
    SlotSpec(slot="livepeer.network.demand", model="livepeer", value_type="text"),
    SlotSpec(
        slot="livepeer.network.protocol_version", model="livepeer", value_type="text", operator_allowed=False
    ),
    SlotSpec(slot=DECISION_SLOT, model="spe", value_type="plan_decision", public_allowed=False),
    SlotSpec(
        slot=OUTCOME_SLOT,
        model="spe",
        value_type="target_check",
        public_allowed=False,
        operator_allowed=False,
    ),
    SlotSpec(slot="world.markets.price", model="world", value_type="decimal"),
)
CHARTER_SLOTS: tuple[str, ...] = ("spe.charter.goal", "spe.charter.priority", "spe.charter.red_line")


# ---------------------------------------------------------------- records
class TreasuryTerms(Closed):
    unit: Literal["USD", "USDC"]
    until: Time


class Claim(Closed):
    model: Model
    slot: ID
    value: str | list[str] | dict[str, str] | None
    as_of: Time
    treasury: TreasuryTerms | None = Field(default=None, exclude_if=lambda value: value is None)
    supersedes: ID | None = None


class StatementMark(Closed):
    """How adapter B marked the statement. ``unsigned`` is refused at intake."""

    kind: Literal["signed", "unsigned"]
    statement_digest: Hash
    receipt_id: ID | None = None
    issuer: ID | None = None
    key_id: ID | None = None
    alg: ID | None = None
    issued: Time | None = None
    expires: Time | None = None
    signature: ID | None = None

    @model_validator(mode="after")
    def _signed_fields(self) -> StatementMark:
        signed = (
            self.receipt_id,
            self.issuer,
            self.key_id,
            self.alg,
            self.issued,
            self.expires,
            self.signature,
        )
        if self.kind == "signed" and any(v is None for v in signed):
            raise ValueError("a signed mark needs every receipt field")
        if self.kind == "unsigned" and any(v is not None for v in signed):
            raise ValueError("an unsigned mark carries no receipt fields")
        return self


class OperatorStatement(Closed):
    schema_: Literal["spe.operator_statement.v1"] = Field(alias="schema", default=SCHEMA)
    statement_id: ID
    operator: ID
    said_at: Time
    channel: Literal["inbox", "local_command", "local_endpoint"]
    text: str = Field(min_length=1, max_length=20_000)
    document_sha256: Hash | None = None
    kind: Kind
    claims: tuple[Claim, ...] = Field(min_length=1)
    mark: StatementMark


class Fact(Closed):
    fact_id: ID
    model: Model
    slot: ID
    value: str | list[str] | dict[str, str] | None
    as_of: Time
    treasury: TreasuryTerms | None = Field(default=None, exclude_if=lambda value: value is None)
    status: Literal["supported", "disputed", "unknown", "retracted", "expired"] = "supported"
    provenance: Provenance
    source_pin: Hash | None = None
    statement_id: ID | None = None
    receipt_digest: Hash | None = None
    input_fact_ids: tuple[ID, ...] = ()

    @model_validator(mode="after")
    def _evidence(self) -> Fact:
        if self.provenance == "sourced" and (self.source_pin is None or self.statement_id is not None):
            raise ValueError("a sourced fact needs a source pin and no statement")
        if self.provenance == "operator_stated" and (
            self.statement_id is None or self.receipt_digest is None
        ):
            raise ValueError("an operator-stated fact needs a statement ID and a receipt digest")
        if self.provenance == "derived" and not self.input_fact_ids:
            raise ValueError("a derived fact needs its input fact IDs")
        return self


def truth_slot(model: Model) -> str:
    return f"{model}.truth"


def is_truth(fact: Fact | Claim) -> bool:
    return fact.slot == truth_slot(fact.model)


def truth_is_current(fact: Fact, cutoff: datetime) -> bool:
    if fact.status != "supported" or fact.as_of > cutoff:
        return False
    expiry = fact.value.get("expires_at")
    return not expiry or cutoff < datetime.fromisoformat(expiry)


class ReadBackLine(Closed):
    slot: ID
    value: str | list[str] | dict[str, str] | None
    as_of: Time


class ReadBack(Closed):
    """What the runtime recorded, claim by claim. Nothing counts before it exists."""

    statement_id: ID
    statement_digest: Hash
    operator: ID
    kind: Kind
    lines: tuple[ReadBackLine, ...]
    command_like: bool
    note: str
    actions_created: Literal[0] = 0


class OperatorRegistry(Closed):
    operators: tuple[ID, ...]


class Intake(Closed):
    statement: OperatorStatement
    facts: tuple[Fact, ...]
    read_back: ReadBack


# ---------------------------------------------------------------- ports
class StatementBinding(Closed):
    """What a receipt binds; field names match S14 ``OperatorBinding`` minus the policy."""

    statement_id: ID
    operator: ID
    statement_digest: Hash
    channel: ID


class OperatorReceiptVerifier(Protocol):
    """Port. Returns sorted refusal codes; empty means valid. S14 supplies the real one."""

    def verify(self, binding: StatementBinding, mark: StatementMark, *, now: datetime) -> list[str]: ...


class StatementSigner(Protocol):
    """Port for adapter B. Returns a signed mark for the binding."""

    def sign(self, binding: StatementBinding, *, now: datetime) -> StatementMark: ...


# ---------------------------------------------------------------- pure checks
def _secret_patterns() -> tuple[re.Pattern[str], ...]:
    # Built from parts so this file holds no credential-shaped literal.
    words = "|".join(("pass" + "word", "pass" + "phrase", "api[_-]?" + "key", "sec" + "ret", "to" + "ken"))
    return (
        re.compile(r"-----BEGIN [A-Z ]*" + "PRIV" + "ATE KEY"),
        re.compile(r"\b(?:" + words + r")\s*[:=]\s*\S{6,}", re.IGNORECASE),
        re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
        re.compile(r"\b(?:sk|ghp|xoxb|xoxp|AKIA)[-_]?[A-Za-z0-9]{16,}\b"),
    )


_SECRETS = _secret_patterns()
_COMMAND = re.compile(
    r"^\s*(?:please\s+)?(?:send|transfer|pay|sign|execute|run|deploy|publish|post|email|approve|"
    r"buy|sell|swap|withdraw|delete|move)\b",
    re.IGNORECASE,
)


def credential_like(text: str) -> bool:
    return any(p.search(text) for p in _SECRETS)


def _contains_credentials(statement: OperatorStatement) -> bool:
    if any(credential_like(text) for text in (statement.text, statement.statement_id, statement.operator)):
        return True
    return any(
        credential_like(text)
        for claim in statement.claims
        for text in (claim.slot, claim.supersedes or "", json.dumps(claim.value))
    )


def command_like(text: str) -> bool:
    return any(_COMMAND.search(line) for line in text.splitlines() or [text])


def statement_digest(statement: OperatorStatement | Mapping) -> str:
    """Digest of the statement without its mark (what the receipt binds)."""
    body = (
        statement.model_dump(mode="json", by_alias=True) if isinstance(statement, Closed) else dict(statement)
    )
    body.pop("mark", None)
    return digest(body)


def binding_of(statement: OperatorStatement) -> StatementBinding:
    return StatementBinding(
        statement_id=statement.statement_id,
        operator=statement.operator,
        statement_digest=statement_digest(statement),
        channel=statement.channel,
    )


def _value_fits(value: object, value_type: str) -> bool:
    if value_type in {"decimal", "text", "date", "address"}:
        if not isinstance(value, str) or not value:
            return False
        if value_type == "decimal":
            try:
                return Decimal(value).is_finite()
            except InvalidOperation:
                return False
        if value_type == "date":
            return re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None
        if value_type == "address":
            return re.fullmatch(r"0x[0-9a-fA-F]{40}", value) is not None
        return True
    if value_type == "truth":
        if not isinstance(value, dict):
            return False
        if set(value) == {"retract"}:
            return bool(value["retract"].strip())
        if "basis" in value and (value["basis"] != "owner_premise"
                                 or set(value) - {"statement", "source", "basis", "expires_at"}):
            return False
        if "available_owner" in value or "total_usd" in value:
            if (not value.get("available_owner", "").strip() or not value.get("expires_at")
                    or not _value_fits(value.get("total_usd"), "decimal") or Decimal(value["total_usd"]) < 0):
                return False
        if not value.get("statement", "").strip() or set(value) - {
            "statement", "source", "expires_at", "proposal", "available_owner", "total_usd", "basis"
        }:
            return False
        if "expires_at" in value:
            try:
                return datetime.fromisoformat(value["expires_at"]).utcoffset() is not None
            except ValueError:
                return False
        return True
    if value_type == "plan_decision" and isinstance(value, dict):
        keys = ("plan_id", "decision", "reason")
        return _filled(value, (*keys, "idea_id") if "idea_id" in value else keys)
    if value_type == "target_check":
        return (
            isinstance(value, dict)
            and bool(value)
            and all(isinstance(item, str) and item.strip() for item in value.values())
        )
    if value_type == "charter_goal":
        return isinstance(value, dict) and _filled(value, ("id", "words", "success_measure"))
    if value_type == "charter_red_line":
        return isinstance(value, dict) and _filled(value, ("id", "words", "check"))
    if value_type == "charter_priority":
        return isinstance(value, list) and bool(value) and all(isinstance(v, str) and v for v in value)
    return False


def _filled(value: Mapping, keys: tuple[str, ...]) -> bool:
    return set(value) == set(keys) and all(isinstance(value[k], str) and value[k].strip() for k in keys)


def check_statement(
    statement: OperatorStatement,
    *,
    registry: OperatorRegistry,
    verifier: OperatorReceiptVerifier,
    now: datetime,
    catalogue: Sequence[SlotSpec] = FIXTURE_CATALOGUE,
) -> list[str]:
    """S23 checks, no model. Sorted unique refusal codes; empty means accepted."""
    codes: set[str] = set()
    if statement.operator not in registry.operators:
        codes.add("operator_unknown")
    if statement.mark.kind != "signed":
        codes.add("receipt_missing")
    else:
        if statement.mark.statement_digest != statement_digest(statement):
            codes.add("subject_mismatch")
        try:
            codes.update(verifier.verify(binding_of(statement), statement.mark, now=now))
        except Exception:  # noqa: BLE001 - fail closed: a raising verifier refuses
            codes.add("trust_unavailable")
    if _contains_credentials(statement):
        codes.add("credential_like_text")
    slots = {s.slot: s for s in catalogue}
    for claim in statement.claims:
        spec = slots.get(claim.slot)
        if spec is None or spec.model != claim.model:
            codes.add("slot_unknown")
            continue
        if not spec.operator_allowed:
            codes.add("slot_not_operator_writable")
        if claim.treasury and (
            {"spe.treasury.balance": "USDC", "spe.budget.approved": "USD"}.get(claim.slot) != claim.treasury.unit
            or claim.treasury.until <= claim.as_of
        ):
            codes.add("value_type_invalid")
        if not _value_fits(claim.value, spec.value_type):
            codes.add("value_type_invalid")
        if is_truth(claim):
            retract = claim.value.get("retract") if isinstance(claim.value, dict) else None
            if retract != claim.supersedes or bool(retract) != (statement.kind == "correction"):
                codes.add("kind_slot_mismatch")
        is_charter = claim.slot in CHARTER_SLOTS
        if (claim.slot == DECISION_SLOT) != (statement.kind == "plan_decision"):
            codes.add("kind_slot_mismatch")
        if is_charter != (statement.kind == "goal_or_limit"):
            codes.add("kind_slot_mismatch")
    return sorted(codes)


def take_in(statement: OperatorStatement, *, receipt_digest: str) -> tuple[tuple[Fact, ...], ReadBack]:
    """Turn an accepted statement into ``operator_stated`` facts and the read-back.

    Call only after ``check_statement`` returned no codes. Creates no action record: a
    command-like statement is kept as data and the read-back says so.
    """
    facts = tuple(
        Fact(
            fact_id=f"{statement.statement_id}#{i}",
            model=c.model,
            slot=c.slot,
            value=c.value,
            as_of=c.as_of,
            treasury=c.treasury,
            provenance="operator_stated",
            status="retracted" if is_truth(c) and c.supersedes else "supported",
            statement_id=statement.statement_id,
            receipt_digest=receipt_digest,
        )
        for i, c in enumerate(statement.claims)
    )
    is_command = command_like(statement.text)
    note = (
        "Stored as data only. The runtime takes no action on a statement."
        if is_command
        else "Recorded. A correction is a new statement."
    )
    read_back = ReadBack(
        statement_id=statement.statement_id,
        statement_digest=statement_digest(statement),
        operator=statement.operator,
        kind=statement.kind,
        lines=tuple(ReadBackLine(slot=c.slot, value=c.value, as_of=c.as_of) for c in statement.claims),
        command_like=is_command,
        note=note,
    )
    return facts, read_back


# ---------------------------------------------------------------- charter (S24)
class CharterGoal(Closed):
    id: ID
    words: str = Field(min_length=1)
    success_measure: str = Field(min_length=1)


class RedLine(Closed):
    id: ID
    words: str = Field(min_length=1)
    check: ID


class Charter(Closed):
    goals: tuple[CharterGoal, ...] = ()
    priority: tuple[ID, ...] = ()
    red_lines: tuple[RedLine, ...] = ()

    @model_validator(mode="after")
    def _priority_known(self) -> Charter:
        ids = {g.id for g in self.goals}
        if any(p not in ids for p in self.priority):
            raise ValueError("priority names a goal that is not in the charter")
        return self

    def empty_slots(self) -> tuple[str, ...]:
        filled = {"spe.charter.goal": bool(self.goals), "spe.charter.priority": bool(self.priority)}
        filled["spe.charter.red_line"] = bool(self.red_lines)
        return tuple(s for s in CHARTER_SLOTS if not filled[s])

    def view(self) -> dict[str, object]:
        """Edition/plan view: an empty slot shows the owner text."""
        return {
            "spe.charter.goal": [g.model_dump() for g in self.goals] or EMPTY_CHARTER_TEXT,
            "spe.charter.priority": list(self.priority) or EMPTY_CHARTER_TEXT,
            "spe.charter.red_line": [r.model_dump() for r in self.red_lines] or EMPTY_CHARTER_TEXT,
        }


def charter_from_facts(facts: Iterable[Fact], statements: Mapping[str, OperatorStatement]) -> Charter:
    """Build the charter. Every charter fact must match a ``goal_or_limit`` operator claim."""
    goals: dict[str, CharterGoal] = {}
    reds: dict[str, RedLine] = {}
    priority: tuple[str, ...] = ()
    for fact in facts:
        if fact.slot not in CHARTER_SLOTS or fact.status == "retracted":
            continue
        stmt = statements.get(fact.statement_id or "")
        if fact.provenance != "operator_stated" or stmt is None or stmt.kind != "goal_or_limit":
            raise ValueError("charter_source_not_operator")
        if not any(
            (claim.slot, claim.value, claim.as_of) == (fact.slot, fact.value, fact.as_of)
            for claim in stmt.claims
        ):
            raise ValueError("charter_source_not_operator")
        if fact.slot == "spe.charter.goal":
            goal = CharterGoal.model_validate(fact.value)
            goals[goal.id] = goal
        elif fact.slot == "spe.charter.red_line":
            red = RedLine.model_validate(fact.value)
            reds[red.id] = red
        else:
            priority = tuple(fact.value or ())
    return Charter(goals=tuple(goals.values()), priority=priority, red_lines=tuple(reds.values()))


class OperatorQuestion(Closed):
    question_id: ID
    slot: ID
    text: str
    status: Literal["open", "closed"]


_QUESTION_TEXT = {
    "spe.charter.goal": "Please state the SPE's goals, each with how success is measured.",
    "spe.charter.priority": "Please state the SPE's priorities (the goals in order).",
    "spe.charter.red_line": "Please state the SPE's red lines, each with a check the runtime can apply.",
}


def reconcile_charter_questions(
    charter: Charter, questions: Sequence[OperatorQuestion]
) -> tuple[OperatorQuestion, ...]:
    """One open question per empty charter slot, never repeated; closed when the slot fills."""
    empty = set(charter.empty_slots())
    out: list[OperatorQuestion] = []
    seen: set[str] = set()
    for q in questions:
        if q.slot in CHARTER_SLOTS:
            seen.add(q.slot)
            want = "open" if q.slot in empty else "closed"
            if q.status != want:  # closed when filled; the same question reopens on retraction
                q = q.model_copy(update={"status": want})
        out.append(q)
    for slot in CHARTER_SLOTS:
        if slot in empty and slot not in seen:
            out.append(
                OperatorQuestion(
                    question_id=f"oq:{slot}", slot=slot, text=_QUESTION_TEXT[slot], status="open"
                )
            )
    return tuple(out)


# ---------------------------------------------------------------- adapters
class StatementReplayed(ValueError):
    """Same statement ID with other content."""


class _CredentialLikeStatement(ValueError):
    """The statement must not be written or echoed."""


def _file_for(inbox: Path, statement_id: str) -> Path:
    return inbox / f"{digest(statement_id)[:32]}.json"


def _read_inbox_file(path: Path) -> bytes:
    def open_entry(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_entry) as entry:
        if not stat.S_ISREG(os.fstat(entry.fileno()).st_mode):
            raise OSError("inbox entry is not a regular file")
        return entry.read()


def write_statement(inbox: Path, statement: OperatorStatement) -> Literal["written", "unchanged"]:
    """Adapter B write. Same ID and content is idempotent, ignoring mark and send time."""
    if _contains_credentials(statement):
        raise _CredentialLikeStatement("credential_like_text")
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _file_for(inbox, statement.statement_id)
    if not os.path.lexists(target):
        with NamedTemporaryFile(dir=inbox) as staged:
            staged.write(statement.model_dump_json(by_alias=True).encode())
            staged.flush()
            os.fsync(staged.fileno())
            try:
                target.hardlink_to(staged.name)
            except FileExistsError:
                pass  # Compare the winning statement below.
            else:
                directory_fd = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                return "written"
    old = OperatorStatement.model_validate_json(_read_inbox_file(target))
    resend_fields = {"mark", "said_at"}
    if old.model_dump(exclude=resend_fields) != statement.model_dump(exclude=resend_fields):
        raise StatementReplayed("statement_replayed")
    return "unchanged"


@dataclass(frozen=True)
class RawInboxEntry:
    """One file read, before statement-ID suppression."""

    safe_id: str
    body_digest: str | None
    error: str | None
    statement: OperatorStatement | None = None


def parse_inbox_entry(opaque_id: str, body: bytes | None) -> RawInboxEntry:
    if body is None:
        return RawInboxEntry(opaque_id, None, "pinned_input_unavailable")
    body_digest = sha256(body).hexdigest()
    try:
        statement = OperatorStatement.model_validate_json(body)
    except (ValidationError, ValueError):
        return RawInboxEntry(opaque_id, body_digest, "statement_invalid")
    statement_id = statement.statement_id
    safe_id = digest(statement_id) if credential_like(statement_id) else statement_id
    return RawInboxEntry(safe_id, body_digest, None, statement)


class StatementInbox:
    """Adapter A. Reads statement files; never writes in the inbox."""

    def __init__(self, inbox: Path) -> None:
        self.inbox = inbox

    def get(self, statement_id: str) -> OperatorStatement | None:
        try:
            return OperatorStatement.model_validate_json(_read_inbox_file(_file_for(self.inbox, statement_id)))
        except FileNotFoundError:
            return None

    def file_bodies(self) -> Iterable[tuple[str, bytes | None]]:
        """Read each listed file independently; expose only an opaque filename ID."""
        for path in sorted(self.inbox.glob("*.json")):
            try:
                body = _read_inbox_file(path)
            except OSError:
                body = None
            yield digest(path.name), body

    def raw_entries(self) -> Iterable[RawInboxEntry]:
        """Read files independently; never report a filename or malformed body."""
        if not self.inbox.is_dir():
            raise FileNotFoundError("operator inbox is unavailable")
        for opaque_id, body in self.file_bodies():
            yield parse_inbox_entry(opaque_id, body)

    def pending(
        self, taken: Iterable[str] = ()
    ) -> tuple[tuple[OperatorStatement | None, str, list[str]], ...]:
        """Each file once: (statement or None, file name, parse refusals). Skips taken IDs."""
        done = set(taken)
        out: list[tuple[OperatorStatement | None, str, list[str]]] = []
        if not self.inbox.is_dir():
            return ()
        for path in sorted(self.inbox.glob("*.json")):
            try:
                stmt = OperatorStatement.model_validate_json(_read_inbox_file(path))
            except OSError:
                out.append((None, path.name, ["pinned_input_unavailable"]))
                continue
            except (ValidationError, ValueError):
                out.append((None, path.name, ["statement_invalid"]))
                continue
            if stmt.statement_id in done:
                continue
            done.add(stmt.statement_id)
            out.append((stmt, path.name, []))
        return tuple(out)


def make_statement(
    draft: Mapping,
    *,
    channel: str,
    said_at: datetime,
    signer: StatementSigner | None,
    document: str | None = None,
) -> OperatorStatement:
    """Adapter B core: build, then sign or mark. Document digest is SHA-256 of the UTF-8 bytes."""
    body = dict(draft)
    if document is not None:
        body["text"] = document
        body["document_sha256"] = sha256(document.encode("utf-8")).hexdigest()
    body.update(schema=SCHEMA, channel=channel, said_at=said_at.isoformat())
    body.pop("mark", None)
    unsigned = OperatorStatement.model_validate_json(
        json.dumps({**body, "mark": {"kind": "unsigned", "statement_digest": "0" * 64}})
    )
    real = statement_digest(unsigned)
    mark = (
        StatementMark(kind="unsigned", statement_digest=real)
        if signer is None
        else signer.sign(binding_of(unsigned), now=said_at)
    )
    return unsigned.model_copy(update={"mark": mark})


def main(
    argv: Sequence[str] | None = None, *, signer: StatementSigner | None = None, now: datetime | None = None
) -> int:
    """``python -m spe_runtime.v2.operator_intake say --inbox DIR --draft FILE [--document FILE]``."""
    parser = argparse.ArgumentParser(prog="spe_runtime.v2.operator_intake")
    sub = parser.add_subparsers(dest="cmd", required=True)
    say = sub.add_parser("say", help="sign or mark a statement and write it to the inbox")
    say.add_argument("--inbox", required=True, type=Path)
    say.add_argument(
        "--draft", required=True, type=Path, help="JSON: statement_id, operator, kind, text, claims"
    )
    say.add_argument("--document", type=Path, help="text document; replaces the draft text")
    args = parser.parse_args(argv)
    draft = json.loads(args.draft.read_text())
    document = args.document.read_bytes().decode("utf-8") if args.document else None
    try:
        stmt = make_statement(
            draft, channel="local_command", said_at=now or datetime.now(UTC), signer=signer, document=document
        )
        result = write_statement(args.inbox, stmt)
    except _CredentialLikeStatement:
        print("refused: credential_like_text", file=sys.stderr)
        return 2
    except StatementReplayed:
        print("refused: statement_replayed", file=sys.stderr)
        return 2
    except ValidationError as exc:
        print(f"refused: statement_invalid ({exc.error_count()} errors)", file=sys.stderr)
        return 2
    if result == "unchanged":
        print(f"unchanged: {stmt.statement_id}")
    else:
        print(f"written: {stmt.statement_id} mark={stmt.mark.kind}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
