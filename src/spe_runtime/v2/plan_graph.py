"""Compose the completed-W2 plan writer with standalone final review."""

from opentelemetry.trace import Tracer

from .execution import ActivityContext as Runtime, Workload
from .contracts import Hash, Pin
from .interfaces import PlanGraphInput, PlanState, PlanWriterNode, ReviewerInput
from .model_port import MeteredCallPort
from .plan_outbox import plan_review_steps
from .receipt_verifier import ReceiptVerifier


def build_plan_graph(
    *,
    writer: PlanWriterNode,
    model_port: MeteredCallPort,
    verifier: ReceiptVerifier,
    rubric_ref: Pin,
    workflow_version: str,
    policy_digest: Hash,
    tracer: Tracer | None = None,
) -> Workload:
    """Build one checkpointed graph; use a new thread for each plan operation."""

    def write_plan(state: PlanState, runtime: Runtime) -> dict:
        if state.get("owner_plan") is not None:
            raise ValueError("this plan operation already has an outbox row")
        update = writer(state, context=runtime.context, model_port=model_port)
        artifact, draft = update.get("artifact"), update.get("draft")
        review_input = None
        if draft is not None and artifact is not None and not update.get("failures"):
            evidence = [artifact.pin, state["charter_ref"], artifact.coverage]
            for idea in draft.ideas:
                evidence.extend((idea.idea, *idea.reasons, *idea.against_reasons))
                for action in idea.actions:
                    evidence.extend(action.evidence_refs)
            review_input = ReviewerInput(
                artifact_digest=artifact.pin.sha256,
                rubric_ref=rubric_ref,
                evidence_refs=tuple(dict.fromkeys(evidence)),
            )
        return {
            "research": (),
            "operator_question_ids": (),
            **update,
            "review_input": review_input,
            "owner_plan": None,
            "decision": None,
            "approved_digest": None,
            "receipt_id": None,
        }

    return Workload(
        "plan", PlanState,
        {
            "plan_writer": write_plan,
            **plan_review_steps(
                model_port=model_port, verifier=verifier, workflow_version=workflow_version,
                policy_digest=policy_digest, tracer=tracer,
            ),
        },
        PlanGraphInput, verifiers=(verifier,),
    )
