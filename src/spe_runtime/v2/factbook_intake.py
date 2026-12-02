"""Translate the local form into an ordinary, checked operator inbox record."""

from __future__ import annotations

import base64
import re
import subprocess
import sys
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

from pydantic import ValidationError

from .knowledge_edition import CATALOGUE, TRUTH_CATALOGUE, EditionDraft
from .knowledge_intake import StatementReceiptAdapter
from .native_worker import ActivityJournal
from .operator_intake import (
    CHARTER_SLOTS,
    Charter,
    Fact,
    OperatorRegistry,
    OperatorStatement,
    StatementBinding,
    StatementMark,
    binding_of,
    check_statement,
    is_truth,
    make_statement,
    truth_slot,
    write_statement,
)
from .qualified_worker import KnowledgeAdmission, edition_content, load_admission, private_dir
from .receipt_verifier import (
    OPERATOR_ROLE,
    ConsumptionLedger,
    OperatorBinding,
    OperatorReceipt,
    operator_signed_message,
)
from .runtime_config import ED25519, RuntimeConfig, Trust
from .truth_loop import TruthLoop

FACT_SLOTS = {
    spec.slot: spec for spec in CATALOGUE.slots
    if spec.operator_allowed and spec.value_type in {"text", "date", "address", "decimal"}
}
PRIORITY = next(spec for spec in CATALOGUE.slots if spec.value_type == "charter_priority")


class FormError(ValueError):
    """A message safe to display without quoting submitted data or signer output."""


@dataclass(frozen=True)
class LocalSigner:
    command: tuple[str, ...]
    key_id: str
    adapter: StatementReceiptAdapter

    def sign(self, binding: StatementBinding, *, now: datetime) -> StatementMark:
        verifier = self.adapter.verifier
        issuer = next((i for i in verifier.registry.issuers if i.issuer == binding.operator), None)
        if issuer is None or OPERATOR_ROLE not in issuer.roles or verifier.audience not in issuer.audiences:
            raise FormError("The public registry does not authorize this operator.")
        key = next((k for k in issuer.keys if k.key_id == self.key_id), None)
        if key is None or not key.not_before <= now < key.not_after:
            raise FormError("This operator signing key is missing or expired.")
        if issuer.issuer in verifier.revocations.issuers or f"{issuer.issuer}/{key.key_id}" in verifier.revocations.keys:
            raise FormError("This operator or signing key was revoked.")
        receipt = OperatorReceipt(
            schema="spe.operator.envelope.v1",
            binding=OperatorBinding(**binding.model_dump(), policy_digest=self.adapter.policy.sha256),
            receipt_id=str(uuid4()), issuer=binding.operator, audience=verifier.audience, role=OPERATOR_ROLE,
            issued=now, expires=min(now + timedelta(seconds=issuer.max_ttl_seconds), key.not_after),
            key_id=key.key_id, alg=ED25519, signature="unsigned",
        )
        try:
            # OpenSSL also accepts standard input here when it can determine its size.
            with TemporaryFile() as message:
                message.write(operator_signed_message(receipt))
                message.seek(0)
                result = subprocess.run(
                    self.command, stdin=message, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    check=True, timeout=60,
                )
        except (OSError, subprocess.SubprocessError):
            raise FormError("The local signer failed. Check the configured signing command.") from None
        if len(result.stdout) != 64:
            raise FormError("The local signer must return one raw Ed25519 signature.")
        fields = receipt.model_dump(exclude={"binding", "schema_", "audience", "role", "signature"})
        return StatementMark(
            kind="signed", statement_digest=binding.statement_digest,
            signature=base64.urlsafe_b64encode(result.stdout).rstrip(b"=").decode("ascii"), **fields,
        )


@dataclass(frozen=True)
class FactBookForm:
    inbox: Path
    operator: str
    admission: KnowledgeAdmission
    facts: dict[str, Fact]
    charter: Charter
    trust: Trust
    config_root: Path
    journal_path: Path
    key_id: str
    command: tuple[str, ...]

    @classmethod
    def open(cls, config_path: Path, admission_id: str, inbox: Path, operator: str,
             key_id: str, command: tuple[str, ...]) -> FactBookForm:
        root = config_path.resolve().parent
        config = RuntimeConfig.model_validate_json(config_path.read_bytes())
        if admission_id not in config.admissions:
            raise FormError("Choose a Knowledge admission listed in the runtime configuration.")
        state = root / config.state_dir
        admission = load_admission(state, admission_id)
        return cls.from_admission(root, config, admission, inbox, operator, key_id, command)

    @classmethod
    def from_admission(cls, root, config, admission, inbox, operator, key_id, command):
        state = root / config.state_dir
        if not isinstance(admission, KnowledgeAdmission) or operator not in admission.operators:
            raise FormError("This Knowledge admission must name the operator.")
        content = edition_content(state)
        edition = content.get(admission.prior_edition, EditionDraft)
        facts = (content.get(pin, Fact) for pin in edition.facts)
        return cls(
            private_dir(inbox), operator, admission,
            {f.fact_id: f for f in facts if f.status != "retracted" and f.slot in FACT_SLOTS},
            edition.charter, config.trust, root, state / "activity-journal.db", key_id, command,
        )

    def verifier(self) -> StatementReceiptAdapter:
        # The form only verifies. The daily reader keeps its own replay history.
        try:
            verifier = self.trust.verifier(self.config_root, ConsumptionLedger(), role=OPERATOR_ROLE)
        except (OSError, ValueError):
            raise FormError("The operator public registry or revocation list is unavailable or out of date.") from None
        return StatementReceiptAdapter(verifier, self.admission.policy)

    def draft(self, fields: Mapping[str, str], now: datetime) -> dict:
        view, kind = fields.get("view"), fields.get("kind")
        words, source = (fields.get(name, "").strip() for name in ("statement", "source"))
        if kind in {"truth", "retract"}:
            if view not in {"world", "livepeer", "spe"} or not words:
                raise FormError("Choose a view and enter a statement.")
            target = fields.get("target") if kind == "retract" else None
            value = {"retract": target} if target else {"statement": words}
            if not target:
                if fields.get("available_owner") is not None or fields.get("total_usd") is not None:
                    if not fields.get("available_owner") or not fields.get("total_usd") or not fields.get("expires"):
                        raise FormError("An offer needs its available owner, quoted total USD and expiry.")
                    value.update(available_owner=fields["available_owner"].strip(), total_usd=fields["total_usd"].strip())
                if source:
                    value["source"] = source
                if proposal := fields.get("proposal"):
                    value["proposal"] = proposal
                if expires := fields.get("expires", "").strip():
                    match = re.fullmatch(r"([1-9][0-9]{0,5})d", expires)
                    if not match:
                        raise FormError("Enter expiry in days, for example 7d.")
                    value["expires_at"] = (now + timedelta(days=int(match[1]))).isoformat()
            return {
                "statement_id": str(uuid4()), "operator": self.operator,
                "kind": "correction" if target else "fact", "text": words,
                "claims": [{"model": view, "slot": truth_slot(view), "value": value,
                            "as_of": now.isoformat(), "supersedes": target}],
            }
        if not words or not source:
            raise FormError("Enter the statement and its source URL or note.")
        target = None
        if kind == "priority":
            spec = PRIORITY
            ranked = []
            for goal in self.charter.goals:
                rank = fields.get(f"rank:{goal.id}", "").strip()
                if rank:
                    if len(rank) > 9 or not rank.isascii() or not rank.isdecimal() or int(rank) < 1:
                        raise FormError("Use a positive whole number for each ranked goal.")
                    ranked.append((int(rank), goal.id))
            if not ranked or len({rank for rank, _ in ranked}) != len(ranked):
                raise FormError("Rank at least one goal. Give each ranked goal a different number.")
            value = [goal_id for _, goal_id in sorted(ranked)]
        elif kind in {"fact", "correction"}:
            if kind == "correction":
                target = self.facts.get(fields.get("target", ""))
                if target is None or target.as_of > now:
                    raise FormError("Choose a current fact from the selected view to correct.")
            spec = FACT_SLOTS.get(target.slot if target else fields.get("slot"))
            if spec is None:
                raise FormError("Select a fact-book field.")
            value = fields.get("value", "").strip() or (words if spec.value_type == "text" else "")
        else:
            raise FormError("Select a fact, correction or priority.")
        if spec.model != view:
            raise FormError("Choose a field or goal in the selected view.")
        if fields.get("freshness") != str(spec.freshness_days):
            raise FormError("Use the freshness class shown for this field.")
        return {
            "statement_id": str(uuid4()), "operator": self.operator,
            "kind": "goal_or_limit" if kind == "priority" else kind,
            "text": f"{words}\n\nSource: {source}\nFreshness: {spec.freshness_days} days",
            "claims": [{"model": view, "slot": spec.slot, "value": value, "as_of": now.isoformat(),
                        "supersedes": target.fact_id if target else None}],
        }

    def check(self, record: OperatorStatement, verifier: StatementReceiptAdapter, now: datetime, *, draft=False):
        codes = check_statement(
            record, registry=OperatorRegistry(operators=self.admission.operators),
            verifier=verifier, now=now, catalogue=TRUTH_CATALOGUE.slots,
        )
        if draft:
            codes = [code for code in codes if code != "receipt_missing"]
        if codes:
            if "credential_like_text" in codes:
                raise FormError("Remove the credential-like text before previewing.")
            if "value_type_invalid" in codes:
                raise FormError("Enter a value that matches the selected field's type.")
            raise FormError("Operator intake refused this record (" + ", ".join(codes) + ").")

    def preview(self, fields: Mapping[str, str], now: datetime, *, channel="local_endpoint") -> OperatorStatement:
        return self.sign_draft(self.draft(fields, now), now, channel=channel)

    def sign_draft(self, draft: dict, now: datetime, *, channel: str) -> OperatorStatement:
        verifier = self.verifier()
        try:
            unsigned = make_statement(draft, channel=channel, said_at=now, signer=None)
            self.check(unsigned, verifier, now, draft=True)
            print(f"Operator input\n{unsigned.model_dump_json(indent=2, exclude={'mark'})}\n"
                  f"Statement digest {binding_of(unsigned).statement_digest}", file=sys.stderr, flush=True)
            signed = make_statement(
                draft, channel=channel, said_at=now,
                signer=LocalSigner(self.command, self.key_id, verifier),
            )
        except ValidationError:
            raise FormError("The statement exceeds an intake field limit or contains an invalid value.") from None
        self.check(signed, verifier, now)
        return signed

    def submit(self, record: OperatorStatement, now: datetime) -> str:
        self.check(record, self.verifier(), now)
        if any(is_truth(claim) or claim.treasury or claim.slot in CHARTER_SLOTS for claim in record.claims):
            loop = TruthLoop(ActivityJournal(self.journal_path))
            with closing(loop.journal.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                result = write_statement(self.inbox, record)
                loop.remember_submission(db, record, self.admission.policy, now)
                return result
        return write_statement(self.inbox, record)
