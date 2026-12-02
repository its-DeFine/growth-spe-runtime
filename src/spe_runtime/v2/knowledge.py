"""Standalone Knowledge graph: pinned intake, desk fan-out and signed edition decisions."""

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Annotated

from opentelemetry.trace import Tracer

from .execution import ActivityContext as Runtime, Replace, Workload
from .contracts import ID, Artifact, Batch, Closed, Context, Hash, Pin
from .interfaces import KnowledgeGraphInput, KnowledgeGraphOutput, ReviewerInput, ReviewerResult
from .knowledge_admission import OfflineKnowledgeInbox
from .knowledge_desks import desk_steps
from .knowledge_edition import EditionDraft, EditionSealNode
from .knowledge_intake import (
    STOP_WITH_ALARM,
    WAIT_AGAIN,
    IntakeState,
    OperatorIntakeNode,
    PinnedInputUnavailable,
)
from .knowledge_spe import SPEDeskNode, load_and_fetch, operator_data
from .model_port import MeteredCallPort
from .receipt_verifier import ReceiptVerifier, envelope_digest
from .review_authority import SignedReviewReceipt
from .review_nodes import final_review, prepare_review, reviewer
from .routes import FINAL_REVIEW_TARGETS, FinalReviewOutcome, ReviewerOutcome
from .run_scoring import RunScoring, record_scored_run
from .skeleton import DESK_TIMEOUT


class EditionDecision(Closed):
    """The signed decision's audit link; only approval may advance the edition."""

    decision: FinalReviewOutcome
    artifact: Artifact
    approved_digest: Hash | None
    receipt_id: ID
    receipt_digest: Hash


def _merge_targets(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(left) | set(right)))


class W1State(IntakeState, total=False):
    desk_targets: Annotated[tuple[str, ...], _merge_targets]
    edition_decision: EditionDecision | None


class W1Output(KnowledgeGraphOutput, total=False):
    intake_target: str | None
    edition_decision: EditionDecision | None


def build_knowledge_graph(
    *,
    intake: OperatorIntakeNode,
    seal: EditionSealNode,
    fetch: Callable[[Context], tuple[Batch, ...]],
    model_port: MeteredCallPort,
    verifier: ReceiptVerifier,
    rubric: Pin,
    policy: Pin,
    record_decision: Callable[[EditionDecision], None],
    offline_inbox: OfflineKnowledgeInbox | None = None,
    workflow_version: str = "w1-v2",
    tracer: Tracer | None = None,
    timeout_seconds: float = DESK_TIMEOUT.total_seconds(),
) -> Workload:
    """Build W1 for async invocation. The decision port must be idempotent by receipt ID.

    The port records approval, rejection or a human revision request. Only the
    approval record carries a signed artifact that can become the next parent.
    Draft storage is content-addressed and never advances the parent itself.
    For offline production pass offline_inbox and admit each new input through it
    before invocation. Resume with the same store and the checkpointed pin. The
    injected intake resolver remains available to callers supplying their own
    immutable store.
    """
    if offline_inbox is not None:
        intake = replace(intake, inbox_for=offline_inbox.resolve)
    content = seal.content
    desk = SPEDeskNode(content, seal.source_facts)
    quoted = partial(operator_data, content)
    kind = "ecosystem_report"

    def fetch_inputs(state: W1State, runtime: Runtime) -> dict:
        update = load_and_fetch(state, context=runtime.context, content=content, fetch=fetch)
        return {
            **update,
            "intake": Replace(update.get("intake", ())),
            "day_route": None,
            "statements": (),
            "operator_question_ids": (),
            "artifact": None,
            "edition_view": None,
            "edition_decision": None,
            "desk_targets": Replace(()),
            "desk_results": Replace(()),
            "returns": Replace(()),
            "deliveries": Replace(()),
            "failures": Replace(()),
            "usage": Replace(()),
            "review_input": None,
            "reviewer_result": None,
            "interrupt_payload": None,
            "decision": None,
            "approved_digest": None,
            "receipt_id": None,
            "receipt_digest": None,
            "receipt_envelope": None,
            "refusals": (),
        }

    def ingest(state: W1State, runtime: Runtime) -> dict:
        return intake(state, context=runtime.context, model_port=model_port, tracer=tracer)

    def review_input(state: W1State, artifact: Artifact) -> ReviewerInput:
        view = state["edition_view"]
        accepted = content.get(artifact.pin, EditionDraft).accepted
        return ReviewerInput(
            artifact_digest=artifact.pin.sha256,
            rubric_ref=rubric,
            evidence_refs=tuple(
                dict.fromkeys(
                    (
                        artifact.pin,
                        view.parent,
                        artifact.coverage,
                        view.update_record,
                        *artifact.intake,
                        *view.fact_refs,
                        *accepted,
                    )
                )
            ),
        )

    def seal_draft(state: W1State, runtime: Runtime) -> dict:
        for target in (STOP_WITH_ALARM, WAIT_AGAIN):
            if target in state["desk_targets"]:
                return {"intake_target": target}
        update = seal(state, context=runtime.context, model_port=model_port, tracer=tracer)
        artifact = update.get("artifact")
        if artifact is not None:
            try:
                update["review_input"] = review_input({**state, **update}, artifact)
            except PinnedInputUnavailable:
                return {"intake_target": WAIT_AGAIN}
        return update

    def run_reviewer(state: W1State, runtime: Runtime, *, ordinal: int) -> dict:
        try:
            data = quoted(state, runtime.context.cutoff)
        except PinnedInputUnavailable:
            return {"intake_target": WAIT_AGAIN}
        return reviewer(
            state,
            context=runtime.context,
            model_port=model_port,
            tracer=tracer,
            scope=kind,
            ordinal=ordinal,
            revisions_left=1 - ordinal,
            operator_data=data,
        )

    def revise_for_agent(state: W1State) -> dict:
        # One bounded revision annotates the draft with requested fixes; it
        # cannot edit checked facts. The second review can escalate unresolved checks.
        artifact = state["artifact"]
        try:
            prior = content.get(artifact.pin, EditionDraft)
            findings = state["reviewer_result"].findings
            revised = EditionDraft.model_validate(
                {
                    **vars(prior),
                    "revision_findings": findings,
                }
            )
            edition = content.put("knowledge-edition", revised)
            if edition != artifact.pin:
                artifact = artifact.model_copy(
                    update={
                        "pin": edition,
                        "output": artifact.output.model_copy(
                            update={"pin": edition, "private_path": edition.sha256}
                        ),
                    }
                )
                return {
                    "artifact": artifact,
                    "edition_view": state["edition_view"].model_copy(update={"edition": edition}),
                    "review_input": review_input(state, artifact),
                }
        except (PinnedInputUnavailable, OSError):
            pass
        return {
            "reviewer_result": ReviewerResult(
                outcome=ReviewerOutcome.ESCALATE,
                findings=state["reviewer_result"].findings,
            ),
        }

    def prepare(state: W1State, runtime: Runtime) -> dict:
        if isinstance(tracer, RunScoring):
            artifact = state["artifact"]
            try:
                draft = content.get(artifact.pin, EditionDraft)
            except PinnedInputUnavailable:
                # A telemetry-only read must not change the review route.
                draft = None
            if draft is not None:
                record_scored_run(
                    tracer,
                    runtime.context,
                    "edition",
                    "report",
                    draft.wire(),
                    artifact_pin=artifact.pin,
                    usage=state.get("usage", ()),
                )
        return prepare_review(
            state,
            context=runtime.context,
            tracer=tracer,
            workflow_version=workflow_version,
            kind=kind,
            policy_digest=policy.sha256,
        )

    def human(state: W1State, runtime: Runtime) -> dict:
        return final_review(state, context=runtime.context, tracer=tracer, verifier=verifier, raw=runtime.response)

    def persist_decision(state: W1State) -> dict:
        artifact = state["artifact"]
        envelope = SignedReviewReceipt.model_validate_json(state["receipt_envelope"])
        if envelope_digest(envelope) != state["receipt_digest"] or envelope.receipt_id != state["receipt_id"]:
            raise ValueError("decision receipt does not match its verified envelope")
        review = content.put("edition-review", envelope)
        # Item review has already rebuilt the selected artifact from the signed ballot.
        if state["decision"] is FinalReviewOutcome.APPROVE or (
            state["decision"] is FinalReviewOutcome.CHANGE and envelope.receipt.candidate
            and envelope.receipt.candidate.id == "item-review"
        ):
            if state["approved_digest"] != artifact.pin.sha256:
                raise ValueError("approval does not bind the current edition")
            artifact = artifact.model_copy(update={"review": review})
        record = EditionDecision(
            decision=state["decision"],
            artifact=artifact,
            approved_digest=state["approved_digest"],
            receipt_id=state["receipt_id"],
            receipt_digest=state["receipt_digest"],
        )
        record_decision(record)
        return {"edition_decision": record, "artifact": artifact}

    steps = {
        "load_and_fetch": fetch_inputs,
        "operator_intake": ingest,
        "seal_edition": seal_draft,
        "reviewer": partial(run_reviewer, ordinal=0),
        "reviewer_again": partial(run_reviewer, ordinal=1),
        "revise_for_agent": revise_for_agent,
        "prepare_review": prepare,
        "final_review": human,
        **{target: persist_decision for target in FINAL_REVIEW_TARGETS.values()},
        **desk_steps({"spe": desk}, model_port=model_port, tracer=tracer, operator_data=quoted),
    }
    return Workload(
        "knowledge", W1State, steps, KnowledgeGraphInput, W1Output,
        desk_timeout=timedelta(seconds=timeout_seconds), verifiers=(verifier,),
    )
