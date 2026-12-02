"""Standalone Opportunity graph: pinned discovery, triage and signed review."""

from collections.abc import Mapping
from typing import Literal

from opentelemetry.trace import Tracer

from ..contracts import digest
from .execution import ActivityContext as Runtime, Replace, Workload
from .contracts import Context, Hash
from .interfaces import OpportunityGraphInput
from .model_port import MeteredCallPort
from .opportunity_levers import DatedRules, challenge, challenge_join
from .opportunity_scouts import shortlist_steps
from .opportunity_triage import EditionInputs, IdeaInputs, TriageState, s10_question, triage
from .receipt_verifier import ReceiptVerifier
from .review_nodes import final_review, prepare_review, reviewer
from .routes import FailureRoute
from .run_scoring import record_scored_run
from .state import Failure


class OpportunityRunState(TriageState, total=False):
    gap_requests: tuple[dict, ...]
    review_target: Literal["commit_edition", "record_rejection", "revise_draft"] | None
    committed_digest: Hash | None
    decided_operations: tuple[Hash, ...]


def build_opportunity(
    *,
    model_port: MeteredCallPort,
    verifier: ReceiptVerifier,
    rules: DatedRules,
    edition: EditionInputs,
    ideas: Mapping[str, IdeaInputs],
    workflow_version: str,
    policy_digest: Hash,
    tracer: Tracer | None = None,
    already_proposed=None,
    reviewed_leads=None,
    creative=False,
) -> Workload:
    """Compose the S13 nodes; approval commits the pinned body to the checkpoint."""
    kind = "opportunities"

    def operation_key(context: Context) -> Hash:
        return digest([context.task_id, context.revision_id, context.operation_id])

    def validate_input(state: OpportunityRunState, runtime: Runtime) -> dict:
        bundle = state["bundle"]
        # START admits a new round; an interrupt resume bypasses this node.
        reset = {
            field: Replace(()) for field in ("scout_ideas", "scout_occurrences", "scout_exclusions", "scout_notes", "comparisons", "challenges", "usage", "gaps")
        }
        reset.update(
            shortlist=(),
            candidate_decisions=(),
            cases=(),
            gap_requests=(),
            triage_routes={},
            criteria={},
            case_bodies={},
            case_refusals={},
            revisit_triggers={},
            draft_body={},
            artifact=None,
            review_input=None,
            reviewer_result=None,
            interrupt_payload=None,
            decision=None,
            approved_digest=None,
            receipt_id=None,
            refusals=(),
            review_target=None,
            committed_digest=None,
        )
        failure = None
        if (
            runtime.context != bundle.context
            or state["world_digest"] != bundle.world.edition.sha256
            or edition.edition != bundle.world.edition
        ):
            failure = Failure(route=FailureRoute.PIN_MISMATCH, node="admit", detail="world or run")
        elif operation_key(bundle.context) in state.get("decided_operations", ()):
            failure = Failure(
                route=FailureRoute.CONTINUATION_MISMATCH, node="admit", detail="operation already decided"
            )
        return {**reset, "failures": Replace((failure,) if failure else ())}

    def run_challenger(state: OpportunityRunState, runtime: Runtime) -> dict:
        return challenge(state, context=runtime.context, model_port=model_port, rules=rules, tracer=tracer)

    def join_challenges(state: OpportunityRunState, runtime: Runtime) -> dict:
        return challenge_join(state, context=runtime.context, rules=rules)

    def run_triage(state: OpportunityRunState, runtime: Runtime) -> dict:
        ctx = runtime.context
        update = triage(
            state, context=ctx, model_port=model_port, edition=edition, ideas=ideas, tracer=tracer
        )
        return {
            **update,
            "gap_requests": tuple(
                {
                    "candidate": gap.candidate.id,
                    "question": s10_question(gap),
                    "operation_id": digest([ctx.operation_id, gap.pin.id]),
                    "policy_digest": policy_digest,
                    "now": ctx.cutoff.isoformat(),
                }
                for gap in update["gaps"]
            ),
        }

    def agent(state: OpportunityRunState, runtime: Runtime) -> dict:
        return reviewer(
            state,
            context=runtime.context,
            model_port=model_port,
            tracer=tracer,
            scope=kind,
            draft_body=state["draft_body"],
            revisions_left=1,
        )

    def prepare(state: OpportunityRunState, runtime: Runtime) -> dict:
        record_scored_run(
            tracer,
            runtime.context,
            "triage",
            kind,
            state["draft_body"],
            usage=state.get("usage", ()),
        )
        return prepare_review(
            state,
            context=runtime.context,
            workflow_version=workflow_version,
            kind=kind,
            policy_digest=policy_digest,
            tracer=tracer,
        )

    def human(state: OpportunityRunState, runtime: Runtime) -> dict:
        update = final_review(state, context=runtime.context, verifier=verifier, tracer=tracer, raw=runtime.response)
        if update.get("decision") is not None:
            update = {
                **update,
                "decided_operations": (*state.get("decided_operations", ()), operation_key(runtime.context)),
            }
        return update

    def commit(state: OpportunityRunState) -> dict:
        return {"review_target": "commit_edition", "committed_digest": state["approved_digest"]}

    def revision(state: OpportunityRunState) -> dict:
        # Only a rebuilt, selected body can match the changed output digest.
        if state["approved_digest"] == digest(state["draft_body"]):
            return commit(state)
        return {"review_target": "revise_draft"}

    return Workload(
        "opportunity", OpportunityRunState,
        {
            "admit": validate_input,
            **shortlist_steps(model_port=model_port, tracer=tracer, already_proposed=already_proposed,
                              reviewed_leads=reviewed_leads, creative=creative, supported_facts=edition.supported_facts),
            "challenger": run_challenger,
            "challenge_join": join_challenges,
            "triage": run_triage,
            "reviewer": agent,
            "prepare_review": prepare,
            "final_review": human,
            "commit_edition": commit,
            "record_rejection": lambda state: {"review_target": "record_rejection"},
            "revise_draft": revision,
        },
        OpportunityGraphInput, verifiers=(verifier,),
    )
