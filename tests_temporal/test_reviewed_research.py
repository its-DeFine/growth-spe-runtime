"""The accepted Knowledge receipt is the only source of research forwarded to Opportunity."""

import base64
import json
import re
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
def knowledge_gate(tmp_path, authority, request):  # noqa: F811
    now, signer, registry = authority
    state = private_dir(tmp_path / "state")
    feeds = getattr(request, "param", ("releases",))
    manifest = knowledge(state, "research-cycle", [snapshot(feed, now) for feed in feeds], ())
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

    def issue(decision, candidate, output):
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

    return runtime, manifest, state, pending, issue


@pytest.fixture
def knowledge_review(knowledge_gate):
    runtime, manifest, state, _, issue = knowledge_gate

    def record(packet, *, reject=False):
        choices = {k: Choice(selected=None if packet else True) for k in review_items(runtime.content, manifest, state)}
        ballot = ItemReview(subject=state["artifact"].pin, choices=choices, research=packet)
        if reject:
            return issue("reject", None, None)
        decision, output, _, _ = selection(runtime.content, manifest, state, ballot)
        return issue(decision, runtime.content.put(REVIEW_PIN, ballot), output)

    return runtime, manifest, record


@pytest.fixture
def knowledge_form(knowledge_gate):
    from spe_runtime.v2.review_form import PendingReview

    runtime, manifest, state, pending, issue = knowledge_gate
    form = PendingReview(runtime.root / "active.json", runtime, pending, "test-issuer", "test-public-key", (),
                         artifact_click=True)
    form.state, form.subject = state, state["artifact"].pin
    form.items = review_items(runtime.content, manifest, state)

    async def fixture_record(decision, candidate, output):
        issue(decision, candidate, output)

    form.record = fixture_record
    return form


@pytest.mark.parametrize("knowledge_gate", [()], indirect=True)
@pytest.mark.parametrize(("with_articles", "desk_votes", "expected"), [
    (True, ["pending"] * 8, "7 of 7 new world sources and 0 of 8 earlier desk proposals (8 pending)."),
    (False, ["yes"] * 2 + ["no"] * 3 + ["pending"] * 3, "2 of 8 desk proposals (3 declined, 3 pending)."),
], ids=["seven-new-sources", "desk-only"])
def test_knowledge_receipt_counts_submitted_research_without_source_facts(knowledge_form, with_articles, desk_votes,
                                                                         expected):
    from test_artifact_click import serve

    form = knowledge_form
    cycle = form.admission.cycle_id
    proposals = [{"statement": f"Desk claim {n}.", "source": f"https://example.org/desk/{n}"} for n in range(8)]
    (form.runtime.state / "claim-review-desk-results.json").write_text(json.dumps({
        "cycle": cycle, "desk_results": [{"desk": "livepeer", "fact_ids": [], "proposals": proposals,
            "coverage": {"scope": "fixture", "status": "partial", "missing": []}}]}))
    articles = [{"category": "Research papers", "title": f"Article {n}", "url": f"https://example.org/world/{n}",
                 "date": "2026-12-01", "claim": f"World claim {n}.", "relevance": "Research.", "limitation": "Sample."}
                for n in range(7)]
    if with_articles:
        path = private_dir(form.runtime.state / "world-research") / f"{cycle}.json"
        path.write_text(json.dumps({"cycle": cycle, "scope": form.review_scope, "items": articles}))
    with serve(form) as client:
        html = client.get("").raise_for_status().text
        new, earlier = html.split("<details><summary>Earlier Knowledge items") if with_articles else ("", html)
        assert not form.items
        data = {"action": "advance", "draft": form.subject.sha256,
                "research-digest": re.search(r'name="research-digest" value="([0-9a-f]+)"', html)[1]}
        for section, votes in ((new, ["yes"] * (7 if with_articles else 0)), (earlier, desk_votes)):
            ids = re.findall(r'<select name="desk-([0-9a-f]+)"', section)
            for key, vote in zip(ids, votes, strict=True):
                data.update({f"desk-{key}": vote, f"desk-note-{key}": ""})
        receipt = client.post("submit", data=data).raise_for_status().text
    assert "For Opportunity, you selected " + expected in receipt
    assert "0 of 0" not in receipt
    signed = form.runtime.content.get(form.state["edition_decision"].artifact.review, SignedReviewReceipt)
    ballot = form.runtime.content.get(signed.receipt.candidate, ItemReview)
    assert all(data[f"desk-{r.id}"] == {True: "yes", False: "no", None: "pending"}[r.selected]
               for r in ballot.research.rows)
    assert len(ballot.research.rows) == (15 if with_articles else 8)


def test_world_research_form_carries_only_selected_articles_to_opportunity(knowledge_gate, knowledge_form, monkeypatch):
    from test_artifact_click import serve

    from spe_runtime.v2.claim_preview import Draft, DraftChoice, proposal_key
    from spe_runtime.v2.interfaces import ProposedFact

    form = knowledge_form
    runtime, manifest, state, _, _ = knowledge_gate
    rows = [{"category": category, "title": f"Article {n}", "url": f"https://example.org/report/{n}",
             "date": "2026-12-01", "claim": f"Measured observation {n}.", "relevance": f"Research use {n}.",
             "limitation": f"Evidence limit {n}."}
            for n, category in enumerate(("Research papers", "Competitor news", "GPU market"))]
    old = ProposedFact(statement="Earlier desk claim.", source="citation42 " + rows[0]["url"])
    old_id = proposal_key(manifest.cycle_id, "livepeer", old)
    (runtime.state / "claim-review-desk-results.json").write_text(json.dumps({
        "cycle": manifest.cycle_id, "desk_results": [{"desk": "livepeer", "fact_ids": [], "proposals": [old.model_dump()],
            "coverage": {"scope": "fixture", "status": "partial", "missing": []}}]}))
    form.draft_path.write_text(Draft(scope=form.review_scope, cycle=manifest.cycle_id, choices={},
        desk_choices={old_id: DraftChoice(selected=False, comment="Earlier private note.")}).model_dump_json())
    path = private_dir(runtime.state / "world-research") / f"{manifest.cycle_id}.json"
    supplement = {"cycle": manifest.cycle_id, "scope": form.review_scope, "items": [
        *rows, rows[0], {**rows[0], "title": "Repeated earlier item", "claim": old.statement}]}

    def snapshot(html):
        return re.search(r'name="research-digest" value="([0-9a-f]+)"', html)[1]

    with serve(form) as client:
        before = client.get("").raise_for_status().text
        assert "Earlier Knowledge items" not in before and "Earlier private note." in before
        path.write_text(json.dumps(supplement))
        html = client.get("").raise_for_status().text
        assert "New world research" in html, "The live Knowledge form ignored the world research file"
        assert snapshot(html) != snapshot(before)
        earlier = html.index("<details><summary>Earlier Knowledge items")
        assert html.index("New world research") < earlier < html.index("Source evidence for the fact book")
        assert html.index("Earlier private note.", earlier) < html.index("Go to the next stage", earlier)
        assert html.count("Earlier desk claim.") == 1 and "Repeated earlier item" not in html
        assert html.count('name="desk-note-') == 4
        data = {"action": "advance", "draft": form.subject.sha256, "research-digest": snapshot(html),
                f"desk-{old_id}": "no", f"desk-note-{old_id}": "Earlier private note."}
        for n in range(len(form.items)):
            data.update({f"keep-{n}": "pending", f"note-{n}": ""})
        for n, article in enumerate(rows):
            assert html.index(article["category"]) < earlier
            block, = [block for block in re.findall(r"<fieldset>.*?</fieldset>", html[:earlier], re.DOTALL)
                      if f'href="{article["url"]}"' in block]
            assert all(article[k] in block for k in ("title", "date", "claim", "relevance", "limitation"))
            key = re.search(r'<select name="desk-([a-f0-9]+)"', block)[1]
            data.update({f"desk-{key}": ("yes", "no", "pending")[n], f"desk-note-{key}": f"Owner note {n}."})
        # A change to the limit alone must invalidate every earlier rendered vote.
        rows[0]["limitation"] = "Revised evidence limit."
        path.write_text(json.dumps(supplement))
        stale = client.post("submit", data=data)
        assert stale.status_code == 400 and "changed" in stale.text and "edition_decision" not in state
        revised = client.get("").raise_for_status().text
        assert rows[0]["limitation"] in revised and snapshot(revised) != data["research-digest"]
        data["research-digest"] = snapshot(revised)
        receipt = client.post("submit", data=data).raise_for_status().text
        assert "Decision recorded" in receipt
        assert ("For Opportunity, you selected 1 of 3 new world sources (1 declined, 1 pending) and "
                "0 of 1 earlier desk proposal (1 declined). You accepted 0 of 1 source fact (1 pending).") in receipt

    admitted = opportunity(runtime.content, manifest, state, {})
    receipt = runtime.content.get(admitted.bundle.world.review, SignedReviewReceipt)
    ballot = runtime.content.get(receipt.receipt.candidate, ItemReview)
    assert ballot.research.draft_digest == snapshot(revised) and all(c.selected is None for c in ballot.choices.values())
    assert {r.source: r.selected for r in ballot.research.rows} == {
        old.source: False, rows[0]["url"]: True, rows[1]["url"]: False, rows[2]["url"]: None}
    expected, = [r.model_dump(mode="json", exclude={"selected"}, exclude_none=True)
                 for r in ballot.research.rows if r.selected is True]
    assert (expected["headline"], expected["source"], expected["statement"], expected["comment"]) == (
        rows[0]["title"], rows[0]["url"], rows[0]["claim"], "Owner note 0.")
    assert all(rows[0][key] in " ".join(expected["source_check"]) for key in ("date", "relevance", "limitation"))
    assert not admitted.edition.supported_facts
    seen = []

    def capture(call, route, prompt):
        payload = json.loads(prompt.split("\n", 1)[1])
        assert payload["owner_reviewed_research_as_data"] == [expected]
        seen.append(call.role)
        return ModelReply(output={"ideas": []}, usage=usage_for(call, route, (100, 2)))

    monkeypatch.setattr(runtime.ledger.adapter, "invoke_route", capture)
    port = LivePrompts(runtime.ledger.scoped("world-research-test"), admitted, runtime.content)
    for role in SCOUT_ROLES:
        port.call(role, _model_request(role, admitted.state()), call_id=role)
    assert seen == list(SCOUT_ROLES)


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


def test_selected_research_becomes_a_reviewable_no_spend_test(knowledge_review, monkeypatch):
    from spe_runtime.v2.live_inputs import plan
    from spe_runtime.v2.opportunity_triage import triage
    from spe_runtime.v2.plan_writer import PlanWriter

    runtime, manifest, record = knowledge_review
    packet = research()
    selected = packet.rows[0].model_copy(update={
        "statement": "A builder proposed tracking whether teams leave at integration or after credits end.",
    })
    packet = packet.model_copy(update={"rows": (selected, *packet.rows[1:])})
    admitted = opportunity(runtime.content, manifest, record(packet), {})
    state = admitted.state()
    ctx = ActivityContext(admitted.context, "fixture-opportunity", "fixture-run", "scout")
    test = {"lead_id": selected.id, "hypothesis": "Video builders abandon integration before pricing matters.",
            "missing_evidence": "Where did builders stop, and did they actually try the integration?",
            "free_test": "Read three public builder issue histories and count first failed integration steps.",
            "stop_rule": "Park this idea if none records an integration failure."}
    idea = {"idea": {"id": "builder-integration", "version": "1", "sha256": digest(test)},
            "world_digest": state["world_digest"], "evidence": [], "research_test": test}
    responses = {SCOUT_ROLES[0]: {"ideas": [idea]},
                 SCOUT_ROLES[1]: {"ideas": [{**idea, "research_test": {**test, "lead_id": packet.rows[23].id}}]},
                 SCOUT_ROLES[2]: {"ideas": [{**idea, "idea": {**idea["idea"], "id": "same-question-again"}}]},
                 "synthesis_editor": {"idea_ids": ["builder-integration", "same-question-again"]}}

    def invoke(call, route, prompt):
        return ModelReply(output=responses[call.role], usage=usage_for(call, route, (20, 5)))

    monkeypatch.setattr(runtime.ledger.adapter, "invoke_route", invoke)
    port = LivePrompts(runtime.ledger.scoped("conditional-test"), admitted, runtime.content)
    steps = runtime.workload(admitted, "conditional-test").steps
    scouts = [steps[role](state, ctx) for role in SCOUT_ROLES]
    assert len(scouts[0].get("scout_ideas", ())) == 1, "A reviewed lead can generate a conditional test"
    assert not scouts[1].get("scout_ideas"), "A rejected lead cannot ground a test"
    state["scout_ideas"] = scouts[0]["scout_ideas"] + scouts[2]["scout_ideas"]
    state.update(steps["synthesis_editor"](state, ctx))
    assert len(state["shortlist"]) == 1
    state.update(triage(state, context=admitted.context, model_port=port, edition=admitted.edition, ideas={}))
    assert state["triage_routes"] == {"builder-integration": "needs_research"} and not state["cases"]
    assert len(state["gaps"]) == 1
    gap = state["gaps"][0]
    assert gap.research_lead_id == selected.id and gap.affected_claim == admitted.bundle.world.review
    assert (gap.requested_scope, gap.resume_condition, gap.knowledge_request, gap.revisit_trigger) == (
        test["hypothesis"], test["missing_evidence"], test["free_test"], test["stop_rule"])
    item = review_items(runtime.content, admitted, state)["builder-integration"]
    assert test["free_test"] in item.description and selected.source in item.source

    # The supported adapter checks the approved body and carries its exact gaps into Plan.
    state.update(decision="approve", committed_digest=digest(state["draft_body"]))
    plan_input = plan(runtime.content, admitted, state, {})
    writer = PlanWriter(runtime.content, plan_input.rights, lambda cycle, incoming: plan_input.source.completed())
    update = writer(plan_input.state(), context=plan_input.context, model_port=port)
    draft = update["draft"]
    assert draft and draft.research == (gap,) and draft.goal_id is None
    assert not draft.ideas and not draft.decision_line and not update["usage"]
    assert runtime.content.get(update["artifact"].pin, type(draft)) == draft
    with pytest.raises(ValueError, match="approved body"):
        plan(runtime.content, admitted, {**state, "gaps": (gap.model_copy(update={"knowledge_request": "Altered"}),)}, {})


def test_editor_can_select_the_exact_variant_when_scouts_reuse_a_name_and_pin(knowledge_review, monkeypatch):
    from spe_runtime.v2.interfaces import ScoutIdea
    from spe_runtime.v2.opportunity_scouts import bind_scout_node

    runtime, manifest, record = knowledge_review
    packet = research()
    admitted = opportunity(runtime.content, manifest, record(packet), {})
    state = admitted.state()
    ctx = ActivityContext(admitted.context, "editor-fixture", "fixture-run", "editor")
    lead = packet.rows[0].id
    shared = {"idea": {"id": "clip-fit", "version": "1", "sha256": lead}, "world_digest": state["world_digest"],
              "evidence": [], "research_test": {"lead_id": lead, "hypothesis": "Can a builder deliver the clip?",
              "missing_evidence": "A documented match.", "free_test": "Compare the sources.", "stop_rule": "Stop at four."}}
    variants = [ScoutIdea.model_validate_json(json.dumps({**shared, "research_test": {**shared["research_test"],
                "missing_evidence": gap}})) for gap in ["A documented buyer request.", "A matching output format."]]
    other = variants[1].model_copy(update={"idea": variants[1].idea.model_copy(update={"id": "unique-name"})})
    state["scout_ideas"] = (*variants, other)
    observed = {}
    role = "synthesis_editor"

    def run(label, choose):
        def invoke(call, route, prompt):
            request = json.loads(prompt.split("\n", 1)[1])
            observed[label] = call.call_id, request
            return ModelReply(output={"idea_ids": choose(request["ideas"])}, usage=usage_for(call, route, (15, 2)))

        monkeypatch.setattr(runtime.ledger.adapter, "invoke_route", invoke)
        port = LivePrompts(runtime.ledger.scoped("test-" + label), admitted, runtime.content)
        return bind_scout_node(role, port)(state, ctx)

    historical = "s13a:" + digest([admitted.context.run_id, role, "opportunity", 1])
    ambiguous = run("bare", lambda _: ["clip-fit"])
    assert not ambiguous["shortlist"] and ambiguous["failures"][0].route == "pin_mismatch"
    explicit = run("exact", lambda rows: [rows[1].get("selection_id", "clip-fit")])
    assert explicit["shortlist"] == (variants[1],) and not explicit.get("failures"), "select the exact second body"
    call_id, request = observed["exact"]
    options = [row["selection_id"] for row in request["ideas"]]
    assert len(set(options)) == 3 and "clip-fit" not in options and options[2] == "unique-name"
    assert call_id == observed["bare"][0] != historical
    for label, selection in (("unknown", ["outside"]), ("same", [options[0], options[0]]),
                             ("two-variants", options[:2])):
        refusal = run(label, lambda _, selection=selection: selection)
        assert not refusal["shortlist"] and refusal["failures"][0].route == "pin_mismatch"

    state["scout_ideas"] = (variants[0], other)
    simple = run("legacy", lambda _: ["clip-fit"])
    assert simple["shortlist"] == (variants[0],) and observed["legacy"][0] == historical
    assert all("selection_id" not in row for row in observed["legacy"][1]["ideas"])


def test_research_prose_and_reviewed_anchors_survive_actual_scout_and_plan(knowledge_review, monkeypatch, authority):
    from test_artifact_click import serve
    from spe_runtime.v2.live_inputs import plan
    from spe_runtime.v2.live_cycle import bind_cycle_context
    from spe_runtime.v2.contracts import Pin
    from spe_runtime.v2.review_form import PendingReview
    from spe_runtime.v2.run_report import RunReports, stage_snapshot
    from spe_runtime.v2.native_state import WorkflowState
    from spe_runtime.v2.plan_writer import PlanWriter
    from spe_runtime.v2.review_form import plan_details

    runtime, manifest, record = knowledge_review
    packet = research()
    admitted = opportunity(runtime.content, manifest, record(packet), {})
    packet_path = runtime.root / "fictional-prism-premises.json"
    packet_path.write_text(json.dumps({"classification": "private", "sources": [{"id": "fictional-owner"}],
                           "context_id": "fixture-prism", "context_version": "one",
                           "owner_premises": {"shared_calibration": "A sample comparator might cut setup time."}}))
    packet_path.chmod(0o600)
    current = {"cycle": manifest.cycle_id}
    config_path = runtime.root / "active.json"
    bind_cycle_context(config_path, {**json.loads(config_path.read_text()), "private_context_file": packet_path.name},
                       runtime.state, current)
    admitted = admitted.model_copy(update={"private_context": Pin.model_validate(current["private_context"])})
    native = WorkflowState("opportunity", admitted.state())
    state = native.values
    workflow = runtime.workflow_id(admitted)
    ctx = ActivityContext(admitted.context, workflow, "fixture-run", "scout")
    source, capability = (r.id for r in packet.rows[:2])
    test = {"lead_id": source, "supporting_lead_ids": [capability],
            "hypothesis": "Fictional Lantern Lab could sell recurring prism inspections.",
            "missing_evidence": "Whether a remote worker can execute the inspection.",
            "free_test": "Compare supported operations with the lab's public sample. ".ljust(258, "x"),
            "stop_rule": "Defer until an operator can reproduce the sample."}
    design = {"beneficiary": "Glass inspectors need recurring defect counts.",
              "constraint": "A fictional builder has a working checker and cannot finance a hosting trial.",
              "exchange": "The builder would maintain the checker. A host might lend a test slot for usage reports.",
              "demand_path": "Paid recurring inspections could generate worker jobs if the adapter works.",
              "integration": "integration_needed", "basis": "The two selected leads describe a need and a checker.",
              "owner_premise": "The owner believes shared calibration can lower setup cost; unverified.",
              "conjecture": "Reliable counts could retain inspectors.", "continuity": "Renewals would pay for service.",
              "cost_and_risk": "Hosting time, support hours and failed calibration. No offers confirmed.",
              "test_owner": "Proposed integration reviewer", "test_resources": "Public sample and documentation.",
              "checkpoint": "Review the compatibility table after a first desktop pass."}
    def idea(name, body=test):
        return {"idea": {"id": name, "version": "1", "sha256": digest(name)}, "world_digest": state["world_digest"],
                "evidence": [], "research_test": body, "design": design}
    ideas = [idea("prism-inspection"), idea("mirror-inspection"),
             idea("prism-school", {**test, "hypothesis": "A school might need one demonstration."}),
             idea("copper-inspection", {**test, "hypothesis": "Does copper inspection use this worker?"}),
             idea("invalid-anchor", {**test, "supporting_lead_ids": [packet.rows[23].id]}),
             {**idea("bad-prose"), "research_test": {**test, "free_test": ""}}]
    variants = [idea("prism-assay", {**test, "hypothesis": hypothesis}) for hypothesis in (
        "Clinics could renew spectral checks each month.", "Makers could pool requests for cheaper batch runs.")]
    ideas.extend([*variants, variants[0]])
    variant_ids = set()
    decisions = {"prism-inspection": {"disposition": "retained", "reason": "Tests the missing worker adapter."},
                 "prism-school": {"disposition": "deferred", "reason": "One demonstration gives no renewal signal."},
                 "copper-inspection": {"disposition": "excluded", "reason": "The cited checker only measures glass."},
                 "mirror-inspection": {"disposition": "merged", "reason": "Same buyer, output and test.",
                                       "merge_into": "prism-inspection"}}

    def invoke(call, route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        assert req["private_context_as_data"]["owner_premises"]["shared_calibration"]
        assert req["owner_item_feedback_as_data"][0]["note"] == previous_comment
        if call.role in SCOUT_ROLES:
            assert "design" in req["reply_schema"]["$defs"]["ScoutIdea"]["required"]
            assert "at most one" not in req["output_instruction"]
            return ModelReply(output={"ideas": ideas}, usage=usage_for(call, route, (100, 30)))
        assert req["reply_schema"]["required"] == ["decisions"]
        variant_ids.update(row["idea"]["id"] for row in req["ideas"] if row["idea"]["id"].startswith("prism-assay"))
        assert len(variant_ids) == 2, "Both different scout proposals need independently selectable IDs"
        for key in variant_ids:
            decisions[key] = {"disposition": "retained", "reason": "A different buyer or service arrangement."}
        return ModelReply(output={"decisions": decisions}, usage=usage_for(call, route, (80, 20)))

    monkeypatch.setattr(runtime.ledger.adapter, "invoke_route", invoke)
    port = LivePrompts(runtime.ledger.scoped("fictional-field-lab"), admitted, runtime.content)
    previous_comment = "Prioritize recurring inspection requests over one-off demos."
    with closing(runtime.journal.connect()) as db, db:
        runtime.truth.remember_items(db, "field-lab-scope", "earlier-fixture", "opportunity",
                                     [{"kind": "item", "key": "prism", "item_id": "prism", "selected": True, "note": previous_comment}])
        runtime.truth.freeze(db, workflow, "field-lab-scope", None)
    steps = runtime.workload(admitted, workflow).steps
    native.apply(steps[SCOUT_ROLES[0]](state, ctx))
    assert {r.idea.id for r in state["scout_ideas"]} == set(decisions) | {"prism-assay"}
    native.apply(steps["synthesis_editor"](state, ctx))
    native.apply(steps["triage"](state, ctx))
    audit = state["draft_body"]["candidate_decisions"]
    assert len(audit) == len(ideas)
    variant_rows = [row for row in audit if row.get("submitted_id") == "prism-assay"]
    assert {r["candidate_id"] for r in variant_rows} == variant_ids
    assert sorted(r["disposition"] for r in variant_rows) == ["merged", "retained", "retained"]
    rows = {row["candidate_id"]: row for row in audit if row["candidate_id"] not in variant_ids}
    assert {k: v["disposition"] for k,v in rows.items()} == {
        "prism-school":"deferred", "copper-inspection":"excluded", "prism-inspection":"retained", "mirror-inspection":"merged", "invalid-anchor":"excluded", "bad-prose":"excluded"}
    assert "free_test" in rows["bad-prose"]["reason"] and "selected" in rows["invalid-anchor"]["reason"]
    assert rows["mirror-inspection"]["reason"] == decisions["mirror-inspection"]["reason"]
    assert rows["mirror-inspection"]["merge_into"] == "prism-inspection"
    assert state["triage_routes"] == dict.fromkeys(variant_ids | {"prism-inspection"}, "needs_research")
    item = review_items(runtime.content, admitted, state)["prism-inspection"]
    assert design["constraint"] in item.description and packet.rows[1].source in item.source
    config_path = runtime.root / "active.json"
    key = admit(runtime.root, json.loads(config_path.read_text()), {}, admitted)
    runtime.admissions[key] = admitted
    config = json.loads(config_path.read_text())
    config["admissions"].append(key)
    config_path.write_text(json.dumps(config))
    state["reviewer_result"] = ReviewerResult(outcome=ReviewerOutcome.PASS, findings=())
    state.update(steps["prepare_review"](state, ctx))
    subject = admitted.edition.edition.model_copy(update={"id": "opportunities", "sha256": digest(state["draft_body"])})
    pending = {"workflow": workflow, "admission": key, "run": ctx.workflow_run_id, "subject": subject.model_dump(),
               **state["interrupt_payload"].model_dump(mode="json")}
    book = PendingReview(config_path, runtime, pending, "test-issuer", "test-public-key", (), artifact_click=True)
    book.state, book.items = state, review_items(runtime.content, admitted, state)
    book.subject = subject

    async def fixture_signature(decision, candidate, output):
        unsigned, _ = unsigned_review(config_path, pending, "test-issuer", "test-public-key", decision,
                                      candidate=candidate, approved_output=output)
        signature = base64.urlsafe_b64encode(authority[1].sign(signed_message(unsigned))).decode().rstrip("=")
        signed = unsigned.model_copy(update={"signature": signature})
        response = {"decision": decision, "envelope": signed.model_dump_json(by_alias=True)}
        with closing(runtime.journal.connect()) as db, db:
            token = runtime.journal.current.set(db)
            try:
                answer = steps["final_review"](state, replace(ctx, response=response))
                native.apply(answer)
                assert state["decision"] == "change"
                state.update(steps[FINAL_REVIEW_TARGETS[state["decision"]]](state))
            finally:
                runtime.journal.current.reset(token)
    book.record = fixture_signature
    with serve(book) as client:
        html = client.get("").raise_for_status().text
        assert "All generated candidates and selection reasons" in html and "Awaiting your decision" in html
        assert 'value="pending" selected' in html and html.count('name="keep-') == 3
        assert design["constraint"] in html and decisions["mirror-inspection"]["reason"] in html
        assert decisions["copper-inspection"]["reason"] in html and decisions["prism-school"]["reason"] in html
        assert f'href="{packet.rows[1].source}"' in html
    path = RunReports(runtime.state / "reports").write("fictional-field-lab", "fixture workflow", "opportunity",
                                                      "awaiting_review", stage_snapshot("opportunity", state, runtime.content))
    report = (path / "report.html").read_text()
    assert decisions["prism-school"]["reason"] in report and design["constraint"] in report
    with pytest.raises(ValueError, match="without a signed approval"):
        plan(runtime.content, admitted, state, {})
    for chosen in variant_ids:
        _, _, narrowed, _ = selection(runtime.content, admitted, state, ItemReview(subject=subject,
            choices={key: Choice(selected=key == chosen) for key in book.items}))
        assert [r.idea.id for r in narrowed["shortlist"]] == [chosen]
    with serve(book) as client:
        form = {"action": "advance", "draft": subject.sha256}
        form.update({f"keep-{n}": "yes" if key in variant_ids else "no" for n, key in enumerate(book.items)})
        form.update({f"note-{n}": "" for n in range(len(book.items))})
        confirmation = client.post("submit", data=form)
        assert confirmation.status_code == 200 and "Decision recorded" in confirmation.text, confirmation.text
    assert {r.idea.id for r in state["shortlist"]} == variant_ids
    plan_input = plan(runtime.content, admitted, state, {})
    writer = PlanWriter(runtime.content, plan_input.rights, lambda cycle, incoming: plan_input.source.completed())
    draft = writer(plan_input.state(), context=plan_input.context, model_port=port)["draft"]
    assert {gap.candidate.id for gap in draft.research} == variant_ids and not draft.ideas
    assert {gap.requested_scope for gap in draft.research} == {r["research_test"]["hypothesis"] for r in variants}
    assert draft.research[0].knowledge_request == test["free_test"]
    visible = plan_details(draft).split("<details>", 1)[0]
    assert design["test_owner"] in visible and design["checkpoint"] in visible
