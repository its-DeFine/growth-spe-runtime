"""S5 review authority: signed envelope around the C4 ReviewReceipt (S5-review-authority.md).

Design and typed check only. Nothing here is wired into a graph, host or route; S14
does that at resume. ``verify_envelope`` is pure: no I/O, no clock read, no defaults that
accept. It returns sorted, unique refusal codes; an empty list means every check passed.

The signature check sits behind ``SignatureVerifier``. This module ships no signer and
no key. Tests supply a test-only standard-library signer; algorithm and library for live
use are decision point D1 (chief reviewer).
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ..contracts import canonical, digest
from .contracts import ID, Closed, Hash, ReviewReceipt, Time

MAX_TTL = timedelta(hours=24)
MAX_TTL_SECONDS = 86_400
ISSUE_SKEW = timedelta(seconds=300)  # D6: skew on the issue time only, none on expiry
DOMAIN = b"spe.review.envelope.v1\x00"
TEST_ALG_PREFIX = "test-"

# New codes for S9/S14. Not in contracts.REJECTIONS or routes.FailureRoute on purpose.
PROPOSED_CODES: tuple[str, ...] = (
    "audience_mismatch",
    "issuer_unknown",
    "receipt_replayed",
    "receipt_window_invalid",
    "signature_invalid",
    "trust_unavailable",
)
EXISTING_CODES: tuple[str, ...] = (
    "actor_revoked",
    "receipt_expired",
    "role_mismatch",
    "subject_mismatch",
    "synthetic_identity",
)


class SignatureVerifier(Protocol):
    """Port. ``verify`` must not raise for a bad signature; raising also refuses."""

    alg: str

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool: ...


class InterruptBinding(Closed):
    """The seven as-built interrupt binding fields (graphs.py, combined.py). D5 keeps kind."""

    workflow_version: ID
    task_id: ID
    revision_id: ID
    operation_id: ID
    artifact_digest: Hash
    kind: ID
    policy_digest: Hash


class SignedReviewReceipt(Closed):
    schema_: Literal["spe.review.envelope.v1"] = Field(alias="schema")
    receipt: ReviewReceipt
    binding: InterruptBinding
    receipt_id: ID
    key_id: ID
    alg: ID
    signature: ID


class IssuerKey(Closed):
    key_id: ID
    alg: ID
    public_key: ID  # base64url; public material only (test HMAC key is test-time only)
    not_before: Time
    not_after: Time

    @model_validator(mode="after")
    def _window(self) -> IssuerKey:
        if self.not_after <= self.not_before:
            raise ValueError("key validity ends before it starts")
        return self


class IssuerEntry(Closed):
    issuer: ID
    roles: tuple[ID, ...] = Field(min_length=1)
    audiences: tuple[ID, ...] = Field(min_length=1)
    keys: tuple[IssuerKey, ...] = Field(min_length=1)
    max_ttl_seconds: int = Field(gt=0, le=MAX_TTL_SECONDS)


class IssuerRegistry(Closed):
    schema_: Literal["spe.review.issuers.v1"] = Field(alias="schema")
    version: ID
    issued: Time
    issuers: tuple[IssuerEntry, ...]

    @model_validator(mode="after")
    def _unique(self) -> IssuerRegistry:
        names = [e.issuer for e in self.issuers]
        if len(names) != len(set(names)):
            raise ValueError("duplicate issuer")
        return self


class RevocationSnapshot(Closed):
    schema_: Literal["spe.review.revocations.v1"] = Field(alias="schema")
    version: ID
    issued: Time
    next_update: Time
    issuers: frozenset[ID] = frozenset()
    keys: frozenset[ID] = frozenset()  # "issuer/key_id"
    receipts: frozenset[ID] = frozenset()

    @model_validator(mode="after")
    def _window(self) -> RevocationSnapshot:
        if self.next_update <= self.issued:
            raise ValueError("snapshot next_update before issued")
        return self


class ConsumptionRecord(Closed):
    """Proof that a receipt was used once. S14 writes it in the commit transaction."""

    binding_digest: Hash
    receipt_id: ID
    envelope_digest: Hash
    operation_id: ID
    run_id: ID
    consumed_at: Time


def binding_digest(binding: InterruptBinding) -> str:
    """Same value native_review puts after 'spe-review-binding-sha256:'."""
    return digest(binding.model_dump(mode="json"))


def signed_message(envelope: SignedReviewReceipt) -> bytes:
    """Exact bytes the issuer signs: every envelope field except ``signature``."""
    body = envelope.model_dump(mode="json", by_alias=True, exclude={"signature"})
    return DOMAIN + canonical(body).encode()


_B64URL = re.compile(r"[A-Za-z0-9_-]*")


def _b64url(text: str) -> bytes:
    """Strict base64url: url-safe alphabet only, no padding, canonical form (one text per value)."""
    if not _B64URL.fullmatch(text):
        raise ValueError("not base64url")
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != text:
        raise ValueError("not canonical base64url")
    return raw


def _signature_ok(
    envelope: SignedReviewReceipt, key: IssuerKey, port: Mapping[str, SignatureVerifier]
) -> bool:
    verifier = port.get(envelope.alg)
    if verifier is None or verifier.alg != envelope.alg:
        return False
    try:
        result = verifier.verify(
            _b64url(key.public_key), signed_message(envelope), _b64url(envelope.signature)
        )
    except (ValueError, TypeError, binascii.Error):
        return False
    except Exception:  # noqa: BLE001 - any port failure refuses (fail closed)
        return False
    return result is True


def verify_envelope(
    envelope: SignedReviewReceipt | None,
    *,
    expected: InterruptBinding,
    audience: str,
    now: datetime,
    registry: IssuerRegistry | None,
    revocations: RevocationSnapshot | None,
    consumed: frozenset[str] | None,
    verifiers: Mapping[str, SignatureVerifier] | None,
    mode: Literal["offline", "operate"] = "operate",
) -> list[str]:
    """Return sorted refusal codes; [] only after every check ran and passed.

    ``consumed`` holds binding digests and receipt ids already used. ``verifiers`` maps
    algorithm name to port; an algorithm it does not name refuses (signature_invalid).
    """
    if envelope is None:
        return ["signature_invalid"]
    codes: set[str] = set()
    receipt = envelope.receipt

    if registry is None or revocations is None or consumed is None or not verifiers:
        codes.add("trust_unavailable")
    if revocations is not None and now >= revocations.next_update:
        codes.add("trust_unavailable")

    # Compare by digest: the same value native_review binds (D5: all seven fields).
    if binding_digest(envelope.binding) != binding_digest(expected):
        codes.add("subject_mismatch")

    window = receipt.expires - receipt.issued
    if window > MAX_TTL or receipt.issued > now + ISSUE_SKEW:
        codes.add("receipt_window_invalid")
    if now >= receipt.expires:
        codes.add("receipt_expired")

    if mode == "operate" and envelope.alg.startswith(TEST_ALG_PREFIX):
        codes.add("synthetic_identity")

    if receipt.actor.audience != audience:
        codes.add("audience_mismatch")

    entry = None
    if registry is not None:
        entry = next((e for e in registry.issuers if e.issuer == receipt.actor.issuer), None)
    key = None
    if entry is not None:
        key = next((k for k in entry.keys if k.key_id == envelope.key_id), None)
        if key is not None and (
            key.alg != envelope.alg or not key.not_before <= receipt.issued < key.not_after
        ):
            key = None
        if receipt.actor.role not in entry.roles:
            codes.add("role_mismatch")
        if audience not in entry.audiences:
            codes.add("audience_mismatch")
        if window > timedelta(seconds=entry.max_ttl_seconds):
            codes.add("receipt_window_invalid")
    if registry is not None and key is None:
        codes.add("issuer_unknown")

    if key is not None and not _signature_ok(envelope, key, verifiers or {}):
        codes.add("signature_invalid")
    if key is None and verifiers is not None and envelope.alg not in verifiers:
        codes.add("signature_invalid")

    if revocations is not None:
        issuer = receipt.actor.issuer
        if (
            issuer in revocations.issuers
            or f"{issuer}/{envelope.key_id}" in revocations.keys
            or envelope.receipt_id in revocations.receipts
        ):
            codes.add("actor_revoked")

    if consumed is not None and (
        binding_digest(envelope.binding) in consumed or envelope.receipt_id in consumed
    ):
        codes.add("receipt_replayed")

    return sorted(codes)


def parse_and_verify(raw: str | bytes, **kwargs) -> list[str]:
    """Strict parse of an external envelope; a malformed envelope refuses."""
    try:
        envelope = SignedReviewReceipt.model_validate_json(raw)
    except ValueError:
        return ["signature_invalid"]
    return verify_envelope(envelope, **kwargs)
