"""Standalone final plan review and its checkpointed, delivery-off outbox."""

from typing import TypedDict

from opentelemetry.trace import Tracer

from ..contracts import digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import Context, Hash
from .interfaces import OutboxUpdate, OwnerPlanRow, PlanArtifact, PlanState, ReviewerInput
from .item_review import REVIEW_PIN
from .model_port import MeteredCallPort
from .receipt_verifier import ReceiptVerifier
from .review_authority import SignedReviewReceipt
from .review_nodes import (
    FINAL_REVIEW_TARGETS,
    final_review,
    prepare_review,
    reviewer,
)
from .routes import FinalReviewOutcome
from .run_scoring import record_scored_run


class PlanReviewInput(TypedDict):
    proposable: bool
    artifact: PlanArtifact | None
    review_input: ReviewerInput | None


class PlanReviewState(PlanState):
    proposable: bool


def selected_plan_approved(state):
    draft, artifact = state.get("draft"), state.get("artifact")
    if (state.get("decision") != FinalReviewOutcome.CHANGE or not draft or not artifact
            or not draft.selected_from or draft.selected_from != artifact.supersedes):
        return False
    envelope = SignedReviewReceipt.model_validate_json(state["receipt_envelope"])
    receipt = envelope.receipt
    return (envelope.binding.kind == "plan" and envelope.receipt_id == state.get("receipt_id")
            and receipt.decision == "supersede" and receipt.subject == draft.selected_from
            and envelope.binding.artifact_digest == receipt.subject.sha256 and receipt.candidate is not None
            and receipt.candidate.id == REVIEW_PIN and receipt.approved_output == artifact.pin
            and state.get("approved_digest") == artifact.pin.sha256)


def write_owner_plan(state: PlanState, *, context: Context) -> OutboxUpdate:
    """Project a verified approval to one deterministic row, not an external write."""
    artifact = state.get("artifact")
    approved = state.get("approved_digest")
    if (
        (state.get("decision") != FinalReviewOutcome.APPROVE and not selected_plan_approved(state))
        or not state.get("receipt_id")
        or artifact is None
        or approved != artifact.pin.sha256
    ):
        raise ValueError("the outbox requires approval of the sealed plan")
    row = OwnerPlanRow(
        schema="spe.delivery.v1",
        event_id=digest(
            {
                "destination": "owner_plan",
                "task": context.task_id,
                "revision": context.revision_id,
                "operation": context.operation_id,
                "artifact": approved,
            }
        ),
        payload_sha256=artifact.pin.sha256,
        destination="owner_plan",
        state="pending",
        attempt=0,
        receipt=None,
        checked_at=None,
        error_class=None,
    )
    return {"owner_plan": row}


def build_plan_review(
    *, model_port: MeteredCallPort, verifier: ReceiptVerifier, workflow_version: str, policy_digest: Hash
) -> Workload:
    """Build the review tail of W2; use a dedicated checkpoint thread per plan operation.

    The outbox is a single state slot. No delivery adapter is accepted or invoked.
    """

    def admit(state: PlanReviewState, runtime: Runtime) -> dict:
        if state.get("owner_plan") is not None:
            raise ValueError("this plan operation already has an outbox row")
        return {"owner_plan": None, "decision": None, "approved_digest": None, "receipt_id": None}

    return Workload(
        "plan_review", PlanReviewState,
        {
            "admit": admit,
            **plan_review_steps(
                model_port=model_port, verifier=verifier,
                workflow_version=workflow_version, policy_digest=policy_digest,
            ),
        },
        PlanReviewInput, verifiers=(verifier,),
    )


def plan_review_steps(
    *,
    model_port: MeteredCallPort,
    verifier: ReceiptVerifier,
    workflow_version: str,
    policy_digest: Hash,
    tracer: Tracer | None = None,
) -> dict:

    def run_reviewer(state: PlanState, runtime: Runtime) -> dict:
        # No automatic redraft in this tail. The shared node escalates fixable
        # findings to the human, who can return the plan for revision.
        return reviewer(state, context=runtime.context, model_port=model_port, scope="plan", tracer=tracer)

    def prepare(state: PlanState, runtime: Runtime) -> dict:
        if tracer is not None and (draft := state.get("draft")) is not None:
            record_scored_run(
                tracer,
                runtime.context,
                "plan",
                "plan",
                draft.model_dump(mode="json", by_alias=True),
                artifact_pin=state["artifact"].pin,
                usage=state.get("usage", ()),
            )
        return prepare_review(
            state,
            context=runtime.context,
            workflow_version=workflow_version,
            kind="plan",
            tracer=tracer,
            policy_digest=policy_digest,
        )

    def review(state: PlanState, runtime: Runtime) -> dict:
        return final_review(state, context=runtime.context, verifier=verifier, tracer=tracer, raw=runtime.response)

    def enqueue(state: PlanState, runtime: Runtime) -> OutboxUpdate:
        binding = state["interrupt_payload"].binding
        scope = runtime.context.model_copy(
            update={
                "task_id": binding.task_id,
                "revision_id": binding.revision_id,
                "operation_id": binding.operation_id,
            }
        )
        return write_owner_plan(state, context=scope)

    def changed(state: PlanState, runtime: Runtime) -> OutboxUpdate:
        return enqueue(state, runtime) if selected_plan_approved(state) else {"owner_plan": None}

    def no_row(state: PlanState) -> OutboxUpdate:
        return {"owner_plan": None}

    return {
        "reviewer": run_reviewer,
        "prepare_review": prepare,
        "final_review": review,
        FINAL_REVIEW_TARGETS[FinalReviewOutcome.APPROVE]: enqueue,
        FINAL_REVIEW_TARGETS[FinalReviewOutcome.REJECT]: no_row,
        FINAL_REVIEW_TARGETS[FinalReviewOutcome.CHANGE]: changed,
    }
