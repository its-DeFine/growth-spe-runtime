"""S14 local receipt verifier, human final review at interrupt, operator receipts.

Design: engineering note S14 (on the S5 review-authority design).

- ``ReceiptVerifier`` wraps the pure S5 ``verify_envelope`` with the trust inputs of one
  runtime (audience, issuer registry, revocation snapshot, consumption ledger, the
  ``{alg: SignatureVerifier}`` port table, mode, injected clock). ``deny_all()`` is the
  unconfigured host: every receipt refuses (``trust_unavailable``).
- ``check_human_decision`` binds the human answer (approve / reject / change) to the
  signed receipt. A change needs a changed-artifact digest.
- ``OperatorReceipt`` (S23/S28 statements) uses the same rules against an operator registry.
- ``build_final_review_graph`` is a tiny fixture graph: prepare -> final_review
  (``interrupt()``) -> apply_decision. ``answer_final_review`` is the standalone interface.

Signature algorithm and library are decision D1 (OPEN). No signer and no key ship here;
tests bring a test-only signer. Test algorithms refuse in operate mode. This module needs
no host agent, Phoenix or chat service: standard library, pydantic and LangGraph only.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, TypedDict

from pydantic import Field, model_validator

from ..contracts import canonical, digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import ID, Closed, Hash, ReviewDecision, Time
from .review_authority import (
    ISSUE_SKEW,
    MAX_TTL,
    TEST_ALG_PREFIX,
    ConsumptionRecord,
    InterruptBinding,
    IssuerKey,
    IssuerRegistry,
    RevocationSnapshot,
    SignatureVerifier,
    SignedReviewReceipt,
    _b64url,
    binding_digest,
    verify_envelope,
)

FINAL_REVIEWER_ROLE = "final-reviewer"  # renamed from the as-built "chief-editor" (S5 §1b)
OPERATOR_ROLE = "operator"
OPERATOR_DOMAIN = b"spe.operator.envelope.v1\x00"

HumanDecision = Literal["approve", "reject", "change"]
HUMAN_TO_RECEIPT: dict[str, ReviewDecision] = {
    "approve": "accept",
    "reject": "reject",
    "change": "supersede",
}

# New S14 codes. PROPOSED for S9 routes; not in contracts.REJECTIONS or routes.py.
S14_PROPOSED_CODES: tuple[str, ...] = (
    "change_digest_missing",
    "decision_mismatch",
)


def envelope_digest(envelope: SignedReviewReceipt) -> str:
    return digest(envelope.model_dump(mode="json", by_alias=True))


# ---------------------------------------------------------------- consumption ledger
class ConsumptionLedger:
    """One receipt once; one binding one receipt (S5 §7, D7).

    In memory, thread-safe. ``consume`` checks and records in one step, so two resumes
    racing on one receipt cannot both pass. The durable store is S9/S10 (open limit).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[ConsumptionRecord] = []

    def snapshot(self) -> frozenset[str]:
        with self._lock:
            return frozenset(v for r in self._records for v in (r.binding_digest, r.receipt_id))

    def records(self) -> tuple[ConsumptionRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def consume(self, record: ConsumptionRecord) -> bool:
        with self._lock:
            used = {v for r in self._records for v in (r.binding_digest, r.receipt_id)}
            if record.binding_digest in used or record.receipt_id in used:
                return False
            self._records.append(record)
            return True


# ---------------------------------------------------------------- human decision binding
def check_human_decision(
    decision: str, envelope: SignedReviewReceipt, expected: InterruptBinding
) -> list[str]:
    """The answer the human gave must be the decision the receipt signs."""
    want = HUMAN_TO_RECEIPT.get(decision)
    rec = envelope.receipt
    if rec.subject.sha256 != expected.artifact_digest:
        return ["subject_mismatch"]
    if want is None or rec.decision != want:
        return ["decision_mismatch"]
    out = rec.approved_output
    if decision == "approve" and (out is None or out.sha256 != expected.artifact_digest):
        return ["decision_mismatch"]
    if decision == "change" and (out is None or out.sha256 == expected.artifact_digest):
        return ["change_digest_missing"]
    if decision == "reject" and out is not None:
        return ["decision_mismatch"]
    return []


# ---------------------------------------------------------------- verifier service
@dataclass(frozen=True)
class Acceptance:
    codes: tuple[str, ...]
    record: ConsumptionRecord | None = None

    @property
    def accepted(self) -> bool:
        return not self.codes and self.record is not None


@dataclass
class ReceiptVerifier:
    audience: str
    registry: IssuerRegistry | None
    revocations: RevocationSnapshot | None
    ledger: ConsumptionLedger | None
    verifiers: Mapping[str, SignatureVerifier] = field(default_factory=dict)
    clock: Callable[[], datetime] | None = None
    mode: Literal["offline", "operate"] = "operate"
    expected_role: str = FINAL_REVIEWER_ROLE

    def __post_init__(self) -> None:
        if self.mode not in ("offline", "operate"):
            raise ValueError(f"invalid receipt verifier mode: {self.mode!r}")

    @classmethod
    def deny_all(cls, audience: str = "unconfigured") -> ReceiptVerifier:
        """The public host default: nothing configured, so every receipt refuses."""
        return cls(audience=audience, registry=None, revocations=None, ledger=None)

    def _now(self) -> datetime | None:
        if self.clock is None:
            return None
        try:
            return self.clock()
        except Exception:  # noqa: BLE001 - a failing clock refuses
            return None

    def verify(self, envelope: SignedReviewReceipt | None, expected: InterruptBinding) -> list[str]:
        """Check only; consumes nothing. Used before resume and again at commit."""
        now = self._now()
        if now is None:
            return ["trust_unavailable"]
        codes = set(
            verify_envelope(
                envelope,
                expected=expected,
                audience=self.audience,
                now=now,
                registry=self.registry,
                revocations=self.revocations,
                consumed=None if self.ledger is None else self.ledger.snapshot(),
                verifiers=self.verifiers,
                mode=self.mode,
            )
        )
        if envelope is not None and envelope.receipt.actor.role != self.expected_role:
            codes.add("role_mismatch")
        return sorted(codes)

    def accept(
        self,
        envelope: SignedReviewReceipt | None,
        expected: InterruptBinding,
        *,
        decision: str,
        run_id: str,
    ) -> Acceptance:
        """Verify, check the human decision, then consume once. Fail closed."""
        codes = set(self.verify(envelope, expected))
        if envelope is not None:
            codes.update(check_human_decision(decision, envelope, expected))
        if codes or envelope is None or self.ledger is None:
            return Acceptance(codes=tuple(sorted(codes or {"trust_unavailable"})))
        now = self._now()
        if now is None:
            return Acceptance(codes=("trust_unavailable",))
        record = ConsumptionRecord(
            binding_digest=binding_digest(envelope.binding),
            receipt_id=envelope.receipt_id,
            envelope_digest=envelope_digest(envelope),
            operation_id=envelope.binding.operation_id,
            run_id=run_id,
            consumed_at=now,
        )
        if not self.ledger.consume(record):
            return Acceptance(codes=("receipt_replayed",))
        return Acceptance(codes=(), record=record)


# ---------------------------------------------------------------- operator receipts (S23/S28)
class OperatorBinding(Closed):
    statement_id: ID
    operator: ID
    statement_digest: Hash
    channel: ID
    policy_digest: Hash


class OperatorReceipt(Closed):
    schema_: Literal["spe.operator.envelope.v1"] = Field(alias="schema")
    binding: OperatorBinding
    receipt_id: ID
    issuer: ID
    audience: ID
    role: ID
    issued: Time
    expires: Time
    key_id: ID
    alg: ID
    signature: ID

    @model_validator(mode="after")
    def _window(self) -> OperatorReceipt:
        if self.expires <= self.issued:
            raise ValueError("operator receipt expires before it is issued")
        return self


def operator_signed_message(receipt: OperatorReceipt) -> bytes:
    body = receipt.model_dump(mode="json", by_alias=True, exclude={"signature"})
    return OPERATOR_DOMAIN + canonical(body).encode()


def _operator_key(receipt: OperatorReceipt, registry: IssuerRegistry) -> IssuerKey | None:
    entry = next((e for e in registry.issuers if e.issuer == receipt.issuer), None)
    if entry is None:
        return None
    key = next((k for k in entry.keys if k.key_id == receipt.key_id), None)
    if key is None or key.alg != receipt.alg or not key.not_before <= receipt.issued < key.not_after:
        return None
    return key


def verify_operator_receipt(
    receipt: OperatorReceipt | None,
    *,
    expected: OperatorBinding,
    verifier: ReceiptVerifier,
) -> list[str]:
    """Same rules as the review envelope, against the operator registry. Pure check."""
    if receipt is None:
        return ["signature_invalid"]
    now = verifier._now()
    reg, rev, ledger = verifier.registry, verifier.revocations, verifier.ledger
    codes: set[str] = set()
    if now is None or reg is None or rev is None or ledger is None or not verifier.verifiers:
        codes.add("trust_unavailable")
    if now is not None and rev is not None and now >= rev.next_update:
        codes.add("trust_unavailable")
    if digest(receipt.binding.model_dump(mode="json")) != digest(expected.model_dump(mode="json")):
        codes.add("subject_mismatch")
    if receipt.issuer != receipt.binding.operator:
        codes.add("subject_mismatch")
    window = receipt.expires - receipt.issued
    if now is not None:
        if window > MAX_TTL or receipt.issued > now + ISSUE_SKEW:
            codes.add("receipt_window_invalid")
        if now >= receipt.expires:
            codes.add("receipt_expired")
    if verifier.mode == "operate" and receipt.alg.startswith(TEST_ALG_PREFIX):
        codes.add("synthetic_identity")
    if receipt.audience != verifier.audience:
        codes.add("audience_mismatch")
    if receipt.role != OPERATOR_ROLE:
        codes.add("role_mismatch")
    key = None
    if reg is not None:
        entry = next((e for e in reg.issuers if e.issuer == receipt.issuer), None)
        if entry is not None:
            if OPERATOR_ROLE not in entry.roles:
                codes.add("role_mismatch")
            if verifier.audience not in entry.audiences:
                codes.add("audience_mismatch")
            if window > timedelta(seconds=entry.max_ttl_seconds):
                codes.add("receipt_window_invalid")
        key = _operator_key(receipt, reg)
        if key is None:
            codes.add("issuer_unknown")
    port = verifier.verifiers.get(receipt.alg)
    if port is None or port.alg != receipt.alg:
        codes.add("signature_invalid")
    elif key is not None:
        try:
            ok = port.verify(
                _b64url(key.public_key), operator_signed_message(receipt), _b64url(receipt.signature)
            )
        except Exception:  # noqa: BLE001 - any port failure refuses
            ok = False
        if ok is not True:
            codes.add("signature_invalid")
    if rev is not None and (
        receipt.issuer in rev.issuers
        or f"{receipt.issuer}/{receipt.key_id}" in rev.keys
        or receipt.receipt_id in rev.receipts
    ):
        codes.add("actor_revoked")
    if ledger is not None:
        used = ledger.snapshot()
        if receipt.receipt_id in used or _operator_binding_digest(receipt.binding) in used:
            codes.add("receipt_replayed")
    return sorted(codes)


def _operator_binding_digest(binding: OperatorBinding) -> str:
    return digest({"operator_binding": binding.model_dump(mode="json")})


def accept_operator_receipt(
    receipt: OperatorReceipt | None, *, expected: OperatorBinding, verifier: ReceiptVerifier, run_id: str
) -> Acceptance:
    codes = verify_operator_receipt(receipt, expected=expected, verifier=verifier)
    now = verifier._now()
    if codes or receipt is None or verifier.ledger is None or now is None:
        return Acceptance(codes=tuple(codes or ["trust_unavailable"]))
    record = ConsumptionRecord(
        binding_digest=_operator_binding_digest(receipt.binding),
        receipt_id=receipt.receipt_id,
        envelope_digest=digest(receipt.model_dump(mode="json", by_alias=True)),
        operation_id=receipt.binding.statement_id,
        run_id=run_id,
        consumed_at=now,
    )
    if not verifier.ledger.consume(record):
        return Acceptance(codes=("receipt_replayed",))
    return Acceptance(codes=(), record=record)


# ---------------------------------------------------------------- fixture graph + interface
class FinalReviewState(TypedDict, total=False):
    binding: dict[str, Any]
    refusals: list[list[str]]
    decision: str | None
    approved_digest: str | None
    receipt_id: str | None
    applied: int


def build_final_review_graph(verifier: ReceiptVerifier, binding: InterruptBinding):
    """prepare -> final_review (interrupt) -> apply_decision. A refusal waits again."""

    def prepare(_: FinalReviewState) -> dict[str, Any]:
        return {
            "binding": binding.model_dump(mode="json"),
            "refusals": [],
            "decision": None,
            "approved_digest": None,
            "receipt_id": None,
            "applied": 0,
        }

    def final_review(state: FinalReviewState, runtime: Runtime) -> dict[str, Any]:
        expected = InterruptBinding.model_validate(state["binding"])
        answer = runtime.response
        envelope = _parse(answer.get("envelope") if isinstance(answer, dict) else None)
        decision = answer.get("decision") if isinstance(answer, dict) else None
        result = verifier.accept(
            envelope,
            expected,
            decision=str(decision),
            run_id=runtime.workflow_id,
        )
        if not result.accepted:
            return {"decision": None, "refusals": [*state.get("refusals", []), list(result.codes)]}
        out = envelope.receipt.approved_output
        return {
            "decision": decision,
            "approved_digest": None if out is None else out.sha256,
            "receipt_id": envelope.receipt_id,
        }

    def apply_decision(state: FinalReviewState) -> dict[str, Any]:
        return {"applied": state.get("applied", 0) + 1}

    return Workload("final_review", FinalReviewState, {
        "prepare": prepare, "final_review": final_review, "apply_decision": apply_decision,
    }, verifiers=(verifier,))


def _parse(raw: Any) -> SignedReviewReceipt | None:
    try:
        if isinstance(raw, SignedReviewReceipt):
            return raw
        if isinstance(raw, str | bytes):
            return SignedReviewReceipt.model_validate_json(raw)
    except ValueError:
        return None
    return None
