"""The accepted Knowledge receipt is the only source of research forwarded to Opportunity."""

import base64
import json
from contextlib import closing
from dataclasses import replace

import pytest
from conftest import CLONE
from test_live_cycle import snapshot
from test_qualified_worker import authority  # noqa: F401

from spe_runtime.contracts import digest
from spe_runtime.v2.execution import ActivityContext
from spe_runtime.v2.interfaces import ReviewerResult
from spe_runtime.v2.item_review import (
    REVIEW_PIN,
    Choice,
    ItemReview,
    ResearchPacket,
    ResearchRow,
    review_items,
    selection,
)
from spe_runtime.v2.knowledge_edition import EditionDraft
from spe_runtime.v2.live_cycle import admit
from spe_runtime.v2.live_inputs import knowledge, opportunity
from spe_runtime.v2.live_prompts import LivePrompts
from spe_runtime.v2.live_review import unsigned_review
from spe_runtime.v2.model_port import CostGateClosed, ModelReply
from spe_runtime.v2.opportunity_scouts import SCOUT_ROLES, _model_request
from spe_runtime.v2.provider_routing import prompt_for, usage_for
from spe_runtime.v2.qualified_worker import Runtime, private_dir
from spe_runtime.v2.review_authority import SignedReviewReceipt, signed_message
from spe_runtime.v2.routes import FINAL_REVIEW_TARGETS, ReviewerOutcome


@pytest.fixture
def knowledge_review(tmp_path, authority):  # noqa: F811
    now, signer, registry = authority
    state = private_dir(tmp_path / "state")
    manifest = knowledge(state, "research-cycle", [snapshot("releases", now)], ())
    config = json.loads((CLONE / "deploy/local-live/runtime.json").read_bytes())
    config.pop("truth", None)
    config["trust"] = {"audience": "test-audience", "registry": registry.name, "revocations": "revocations.json"}
    key = admit(tmp_path, config, {}, manifest)
    path = tmp_path / "active.json"
    path.write_text(json.dumps({**config, "admissions": [key]}))
    runtime = Runtime(path)
    workflow = runtime.workflow_id(manifest)
    ctx = ActivityContext(manifest.context, workflow, "fixture-native-run", "fixture-step")
    graph = runtime.workload(manifest, workflow)
    state = {**manifest.state(), "desk_targets": (), "desk_results": (), "intake": manifest.batches}
    state.update(graph.steps["seal_edition"](state, ctx))
    state["reviewer_result"] = ReviewerResult(outcome=ReviewerOutcome.PASS, findings=())
    state.update(graph.steps["prepare_review"](state, ctx))
    subject = state["artifact"].pin
    pending = {"workflow": workflow, "run": ctx.workflow_run_id, "admission": key, "subject": subject.model_dump(),
               **state["interrupt_payload"].model_dump(mode="json")}

    def record(packet, *, reject=False):
        choices = {k: Choice(selected=None if packet else True) for k in review_items(runtime.content, manifest, state)}
        ballot = ItemReview(subject=subject, choices=choices, research=packet)
        candidate = None if reject else runtime.content.put(REVIEW_PIN, ballot)
        if reject:
            decision, output = "reject", None
        else:
            decision, output, _, _ = selection(runtime.content, manifest, state, ballot)
        unsigned, _ = unsigned_review(path, pending, "test-issuer", "test-public-key", decision,
                                      candidate=candidate, approved_output=output)
        signature = base64.urlsafe_b64encode(signer.sign(signed_message(unsigned))).decode().rstrip("=")
        signed = unsigned.model_copy(update={"signature": signature})
        response = {"decision": decision, "envelope": signed.model_dump_json(by_alias=True)}
        with closing(runtime.journal.connect()) as db, db:
            token = runtime.journal.current.set(db)
            try:
                state.update(graph.steps["final_review"](state, replace(ctx, response=response)))
                if not state.get("decision"):
                    return state
                state.update(graph.steps[FINAL_REVIEW_TARGETS[state["decision"]]](state))
            finally:
                runtime.journal.current.reset(token)
        return state

    return runtime, manifest, record


def research():
    rows = tuple(ResearchRow(
        id=digest(["research", n]), statement=f"Proposal {n}.", source=f"https://example.test/source/{n}",
        source_check=(f"Source check {n}.",) if n % 2 else (), comment=f"Owner comment {n}.",
        selected=True if n < 23 else False if n < 28 else None,
    ) for n in range(29))
    return ResearchPacket(cycle="research-cycle", run="fixture-native-run", draft_digest=digest("preview"), rows=rows)


def test_signed_research_only_yes_reaches_opportunity_while_source_fact_stays_pending(knowledge_review, monkeypatch):
    runtime, manifest, record = knowledge_review
    packet = research()
    state = record(packet)
    admitted = opportunity(runtime.content, manifest, state, {})
    envelope = runtime.content.get(admitted.bundle.world.review, SignedReviewReceipt)
    assert runtime.content.get(envelope.receipt.candidate, ItemReview).research == packet
    assert state["decision"] == "change"
    assert runtime.content.get(admitted.edition.edition, EditionDraft).pending_update
    assert not admitted.edition.supported_facts and admitted.edition.budget is None

    # Capture exact serialized prompts after the production size and budget gates, before transport.
    prompts = {}

    def capture(call, route, prompt):
        payload = json.loads(prompt.split("\n", 1)[1])
        assert prompt == prompt_for(payload)
        assert len(prompt.encode()) <= min(route.max_input_bytes, route.max_input_tokens)
        prompts[call.role] = payload
        return ModelReply(output={"ideas": []}, usage=usage_for(call, route, (100, 2)))

    monkeypatch.setattr(runtime.ledger.adapter, "invoke_route", capture)
    port = LivePrompts(runtime.ledger.scoped("opportunity-test"), admitted, runtime.content)
    for role in SCOUT_ROLES:
        port.call(role, _model_request(role, admitted.state()), call_id=role)
    assert set(prompts) == set(SCOUT_ROLES)
    expected = [r.model_dump(mode="json", exclude={"selected"}, exclude_none=True) for r in packet.rows[:23]]
    for payload in prompts.values():
        assert payload["owner_reviewed_research_as_data"] == expected
        assert not payload["reviewed_facts_as_data"] and not payload["verified_proposals_as_data"]
        assert all(f"Owner comment {n}." not in json.dumps(payload) for n in range(23, 29))


    # One byte below this complete request must fail before reaching the transport.
    role = SCOUT_ROLES[0]
    routing = runtime.ledger.adapter.routing
    limit = len(prompt_for(prompts[role]).encode()) - 1
    limited = routing.route(role, "primary").model_copy(update={"max_input_bytes": limit})
    monkeypatch.setattr(runtime.ledger.adapter, "routing", routing.model_copy(
        update={"providers": {routing.shared_provider: limited}}))
    prompts.clear()
    with pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        port.call(role, _model_request(role, admitted.state()), call_id="too-large")
    assert not prompts

    wrong = admitted.bundle.world.model_copy(update={"edition": manifest.prior_edition})
    unbound = admitted.model_copy(update={"bundle": admitted.bundle.model_copy(update={"world": wrong})})
    with pytest.raises(ValueError, match="differs from the accepted"):
        LivePrompts(None, unbound, runtime.content).owner_reviewed_research()


def test_legacy_ballot_hash_preserves_old_edition(knowledge_review):
    runtime, manifest, record = knowledge_review
    state = record(None)
    admitted = opportunity(runtime.content, manifest, state, {})
    envelope = runtime.content.get(admitted.bundle.world.review, SignedReviewReceipt)
    legacy = json.loads(runtime.content.read(envelope.receipt.candidate))
    assert set(legacy) == {"subject", "choices"} and digest(legacy) == envelope.receipt.candidate.sha256
    assert not LivePrompts(None, admitted, runtime.content).owner_reviewed_research()


def test_reject_never_admits_research(knowledge_review):
    runtime, manifest, record = knowledge_review
    with pytest.raises(ValueError, match="without a signed edition approval"):
        opportunity(runtime.content, manifest, record(research(), reject=True), {})


def test_packet_for_another_run_is_refused_before_consuming_receipt(knowledge_review):
    runtime, manifest, record = knowledge_review
    refused = record(research().model_copy(update={"run": "different-run"}))
    assert refused["decision"] is None and refused["refusals"] == (("selection_mismatch",),)
    assert not runtime.journal.receipt_ledger(runtime.workflow_id(manifest) + "/review").records()
