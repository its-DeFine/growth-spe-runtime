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


@pytest.mark.parametrize("case", ["soft_input", "measured_output", "over_hard", "unknown", "denied"])
def test_native_bounded_supervisor_resumes_only_the_blocked_model_step(knowledge_review, case):
    import asyncio
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from conftest import TEMPORAL
    from support import local_server

    from spe_runtime.v2.edition_budget import enroll_supervisor
    from spe_runtime.v2.native_worker import make_worker
    from spe_runtime.v2.provider_routing import ModelRouting, RoutedAdapter

    if not TEMPORAL.is_file():
        pytest.skip("The local Temporal server is required")
    initial, knowledge_manifest, record = knowledge_review
    manifest = opportunity(initial.content, knowledge_manifest, record(None), {})
    cycle = knowledge_manifest.cycle_id
    current = {"cycle": cycle, "started": knowledge_manifest.context.cutoff.isoformat()}
    path = initial.root / "active.json"
    config = json.loads(path.read_bytes())
    key = admit(initial.root, config, current, knowledge_manifest)
    editor_key = admit(initial.root, config, current, manifest)
    approved_case = case in {"soft_input", "measured_output"}
    proposed_case = approved_case or case == "denied"
    sent_case = approved_case or case == "unknown"
    normal_bytes = 100 if case in {"soft_input", "over_hard", "denied"} else 16000
    hard_tokens = 101 if case == "over_hard" else 16384
    route = {"transport": "codex", "model": "fixture-model", "max_input_bytes": normal_bytes,
             "max_input_tokens": hard_tokens, "max_output_tokens": 64}
    routing = ModelRouting(providers={"fixture": route}, shared_provider="fixture", roles={
        role: {"primary": "fixture"} for role in ("desk_analyst", "reviewer", *SCOUT_ROLES, "synthesis_editor",
                                                  "challenger", "plan_writer")})
    config.update(admissions=[key, editor_key], models=routing.model_dump(mode="json"),
                  budget={"stage_tokens": 40000, "edition_tokens": 40000, "monthly_tokens": 80000})
    path.write_text(json.dumps(config))
    sent = []

    class Offline(RoutedAdapter):
        def invoke_route(self, call, route, prompt):
            assert call.role == "synthesis_editor" and len(prompt.encode()) <= hard_tokens
            if case == "soft_input":
                assert len(prompt.encode()) > normal_bytes
            sent.append((call.call_id, len(prompt.encode())))
            if case == "unknown":
                raise RuntimeError("Fixture provider did not return a completion")
            counts = (17, 73 if case == "measured_output" else 3)
            return ModelReply(output={"idea_ids": []}, usage=usage_for(call, route, counts))

    def runtime():
        app = Runtime(path, adapter=Offline(routing, enabled=True))
        workload = app.workload

        def bound(admission, workflow_id):
            graph = workload(admission, workflow_id)
            if admission.kind == "opportunity":
                # Previous independent scout work is settled; drive the real synthesis editor.
                graph = replace(graph, steps={**graph.steps, **{role: lambda state: {} for role in SCOUT_ROLES}})
            return graph

        app.workload = bound
        return app

    async def run():
        app = runtime()
        # Bind the already signed Knowledge input before publishing the active Opportunity configuration.
        await app.start(SimpleNamespace(start_workflow=AsyncMock()), key)
        async with local_server(initial.root) as env:
            handle = await app.start(env.client, editor_key)
            enroll_supervisor(path, cycle)
            if case == "denied":
                # The current admission changed before the decision. Its standing authority no longer applies.
                current_path = app.state / "current.json"
                saved = json.loads(current_path.read_bytes())
                del saved["stages"]["opportunity"]
                current_path.write_text(json.dumps(saved))
            first = app.handler()
            if approved_case:
                approved = Event()
                decide = first.decide_model

                def lose_acknowledgment(*args):
                    result = decide(*args)
                    assert result["status"] == "approved"
                    approved.set()
                    raise RuntimeError("Fixture stopped after the durable decision")

                first.decide_model = lose_acknowledgment
                async with make_worker(env.client, app.config.server.task_queue, first):
                    assert await asyncio.to_thread(approved.wait, 8)
                assert len(sent) == int(case == "measured_output")
            second = runtime().handler()
            execute = second.execute
            lost_reply = []

            def restart_after_receipt(request, context):
                result = execute(request, context)
                if approved_case and request.step == "synthesis_editor" and sent and not lost_reply:
                    lost_reply.append(True)
                    raise RuntimeError("Fixture stopped after the measured provider reply")
                return result

            second.execute = restart_after_receipt
            async with make_worker(env.client, app.config.server.task_queue, second):
                await asyncio.wait_for(handle.result(), 15)
            history = await handle.fetch_history()
            scheduled = {e.event_id: e.activity_task_scheduled_event_attributes for e in history.events
                         if e.HasField("activity_task_scheduled_event_attributes")}
            names = [row.activity_type.name for row in scheduled.values()]
            assert all(names.count("opportunity." + role) == 1 for role in SCOUT_ROLES)
            assert names.count("spe.supervise-model-step.v1") == int(proposed_case)
            assert names.count("opportunity.synthesis_editor") == 1 + int(approved_case)
            with closing(app.ledger.connect()) as db:
                assert db.execute("SELECT count(*) FROM supervisor_decisions").fetchone() == (int(proposed_case),)
                assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (int(sent_case),)
                if case == "denied":
                    assert db.execute("SELECT status, reason FROM supervisor_decisions").fetchone() == (
                        "denied", "authority_mismatch")
                if case == "unknown":
                    assert db.execute("SELECT usage,reply FROM provider_calls").fetchone() == (None, None)
            if approved_case:
                supervisor = next(row for row in scheduled.values() if row.activity_type.name == "spe.supervise-model-step.v1")
                assert supervisor.start_to_close_timeout.seconds == 7320
                assert supervisor.schedule_to_close_timeout.seconds == 7470
                editor_ids = [row.activity_id for row in scheduled.values() if row.activity_type.name == "opportunity.synthesis_editor"]
                assert editor_ids[1] == editor_ids[0] + "/supervised-resume"
                retries = {scheduled[a.scheduled_event_id].activity_id: a.attempt for e in history.events
                           if e.HasField("activity_task_started_event_attributes") for a in [e.activity_task_started_event_attributes]}
                assert retries[editor_ids[0] + "/supervisor"] == retries[editor_ids[1]] == 2
                decision = next(a for e in history.events if e.HasField("activity_task_completed_event_attributes")
                                for a in [e.activity_task_completed_event_attributes]
                                if scheduled[a.scheduled_event_id].activity_type.name == "spe.supervise-model-step.v1")
                proof, = await env.client.data_converter.decode(decision.result.payloads)
                assert (proof["status"], proof["kind"], proof["reserved_tokens"]) == (
                    "approved", case, hard_tokens + 64)
                if case == "soft_input":
                    assert (proof["soft_bytes"], proof["input_bytes"]) == (normal_bytes, sent[0][1])
                else:
                    assert (proof["measured_input"], proof["measured_output"]) == (17, 73)

    asyncio.run(run())
    assert len(sent) == int(sent_case)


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
            assert "routed paid units" in req["output_instruction"]
            assert "cost per accepted result" in req["output_instruction"]
            return ModelReply(output={"ideas": ideas}, usage=usage_for(call, route, (100, 30)))
        assert req["reply_schema"]["required"] == ["decisions"]
        assert "strength of payment evidence" in req["output_instruction"]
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


def test_large_opportunity_reviewer_preserves_the_exact_draft_at_the_hard_bound(knowledge_review, monkeypatch):
    from copy import deepcopy
    from test_report_deltas import fictional_design

    runtime, manifest, record = knowledge_review
    admission = opportunity(runtime.content, manifest, record(research()), {})
    candidates = []
    for n in range(9):
        design = deepcopy(fictional_design())
        for key in ("beneficiary", "constraint", "exchange", "demand_path", "continuity", "test_resources"):
            design[key] = (f"Compare measurements for the fictional prism {n}. " * 14).strip()
        candidates.append({"idea": {"id": f"prism-{n}", "version": "1", "sha256": digest(n)},
                           "world_digest": admission.bundle.world.edition.sha256, "design": design,
                           "evidence": [admission.edition.charter_ref.model_dump(mode="json")]})
    body = {"candidates": candidates,
            "candidate_decisions": [{"origin": f"scout/{n}", "candidate": deepcopy(c), "reason": "A private test."}
                                    for n, c in enumerate(candidates)],
            "gaps": [{"candidate": c["idea"], "design": deepcopy(c["design"]), "status": "open",
                      "additional_evidence": ["Keep every future field."]} for c in candidates]}
    # Similar future records are not exact duplicates. Their extra content must stay in the packet.
    body["candidate_decisions"][0]["candidate"]["unmatched"] = "Unverified offer."
    body["gaps"][1]["design"]["unmatched"] = "An additional constraint."
    body["candidates"][2]["unknown_scalar"] = True
    body["candidate_decisions"][2]["candidate"]["unknown_scalar"] = 1
    body["unrecognized_section"] = {"unknown": 17}
    original = deepcopy(body)
    request = {"draft": body, "artifact_digest": digest(body), "evidence_refs": []}
    captured = []

    def capture(call, route, prompt):
        captured.append(json.loads(prompt.split("\n", 1)[1]))
        return ModelReply(output={"outcome": "pass", "findings": []}, usage=usage_for(call, route, (20, 5)))

    ledger = runtime.ledger
    monkeypatch.setattr(ledger.adapter, "invoke_route", capture)
    route = ledger.adapter.routing.route("reviewer", "primary")

    def dispatch(hard, scope):
        routing = ledger.adapter.routing
        candidate = route.model_copy(update={"max_input_bytes": hard, "max_input_tokens": hard})
        monkeypatch.setattr(ledger.adapter, "routing", routing.model_copy(
            update={"providers": {routing.shared_provider: candidate}}))
        return LivePrompts(ledger.scoped(scope), admission, runtime.content).call("reviewer", request, call_id="review")

    dispatch(250_000, "unpacked")
    canonical = captured.pop()
    size = len(prompt_for(canonical).encode())
    assert canonical["draft"] == original
    dispatch(size, "exact-bound")
    assert captured.pop() == canonical
    dispatch(size - 1, "above-bound")
    packed = captured.pop()
    assert len(prompt_for(packed).encode()) < size - 1
    restored = deepcopy(packed["draft"])
    for location, target in packed["draft_references"].items():
        target_value = restored
        for component in target.lstrip("/").split("/"):
            target_value = target_value[int(component)] if isinstance(target_value, list) else target_value[component]
        section, index, field = location.lstrip("/").split("/")
        assert field not in restored[section][int(index)]
        restored[section][int(index)][field] = deepcopy(target_value)
    assert restored == body == original and digest(restored) == packed["artifact_digest"]
    assert packed["draft"]["candidate_decisions"][0]["candidate"]["unmatched"] == "Unverified offer."
    assert type(packed["draft"]["candidate_decisions"][2]["candidate"]["unknown_scalar"]) is int
    assert packed["draft"]["gaps"][1]["design"]["unmatched"] == "An additional constraint."
    assert {k: v for k, v in packed.items() if k not in ("draft", "draft_references", "draft_reference_instruction")} == {
        k: v for k, v in canonical.items() if k != "draft"}
    with pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        dispatch(1000, "still-too-large")
    assert not captured


@pytest.mark.parametrize(
    "votes",
    [
        (True, False, None),
        (False, True, False),
        (True, True, True),
        (False, False, False),
        (None, False, None),
        (None, None, None),
        None,
        "wrong-output",
    ],
)
def test_signed_plan_items_reach_only_their_selected_private_output(knowledge_gate, authority, votes):
    from decimal import Decimal

    from spe_runtime.v2.contracts import Gap
    from spe_runtime.v2.interfaces import PlanArtifact, PlanDraft, PlanIdea, ReviewerInput
    from spe_runtime.v2.live_cycle import completed_plan_outcome
    from spe_runtime.v2.native_state import encode
    from spe_runtime.v2.native_worker import ActivityWorker
    from spe_runtime.v2.native_workflow import StepInput
    from spe_runtime.v2.qualified_worker import PlanAdmission, PlanSource
    from spe_runtime.v2.run_report import stage_snapshot
    from spe_runtime.v2.standalone_loop import PlanNotApproved, ReviewedPlans, record_plan_approval

    app, knowledge, values, _, _ = knowledge_gate
    now, signer, _ = authority
    edition = values["artifact"].pin
    source = PlanSource(
        cycle_id=knowledge.cycle_id,
        input_digest=edition.sha256,
        edition=edition,
        charter_ref=edition,
        ideas={},
        criteria={},
        cases=(),
        case_bodies={},
        gaps=(),
        recommendation_evidence={},
    )
    manifest = PlanAdmission(
        kind="plan",
        context=knowledge.context,
        policy=knowledge.policy,
        rights=knowledge.rights,
        rubric=knowledge.rubric,
        source=source,
        cycle_id=knowledge.cycle_id,
    )
    ref = edition.model_copy(update={"id": "prototype"})
    idea = PlanIdea(
        idea=ref,
        goal_id="learn",
        reasons=(ref,),
        against_reasons=(),
        cost=Decimal(0),
        budget=Decimal(7),
        currency="USD",
        owner="team",
        stop_rule="Stop after one check",
        actions=(
            dict(
                order=1,
                action="Read the specification",
                evidence_refs=(ref,),
                measure="pages",
                target=Decimal(1),
                due_at=now,
            ),
            dict(
                order=2,
                action="Compare the finding",
                evidence_refs=(ref,),
                measure="comparisons",
                target=Decimal(1),
                due_at=now,
            ),
        ),
    )

    def question(name):
        return Gap(
            schema="spe.gap.v1",
            pin=ref.model_copy(update={"sha256": digest(name)}),
            candidate=ref,
            edition=edition,
            affected_claim=ref,
            discriminator="evidence",
            requested_scope=name,
            knowledge_request="Read the records for " + name,
            assigned_desks=["world"],
            answer=None,
            review=None,
            status="open",
            resume_condition="A cited finding",
            revisit_trigger="End after review",
            expires=now,
        )

    gaps = (question("metals"), question("ceramics"))
    draft = PlanDraft(
        schema="spe.plan.v1",
        dated_at=now,
        world_digest=edition.sha256,
        goal_id="learn",
        unknown_slots=2,
        ideas=(idea,),
        decision_line=({"idea_id": "prototype"},),
        research=gaps,
        rejected_count=0,
        rejection_reasons=(),
        limits=("No outreach",),
        operator_fact_refs=(ref,),
    )
    original = app.content.put("plan", draft)
    artifact = PlanArtifact.model_validate(
        {
            **values["artifact"].model_dump(by_alias=True),
            "kind": "plan",
            "pin": original,
            "output": values["artifact"].output.model_copy(
                update={"pin": original, "private_path": original.sha256}
            ),
        },
        strict=False,
    )
    state = {
        **manifest.state(),
        "draft": draft,
        "artifact": artifact,
        "research": gaps,
        "review_input": ReviewerInput(
            artifact_digest=original.sha256, rubric_ref=knowledge.rubric, evidence_refs=(ref,)
        ),
        "reviewer_result": ReviewerResult(outcome=ReviewerOutcome.PASS, findings=()),
    }
    config_path = app.root / "active.json"
    config = json.loads(config_path.read_bytes())
    key = admit(app.root, config, {}, manifest)
    config_path.write_text(json.dumps({**config, "admissions": [key]}))
    wf = app.workflow_id(manifest)
    ctx = ActivityContext(manifest.context, wf, "fixture-plan-run", "final_review")
    graph = app.workload(manifest, wf)
    state.update(graph.steps["prepare_review"](state, ctx))
    pending = {
        "workflow": wf,
        "run": ctx.workflow_run_id,
        "admission": key,
        "subject": original.model_dump(),
        **state["interrupt_payload"].model_dump(mode="json"),
    }
    candidate = None
    wrong_output = votes == "wrong-output"
    if wrong_output:
        votes = (True, False, False)
    if votes is None:  # A whole-plan receipt from before item voting still resolves.
        decision, output = "approve", original
    else:
        items = review_items(app.content, manifest, state)
        assert len(items) == 3 and len(set(items)) == 3
        choices = {
            ident: Choice(selected=vote, comment=f"Note {i}")
            for i, (ident, vote) in enumerate(zip(items, votes, strict=True))
        }
        ballot = ItemReview(subject=original, choices=choices)
        if all(vote is None for vote in votes):
            with pytest.raises(ValueError, match="Choose Yes or No"):
                selection(app.content, manifest, state, ballot)
            return
        decision, output, _, _ = selection(app.content, manifest, state, ballot)
        candidate = app.content.put(REVIEW_PIN, ballot)
    if wrong_output:
        output = output.model_copy(update={"sha256": digest("unrelated-draft")})
    unsigned, _ = unsigned_review(
        config_path,
        pending,
        "test-issuer",
        "test-public-key",
        decision,
        candidate=candidate,
        approved_output=output,
    )
    sig = base64.urlsafe_b64encode(signer.sign(signed_message(unsigned))).decode().rstrip("=")
    signed = unsigned.model_copy(update={"signature": sig})
    response = {"decision": decision, "envelope": signed.model_dump_json(by_alias=True)}
    native = ActivityWorker(app.journal, {key: graph})

    def invoke(name, context):
        return native.execute(StepInput(key, "plan", name, encode(state), None), context)

    with closing(app.journal.connect()) as db, db:
        token = app.journal.current.set(db)
        try:
            state.update(invoke("final_review", replace(ctx, response=response)))
            if wrong_output:
                assert state["decision"] is None and state["refusals"][-1] == ("selection_mismatch",)
                assert not app.journal.receipt_ledger(wf + "/review").records()
                assert state["artifact"].pin == original and state["draft"] == draft
                return
            assert state["decision"] == decision
            state.update(invoke(FINAL_REVIEW_TARGETS[state["decision"]], ctx))
        finally:
            app.journal.current.reset(token)
        saved = [json.loads(row[0]) for row in db.execute("SELECT body FROM review_history WHERE stage='plan'")]
    assert app.content.get(original, PlanDraft) == draft
    if votes:
        assert {r["item_id"]: (r["selected"], r["note"]) for r in saved} == {
            k: (v.selected, v.comment) for k, v in choices.items()
        }
    report = stage_snapshot("plan", state, app.content)
    if votes:
        assert {r["item_id"]: (r["selected"], r["note"]) for r in report["plan_choices"]} == {
            k: (v.selected, v.comment) for k, v in choices.items()
        }
    if votes and not any(votes):
        assert decision == "reject" and output is state["approved_digest"] is state["owner_plan"] is None
        assert state["draft"] is None and not report["plans"] and not report["gaps"]
        with pytest.raises(PlanNotApproved):
            record_plan_approval(app.content, state)
        return
    assert (
        output == state["artifact"].pin
        and output.sha256 == state["approved_digest"] == state["owner_plan"].payload_sha256
    )
    approved = app.content.get(output, PlanDraft)
    assert approved == state["draft"] and approved.research == state["research"]
    plan_approval = record_plan_approval(app.content, state)
    lookup = ReviewedPlans(
        app.content, lambda: (plan_approval,), app.journal.receipt_ledger(wf + "/review").records
    )
    assert lookup(output.sha256) == approved
    keep = votes or (True, True, True)
    assert approved.ideas == ((idea,) if keep[0] else ())
    assert approved.research == tuple(g for g, selected in zip(gaps, keep[1:], strict=True) if selected)
    assert len(approved.decision_line) == len(approved.ideas) == len(report["plans"])
    assert approved.limits == draft.limits and approved.operator_fact_refs == draft.operator_fact_refs
    upstream = {stage: {"phase": "completed", "decision": "approve"} for stage in ("knowledge", "opportunity")}
    assert completed_plan_outcome(state, {**upstream, "plan": {"phase": "completed", **report}}) == (
        "approved" if approved.ideas else "approved research plan"
    )
    if output != original:
        assert decision == "change" and state["artifact"].supersedes == original
        with pytest.raises(PlanNotApproved):
            lookup(original.sha256)
