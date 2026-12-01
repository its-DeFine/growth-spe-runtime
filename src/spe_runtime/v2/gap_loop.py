"""Durable offline Knowledge return and Opportunities continuation."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict


from ..contracts import canonical, digest, instant
from ..workload_contract import REVIEWER, OfflineContract
from .execution import ActivityContext as Runtime, Workload
from .built import MAX_INPUT_BYTES, admit
from .receipt_verifier import ReceiptVerifier, check_human_decision, envelope_digest
from .review_authority import ConsumptionRecord, InterruptBinding, SignedReviewReceipt, binding_digest


class GapLoopInput(TypedDict):
    candidate: str
    binding_input: NotRequired[dict]
    question: dict
    operation_id: str
    policy_digest: str
    now: str


class GapLoopState(GapLoopInput, total=False):
    gap: str
    answer: str
    edition: dict
    binding: dict
    decision: str | None
    approved_digest: str | None
    receipt_id: str | None
    receipt: dict
    status: str
    route: str
    refusals: list[str]
    result: dict | None


class VerifyReceipt(Protocol):
    """Read current trust without reserving or consuming the receipt.

    Return an explicit empty list on success, or a list of non-empty refusal
    codes. Called once at review and again immediately before the ledger write.
    """

    def __call__(self, envelope: SignedReviewReceipt, expected: InterruptBinding, /) -> list[str]: ...


def trust_refusals(verify: VerifyReceipt, envelope: SignedReviewReceipt, expected: InterruptBinding):
    try:
        codes = verify(envelope, expected)
        if not isinstance(codes, list) or any(
            type(code) is not str or not code.strip() or code != code.strip() for code in codes
        ):
            return ["trust_unavailable"]
        return sorted(set(codes))
    except Exception:  # noqa: BLE001 - a failing trust adapter must always refuse
        return ["trust_unavailable"]


CLEARED = {"decision": None, "approved_digest": None, "receipt_id": None, "receipt": {}}
INPUT_ERRORS = (ValueError, TypeError, KeyError, AttributeError, PermissionError, sqlite3.Error)


def build_gap_loop(
    ledger_path: Path,
    *,
    verify: ReceiptVerifier | VerifyReceipt,
    max_input_bytes: int = MAX_INPUT_BYTES,
):
    """Human final review on the S14 receipt verifier; the ledger write is the commit.

    Pass a ``ReceiptVerifier``. Its read-only ``verify`` runs at review and again
    immediately before the ledger write; the S14 decision rule binds the answer
    to the signed receipt. Consumption is recorded only after the SQLite commit.
    A bare read-only port is still accepted for the synthetic fixture oracle.
    """
    verifier = verify if isinstance(verify, ReceiptVerifier) else None
    check: VerifyReceipt = verifier.verify if verifier is not None else verify

    def record_consumed(envelope: SignedReviewReceipt, run_id: str, now: str) -> None:
        if verifier is None or verifier.ledger is None:
            return
        try:
            verifier.ledger.consume(
                ConsumptionRecord(
                    binding_digest=binding_digest(envelope.binding),
                    receipt_id=envelope.receipt_id,
                    envelope_digest=envelope_digest(envelope),
                    operation_id=envelope.binding.operation_id,
                    run_id=run_id,
                    consumed_at=instant(now),
                )
            )
        except Exception:  # noqa: BLE001, S110 - SQLite already holds the durable record
            pass

    def admit_run(state: GapLoopState) -> dict:
        try:
            admit(state, max_input_bytes=max_input_bytes)
        except INPUT_ERRORS as error:
            return {"route": "budget", "refusals": [str(error)], "result": None, **CLEARED}
        return {"route": "admitted", "refusals": [], "result": None, **CLEARED}

    def refuse_admission(_: GapLoopState) -> dict:
        return {"status": "refused_admission"}

    def pause(state: GapLoopState) -> dict:
        try:
            with (
                closing(OfflineContract(ledger_path, fixture_mode=True)) as ledger,
                ledger._transaction(),
            ):
                if (binding := state.get("binding_input")) is not None:
                    candidate = binding["candidate"]
                    if candidate["id"] != state["candidate"]:
                        raise ValueError("candidate identity mismatch")
                    ledger.open_candidate(candidate, binding["bundle"], state["now"])
                gap = ledger.gap(state["candidate"], now=state["now"], **state["question"])
        except INPUT_ERRORS as error:
            return {"route": "refused", "status": "refused", "refusals": [str(error)]}
        return {"route": "waiting", "status": "awaiting_knowledge", "gap": gap}

    def ask_knowledge(state: GapLoopState, runtime: Runtime) -> dict:
        returned = runtime.response
        try:
            admit(returned, max_input_bytes=max_input_bytes)
            answer, edition = returned["answer"], returned["edition"]
            if answer["gap"] != state["gap"]:
                raise ValueError("answer does not name the requested gap")
            now = returned["now"]
            with closing(OfflineContract(ledger_path, fixture_mode=True)) as ledger:
                gap = ledger.get(state["gap"])
                context = ledger.get(gap["binding"])["context"]
                expected = InterruptBinding(
                    workflow_version=context["version"],
                    task_id=context["task_id"],
                    revision_id=context["revision_id"],
                    operation_id=state["operation_id"],
                    artifact_digest=digest({"answer": digest(answer), "edition": digest(edition)}),
                    kind="knowledge_edition",
                    policy_digest=state["policy_digest"],
                )
                answer_id = ledger.knowledge_return(
                    answer, actor=returned.get("actor", "Knowledge"), now=now, open_only=True
                )
        except INPUT_ERRORS as error:
            return {"route": "refused", "status": "refused", "refusals": [str(error)]}
        return {
            "route": "review",
            "status": "awaiting_review",
            "now": now,
            "answer": answer_id,
            "edition": edition,
            "binding": expected.model_dump(mode="json"),
            **CLEARED,
        }

    def refuse_review(codes: list[str]) -> dict:
        return {
            "route": "retry",
            "status": "awaiting_review",
            **CLEARED,
            "refusals": codes,
        }

    def final_review(state: GapLoopState, runtime: Runtime) -> dict:
        response = runtime.response
        try:
            admit(response, max_input_bytes=max_input_bytes)
            expected = InterruptBinding.model_validate(state["binding"])
            envelope = SignedReviewReceipt.model_validate_json(canonical(response["envelope"]))
            decision = response["decision"]
            output = envelope.receipt.approved_output
            refusals = [
                *trust_refusals(check, envelope, expected),
                *check_human_decision(decision, envelope, expected),
            ]
            if refusals:
                return refuse_review(sorted(set(refusals)))
        except INPUT_ERRORS:
            return refuse_review(["invalid_review"])
        return {
            "route": decision,
            "status": {"approve": "approved", "reject": "rejected", "change": "change_requested"}[decision],
            "decision": decision,
            "approved_digest": output.sha256 if output else None,
            "receipt_id": envelope.receipt_id,
            "receipt": envelope.model_dump(mode="json", by_alias=True),
            "refusals": [],
        }

    def resume_once(state: GapLoopState, runtime: Runtime) -> dict:
        try:
            expected = InterruptBinding.model_validate(state["binding"])
            envelope = SignedReviewReceipt.model_validate_json(canonical(state["receipt"]))
            receipt = envelope.receipt
            now = max((state["now"], receipt.issued.isoformat()), key=instant)
            legacy = {
                "id": envelope.receipt_id,
                "reviewer": REVIEWER,
                "scope": "offline-fixture-only",
                "decision": "accept",
                "payload_hash": expected.artifact_digest,
                "reviewed_at": receipt.issued.isoformat(),
                "expires_at": receipt.expires.isoformat(),
            }
            with closing(OfflineContract(ledger_path, fixture_mode=True)) as ledger, ledger._transaction():
                # SQLite may wait for another writer. Check current trust only
                # after acquiring the lock and before writing either ledger row.
                refusals = [
                    *trust_refusals(check, envelope, expected),
                    *check_human_decision(state["decision"], envelope, expected),
                ]
                if state["decision"] != "approve":
                    refusals.append("decision_mismatch")
                if refusals:
                    return refuse_review(sorted(set(refusals)))
                result = ledger.review_and_resume(
                    state["candidate"], state["answer"], state["edition"], legacy, now
                )
        except INPUT_ERRORS as error:
            return {"route": "done", "status": "refused", **CLEARED, "refusals": [str(error)]}
        record_consumed(envelope, runtime.workflow_id, now)
        return {"route": "done", "status": "complete", "result": result}

    return Workload(
        "gap", GapLoopState,
        {node.__name__: node for node in (
            admit_run, refuse_admission, pause, ask_knowledge, final_review, resume_once
        )},
        GapLoopInput, verifiers=(verifier,) if verifier is not None else (),
    )
