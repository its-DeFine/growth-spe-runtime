"""Checked operator intake for Knowledge. Only accepted bodies leave the intake boundary."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from pydantic import ValidationError

from ..contracts import digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import Context, Pin
from .interfaces import KnowledgeEditionUpdate, KnowledgeState, StatementDisposition
from .operator_intake import (
    FIXTURE_CATALOGUE,
    Intake,
    OperatorRegistry,
    OperatorStatement,
    RawInboxEntry,
    SlotSpec,
    StatementBinding,
    StatementMark,
    check_statement,
    statement_digest,
    take_in,
)
from .receipt_verifier import (
    OPERATOR_ROLE,
    OperatorBinding,
    OperatorReceipt,
    ReceiptVerifier,
    verify_operator_receipt,
)
from .routes import OPERATOR_TARGETS, PORT_FAILURE_TARGETS, OperatorRoute, PortFailureRoute
from .skeleton import ModelPort


class IntakeUpdate(KnowledgeEditionUpdate, total=False):
    intake_target: str | None


class IntakeState(KnowledgeState, total=False):
    intake_target: str | None
    parent_statement_ids: tuple[str, ...]


class PinnedInputUnavailable(ValueError):
    """A pinned input cannot be read or does not match its digest."""


WAIT_AGAIN = PORT_FAILURE_TARGETS[PortFailureRoute.PINNED_INPUT_UNAVAILABLE]
STOP_WITH_ALARM = OPERATOR_TARGETS[OperatorRoute.CHARTER_SOURCE_NOT_OPERATOR]


def new_operator_round(state: KnowledgeState) -> bool:
    return any(row.read_back_ref is not None for row in state.get("statements", ()))


@dataclass(frozen=True)
class StatementReceiptAdapter:
    """Map the S28 mark to the signed S14 envelope using the pinned operator policy."""

    verifier: ReceiptVerifier
    policy: Pin
    submission_time: Callable[[StatementBinding, StatementMark, Pin], datetime | None] | None = None

    def verify(self, binding: StatementBinding, mark: StatementMark, *, now: datetime) -> list[str]:
        expected = OperatorBinding(**binding.model_dump(), policy_digest=self.policy.sha256)
        try:
            receipt = OperatorReceipt(
                schema="spe.operator.envelope.v1",
                binding=expected,
                receipt_id=mark.receipt_id,
                issuer=mark.issuer,
                audience=self.verifier.audience,
                role=OPERATOR_ROLE,
                issued=mark.issued,
                expires=mark.expires,
                key_id=mark.key_id,
                alg=mark.alg,
                signature=mark.signature,
            )
        except ValidationError:
            return ["signature_invalid"]
        codes = verify_operator_receipt(receipt, expected=expected, verifier=replace(self.verifier, clock=lambda: now))
        # A queued truth can outlive its signing window. Only a locally recorded,
        # successful submission establishes when this exact signed body was accepted.
        if codes == ["receipt_expired"] and self.submission_time:
            checked = self.submission_time(binding, mark, self.policy)
            if checked is not None and receipt.issued <= checked < receipt.expires and checked <= now:
                return verify_operator_receipt(receipt, expected=expected,
                                               verifier=replace(self.verifier, clock=lambda: checked))
        return codes

    def receipt_digest(self, mark: StatementMark) -> str:
        return digest(mark.model_dump(mode="json"))


def _refused(statement_id: str, body_digest: str, code: str) -> StatementDisposition:
    return StatementDisposition(
        statement_id=statement_id,
        statement_digest=body_digest,
        route=OperatorRoute.REFUSED,
        refusal_code=code,
    )


class InboxView(Protocol):
    def raw_entries(self) -> Iterable[RawInboxEntry]: ...


@dataclass(frozen=True)
class OperatorIntakeNode:
    """Single writer of the reader-side replay index.

    The resolver must return the immutable inbox view pinned when the run was admitted.
    The accepted-body writer stores by content and must return the same pin on replay.
    Neither port is given a refused statement.
    """

    inbox_for: Callable[[Pin], InboxView]
    write_accepted: Callable[[Intake], Pin]
    registry: OperatorRegistry
    verifier: StatementReceiptAdapter
    catalogue: Sequence[SlotSpec] = FIXTURE_CATALOGUE
    validate_plan_decision: Callable[[OperatorStatement], None] | None = None

    def __call__(
        self, state: KnowledgeState, *, context: Context, model_port: ModelPort, tracer=None
    ) -> IntakeUpdate:
        index = dict(state.get("statement_digests", {}))
        # Without an edition loader, preserve the standalone intake replay behavior.
        parent_ids = state.get("parent_statement_ids", tuple(index))
        dispositions: list[StatementDisposition] = []
        try:
            inbox = self.inbox_for(state["operator_inbox_ref"])
            pending = tuple(inbox.raw_entries())
        except (KeyError, OSError, ValueError):
            return {"statement_digests": index, "statements": (), "intake_target": WAIT_AGAIN}

        admitted: set[str] = set()
        for entry in pending:
            statement = entry.statement
            if statement is None:
                dispositions.append(
                    _refused(
                        entry.safe_id,
                        entry.body_digest or entry.safe_id,
                        entry.error or "statement_invalid",
                    )
                )
                continue
            if statement.said_at > context.learned_cutoff:
                continue
            body_digest = statement_digest(statement)
            statement_id = statement.statement_id
            safe_id = entry.safe_id
            codes = check_statement(
                statement,
                registry=self.registry,
                verifier=self.verifier,
                now=context.learned_cutoff,
                catalogue=self.catalogue,
            )
            if any(claim.as_of > context.cutoff for claim in statement.claims):
                codes.append("fact_after_cutoff")
            if codes:
                code = "trust_unavailable" if "trust_unavailable" in codes else codes[0]
                dispositions.append(_refused(safe_id, body_digest, code))
                continue
            if index.get(statement_id, body_digest) != body_digest:
                dispositions.append(_refused(safe_id, body_digest, "statement_replayed"))
                continue
            if statement_id in parent_ids or statement_id in admitted:
                continue

            if statement.kind == "plan_decision":
                try:
                    if self.validate_plan_decision is None:
                        raise ValueError("plan decision intake not configured")
                    self.validate_plan_decision(statement)
                except (KeyError, ValueError):
                    dispositions.append(_refused(safe_id, body_digest, "plan_decision_invalid"))
                    continue

            facts, read_back = take_in(statement, receipt_digest=self.verifier.receipt_digest(statement.mark))
            try:
                ref = self.write_accepted(Intake(statement=statement, facts=facts, read_back=read_back))
            except (KeyError, OSError, ValueError):
                # Retry the batch; content-addressed writes already made are safe to replay.
                return {
                    "statement_digests": dict(state.get("statement_digests", {})),
                    "statements": (),
                    "intake_target": WAIT_AGAIN,
                }
            admitted.add(statement_id)
            index[statement_id] = body_digest
            dispositions.append(
                StatementDisposition(
                    statement_id=statement_id,
                    statement_digest=body_digest,
                    route=OperatorRoute.RETRACT
                    if statement.kind == "correction"
                    else OperatorRoute.NEW_ROUND,
                    read_back_ref=ref,
                )
            )
        return {"statement_digests": index, "statements": tuple(dispositions), "intake_target": None}


def operator_prompt_data(intake: Intake) -> dict[str, str | bool]:
    """A prompt field, not an instruction. Only use with records from checked intake."""
    statement: OperatorStatement = intake.statement
    return {
        "statement_id": statement.statement_id,
        "quoted_operator_text": statement.text,
        "command_like": intake.read_back.command_like,
    }


def build_intake_subgraph(node: OperatorIntakeNode, model_port: ModelPort) -> Workload:
    def ingest(state: IntakeState, runtime: Runtime) -> IntakeUpdate:
        return node(state, context=runtime.context, model_port=model_port)

    return Workload("intake", IntakeState, {"operator_intake": ingest})
