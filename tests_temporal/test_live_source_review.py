"""The unsigned source review and the signed Knowledge intake share one immutable decision."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from test_qualified_worker import authority  # noqa: F401

from spe_runtime.contracts import SourcePolicy, digest
from spe_runtime.public_sources import ENDPOINTS, PublicCollector, saved_snapshots
from spe_runtime.store import Store
from spe_runtime.v2 import live_cycle
from spe_runtime.v2.live_inputs import knowledge, knowledge_context
from spe_runtime.v2.live_prompts import LivePrompts
from spe_runtime.v2.provider_ledger import ProviderLedger
from spe_runtime.v2.provider_routing import RoutedAdapter
from spe_runtime.v2.qualified_worker import edition_content, private_dir
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.runtime_config import RuntimeConfig
from spe_runtime.v2.source_selection import source_candidates
from spe_runtime.v2.truth_loop import scope_of


def saved_public_intake(state, cycle, when, *, archived_index=False, policy_revision="fixture"):
    def upstream(req):
        url = str(req.url)
        if url == ENDPOINTS["docs"]:
            return httpx.Response(200, text="Gateway DOCS-SKIPPED-MARKER.")
        if url == ENDPOINTS["forum"]:
            topics = [{"id": 1, "title": "A title to provide context"}]
            if archived_index:
                topics.append({"id": 3386, "title": "Demand Growth preproposal"})
            body = {"topic_list": {"topics": topics}}
        elif url == ENDPOINTS["releases"]:
            body = [{"id": 1, "html_url": "https://example.org/release/1", "tag_name": "v1", "prerelease": False,
                     "body": "The release added support for workload A.", "published_at": when}]
        elif url == ENDPOINTS["chain"]:
            method = json.loads(req.content)["method"]
            body = {"id": 1, "result": "0xa4b1" if method == "eth_chainId" else {
                "number": "0x12", "hash": "0123", "timestamp": "0x1234"}}
        else:
            topic = int(url.rsplit("/", 1)[1].removesuffix(".json"))
            body = {"id": topic, "title": "Long discussion", "post_stream": {"posts": [
                {"id": topic, "post_number": 1, "updated_at": when, "cooked": "<p>Background. " + "x" * 1000 + "</p>"}
            ]}}
        return httpx.Response(200, json=body)

    policies = {s: SourcePolicy(s, policy_revision, "research", True, expires_at="2099-01-01T00:00:00Z")
                for s in ENDPOINTS}
    store = Store(state / "public-sources.db")
    with closing(store.db), httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        collector = PublicCollector(store, policies, client)
        for source in ENDPOINTS:
            collector.collect(cycle, source, when)


def test_unsigned_review_before_signer_and_retry_share_native_knowledge_scope(tmp_path, monkeypatch):
    state = private_dir(tmp_path / "state")
    template = tmp_path / "runtime.json"
    template.write_bytes((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    now = datetime.now(UTC)
    cycle = "existing-research-cycle"
    current = {"cycle": cycle, "started": now.isoformat()}  # Historical intake predates catalog pinning.
    live_cycle.save(state / "current.json", current)
    saved_public_intake(state, cycle, now.isoformat())
    snapshots = saved_snapshots(state, cycle)
    book = Notebook(state, scope_of("default", knowledge_context(cycle, now)))
    book.save_note(0, scope="livepeer", text="PRIVATE-NOTE-NEVER-SHARED")
    book.save_note(1, scope="livepeer", text="Did the release support workload A?", mode="hypothesis")
    rating = {"scope": "market", "cycle": "prior", "item_kind": "source", "item_key": "releases/1",
              "subject": "Release", "decision": "use", "rating": "good_choice", "reason": "PREFER-WORKLOAD-EVIDENCE"}
    book.save_coaching(2, **rating, share=True)
    book.save_coaching(3, **{**rating, "item_key": "internal", "reason": "PRIVATE-RATING"})
    book.save_coaching(4, **{**rating, "item_kind": "claim", "item_key": "claim-one", "rating": "low_value",
                             "reason": "Distinguish launches from measured adoption."}, share=True)
    historic = {name: json.dumps({"cycle": cycle, "comment": "PRIVATE-OLD-REVIEW"}).encode() for name in (
        "claim-review-draft.json", "claim-review-desk-results.json")}
    for name, raw in historic.items():
        (state / name).write_bytes(raw)
    prompts = []

    def local_transport(route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        assert "PRIVATE-" not in prompt
        prompts.append(req)
        if req["task"] == "select_public_sources":
            assert rating["reason"] in [r["reason"] for r in req["owner_coaching_as_data"]]
            choices = {"releases": "use", "docs": "skip"}
            body = {"rows": [[r["index"], choices.get(r["source"], "context"),
                              "world_technology" if r["source"] == "releases" else "livepeer",
                              "Weigh this source against evidence of workload adoption."]
                             for r in req["candidates_as_data"]]}
        else:
            assert req["task"] == "check_research_hypothesis"
            cite = next(r for r in req["source_excerpts_as_data"] if "support for workload A" in r["excerpt"])
            body = {"status": "supported", "reason": "The version added support, adoption remains unknown.",
                    "evidence": [{**{k: cite[k] for k in ("citation_id", "url")},
                                  "quote": "The release added support for workload A."}]}
        return json.dumps(body), (100, 50)

    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(local_transport))
    monkeypatch.setattr(live_cycle, "collect", lambda *_: pytest.fail("Recollected a saved intake"))
    original_save = live_cycle.save
    sidecar = state / "source-selection.json"

    def interrupted_save(path, data):
        if path == sidecar:
            raise OSError("interrupted before local display")
        return original_save(path, data)

    monkeypatch.setattr(live_cycle, "save", interrupted_save)
    with pytest.raises(OSError, match="interrupted before local display"):
        asyncio.run(live_cycle.run_cycle(template, select_sources_only=True))
    assert len(prompts) == 2 and not sidecar.exists()
    book.save_note(5, scope="market", text="A new question for the next cycle.", mode="hypothesis")
    monkeypatch.setattr(live_cycle, "save", original_save)
    asyncio.run(live_cycle.run_cycle(template, select_sources_only=True))
    selection = json.loads(sidecar.read_bytes())
    assert len(selection["rows"]) == 7
    assert [(r["status"], r["text"]) for r in selection["checks"]] == [
        ("supported", "Did the release support workload A?")
    ]
    assert len(prompts) == 2
    manifest = knowledge(state, cycle, snapshots, (), selection=selection)
    assert manifest.source_selection.sha256 == digest(selection)
    assert [fact.slot for fact in manifest.source_facts] == ["livepeer.network.protocol_version"]
    assert len(manifest.batches) == 7
    for name, expected in historic.items():
        assert (state / name).read_bytes() == expected

    class Capture:
        def call(self, role, request, **kwargs):
            return request

    boundary = LivePrompts(Capture(), manifest, edition_content(state))
    for desk in ["world_technology", "market_competitor", "livepeer"]:
        req = boundary.call("desk_analyst", {"desk": desk, "intake": []})
        assert "DOCS-SKIPPED-MARKER" not in json.dumps(req)
        assert "Did the release support" not in json.dumps(req)
        rows = req["source_excerpts_as_data"]
        assert all(r["desk"] == desk and r["decision"] != "skip" for r in rows)
        if desk == "livepeer":
            assert "claim_coaching_as_data" not in req
        else:
            assert [r["reason"] for r in req["claim_coaching_as_data"]] == ["Distinguish launches from measured adoption."]
        if desk == "world_technology":
            assert [r["source"] for r in rows] == ["releases"]
            assert req["observations_as_data"][0]["fact_id"] == manifest.source_facts[0].fact_id
        elif desk == "market_competitor":
            assert rows == [] and req["observations_as_data"] == []
        else:
            assert len(rows) == 5 and all(len(r["excerpt"]) <= 500 for r in rows)
            assert req["observations_as_data"] == []
    config = json.loads(template.read_bytes())
    live_cycle.admit(template.parent, config, current, manifest)
    sidecar.unlink()  # The private review can be restored from its exact admitted pin.
    asyncio.run(live_cycle.run_cycle(template, select_sources_only=True))
    assert json.loads(sidecar.read_bytes()) == selection and len(prompts) == 2
    with closing(sqlite3.connect(state / "provider-ledger.db")) as db:
        charges = db.execute("SELECT scope,usage FROM provider_calls").fetchall()
    assert len(charges) == 2 and all(row[0] == live_cycle.workflow_identity(
        config["server"]["namespace"], "knowledge", manifest.context) for row in charges)


def test_use_for_archived_preproposal_stays_background_and_raw_model_reply_is_retained(tmp_path, monkeypatch):
    state = private_dir(tmp_path / "state")
    cycle = "archived-proposal"
    saved_public_intake(state, cycle, datetime.now(UTC).isoformat(), archived_index=True)
    snapshots = saved_snapshots(state, cycle)
    candidates = source_candidates(snapshots)
    rows = [{**{k: r[k] for k in ("citation_id", "source", "record_id", "url", "title")},
             "reason": "This model chose the record.", "desk": "livepeer" if r["source"] == "chain" else "market_competitor",
             "decision": {"docs": "skip", "forum-yield": "context"}.get(r["source"], "use")} for r in candidates]
    selection = {"cycle": cycle, "purpose": "Know where to focus research.", "rows": rows}
    manifest = knowledge(state, cycle, snapshots, (), selection=selection)
    content = edition_content(state)
    assert json.loads(content.read(manifest.source_selection)) == selection
    historical = [r for r in rows if r["source"] == "forum-demand" or r["url"].endswith("/3386")]
    assert len(historical) == 2 and all(r["decision"] == "use" for r in historical)
    by_source = {r["source"]: r for r in rows}
    sources = [historical[0]["citation_id"], historical[1]["url"], by_source["docs"]["url"],
               by_source["forum-yield"]["citation_id"], by_source["chain"]["citation_id"],
               by_source["releases"]["url"] + " " + historical[0]["url"], "signed operator statement"]
    captured = []

    def raw_desk_reply(route, prompt):
        payload = json.loads(prompt.split("\n", 1)[1])
        captured.append(payload)
        return json.dumps({"result": {"desk": "market_competitor", "fact_ids": [],
                           "coverage": {"scope": "public sources", "status": "partial", "missing": []},
                           "proposals": [{"statement": "Proposed finding.", "source": s} for s in sources]},
                           "returns": []}), (100, 20)

    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(raw_desk_reply))
    config = RuntimeConfig.model_validate_json(
        (Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    ledger = ProviderLedger(state / "test-meter.db", RoutedAdapter(config.models, enabled=True), config.budget)
    model = LivePrompts(ledger.scoped("first-stage"), manifest, content)
    reply = model.call("desk_analyst", {"desk": "market_competitor", "intake": []}, call_id="market-desk")
    direct = {r["citation_id"]: r for r in captured[0]["source_excerpts_as_data"]}
    for r in historical:
        assert direct[r["citation_id"]]["decision"] == "context" and len(direct[r["citation_id"]]["excerpt"]) <= 500
    assert by_source["docs"]["citation_id"] not in direct
    assert [p["source"] for p in reply.output["result"]["proposals"]] == sources[-2:]
    with closing(ledger.connect()) as db:
        original = json.loads(db.execute("SELECT reply FROM provider_calls").fetchone()[0])
        assert [p["source"] for p in original["output"]["result"]["proposals"]] == sources
    assert [f.slot for f in manifest.source_facts] == ["livepeer.network.protocol_version"]


def test_discovered_passage_reaches_review_with_verified_citation_and_no_new_facts(tmp_path, monkeypatch):
    from base64 import b64encode
    from types import SimpleNamespace

    from test_public_search import transport as api_transport

    from spe_runtime.v2.public_search import read_discovery_lead
    from spe_runtime.v2.qualified_worker import load_admission
    from spe_runtime.v2.review_form import review_page

    cycle = "discovery-handoff"
    saved_public_intake(tmp_path, cycle, datetime.now(UTC).isoformat())
    snapshots = saved_snapshots(tmp_path, cycle)
    choices = [{**{k: r[k] for k in ("citation_id", "source", "record_id", "url", "title")},
                "reason": "Baseline source.", "desk": "livepeer", "decision": "context"}
               for r in source_candidates(snapshots)]
    selection = {"cycle": cycle, "purpose": "Does the tool measure failure?", "rows": choices}
    repo = "https://github.com/livepeer/stream-tester"
    url = repo + "/blob/master/README.md"
    gap = "Does a test tool establish that a customer experienced a failure?"
    # Native GitHub fields and the opening of the recorded livepeer/stream-tester README.
    excerpt = "# Stream tester"
    notice = "https://ted.europa.eu/en/notice/-/detail/397413-2025"
    description = ("Subtitulado automático en directo de programas informativos de los centros territoriales "
                   "que emiten en castellano.")

    def upstream(request):
        if str(request.url) == "https://api.ted.europa.eu/v3/notices/search":
            assert json.loads(request.content)["query"] == "publication-number = 397413-2025"
            # Fields of the buyer's published contract modification, June 19, 2025.
            row = {"publication-number": "397413-2025", "publication-date": "2025-06-19+02:00",
                   "notice-type": "can-modif", "links": {"html": {"ENG": notice}},
                   "buyer-name": {"spa": ["Dirección de Compras de la Corporación de Radio y Televisión Española S.A."]},
                   "contract-conclusion-date": ["2024-08-14"], "description-lot": {"spa": [description]}}
            return httpx.Response(200, json={"notices": [row], "totalNoticeCount": 1, "timedOut": False})
        assert str(request.url) == "https://api.github.com/repos/livepeer/stream-tester/readme"
        return httpx.Response(200, json={"type": "file", "encoding": "base64", "html_url": url,
                                         "content": b64encode(excerpt.encode()).decode()})

    api_transport(monkeypatch, upstream)
    read = {**read_discovery_lead({"url": repo}), "lead_url": repo, "title": "livepeer/stream-tester", "gap": gap}
    missed = read_discovery_lead({"url": "https://livepeer.com"})
    tender = read_discovery_lead({"url": notice})
    assert tender["status"] == "read" and description in tender["text"] and "can-modif" in tender["text"]
    admission = knowledge(tmp_path, cycle, snapshots, (), selection=selection, discovery_evidence=[read, missed, tender])
    key = live_cycle.admit(tmp_path, {"state_dir": "."}, {"cycle": cycle}, admission)
    read["text"] = "Later edited material."
    admission = load_admission(tmp_path, key)
    assert admission.source_facts == ()
    content = edition_content(tmp_path)
    config = RuntimeConfig.model_validate_json(
        (Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    adapter = RoutedAdapter(config.models, enabled=True)
    model = LivePrompts(ProviderLedger(tmp_path / "handoff.db", adapter, config.budget).scoped(cycle),
                        admission, content)
    captured = {}

    def transport(route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        desk = req.get("desk", "reviewer")
        captured[desk] = req
        if desk == "reviewer":
            return json.dumps({"outcome": "pass", "findings": []}), (40, 5)
        if desk == "livepeer":
            proposals = []
        else:
            row, = [r for r in req["source_excerpts_as_data"] if r["source"] == "github_readme"]
            assert row["url"] == url and row["excerpt"] == excerpt
            procurement, = [r for r in req["source_excerpts_as_data"] if r["source"] == "ted_notice"]
            assert procurement["url"] == notice and description in procurement["excerpt"]
            assert "without an award" in procurement["context"]
            assert missed["reason"] in json.dumps(req["discovery_gaps_as_data"])
            cite = row["citation_id"] + " " + url
            statement = 'The README names the tool “Stream tester”. Customer failures remain unmeasured.'
            proposals = [
                {"statement": statement, "source": cite},
                {"statement": 'The authors report “a thousand paying buyers”.', "source": cite},
                {"statement": statement, "source": row["citation_id"] + " https://invented.org"},
                {"statement": statement, "source": missed["url"]},
                {"statement": statement, "source": cite + " https://invented.org"},
            ]
        return json.dumps({"result": {"desk": desk, "fact_ids": [], "proposals": proposals,
                           "coverage": {"scope": "Evidence inspected", "status": "partial", "missing": []}},
                           "returns": []}), (60, 30)

    monkeypatch.setattr(adapter, "run_subscription", transport)
    for desk in ("livepeer", "market_competitor", "world_technology"):
        reply = model.call("desk_analyst", {"desk": desk, "intake": []}, call_id=desk)
        proposals = reply.output["result"]["proposals"]
        if desk == "livepeer":
            assert excerpt not in json.dumps(captured[desk]) and proposals == []
        else:
            assert len(proposals) == 1 and "Stream tester" in proposals[0]["statement"]
            assert proposals[0]["source"].endswith(" " + url)
    model.call("reviewer", {"draft": {}}, call_id="model-review")
    reviewed = [r for r in captured["reviewer"]["source_excerpts_as_data"] if r["source"] == "github_readme"]
    assert len(reviewed) == 1 and reviewed[0]["excerpt"] == excerpt and reviewed[0]["url"] == url
    book = SimpleNamespace(admission=admission, research=None, draft_fields={}, draft_notice="",
                           subject=admission.prior_edition, runtime=SimpleNamespace(content=content),
                           state={}, pending={"run": cycle}, items={}, artifact_click=False, config=Path("runtime.json"))
    html = review_page(book)
    assert excerpt in html and url in html and missed["reason"] in html and 'Later edited material' not in html
    assert notice in html and description in html and "2025-06-19" in html and "can-modif" in html
    frozen = tmp_path / "content" / admission.discovery_evidence.sha256
    frozen.write_bytes(frozen.read_bytes().replace(b"Stream tester", b"Stream solver"))
    with pytest.raises((ValueError, RuntimeError)):
        review_page(book)


def test_released_working_notes_reach_research_before_queries_and_source_choices(tmp_path, monkeypatch):
    """The same public intake yields different research after an owner releases a working note."""
    from spe_runtime.v2 import public_search
    from spe_runtime.v2.source_discovery import PUBLIC_RESEARCH_AVENUES

    state = private_dir(tmp_path / "state")
    template = tmp_path / "runtime.json"
    template.write_bytes((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    now = datetime.now(UTC)
    book = Notebook(state, scope_of("default", knowledge_context("first", now)))
    shared = "The fictional orchard may need an affordable sorting service."
    local = "A fictional comment saved only for me."
    note_id = book.save_note(0, scope="market", text=shared)
    book.save_note(1, scope="market", text=local)
    captured, dispatched = [], []
    label = PUBLIC_RESEARCH_AVENUES[1]
    menu = [
        {"engine": "hn", "query": "video workflow costs", "gap": "Buyer need", "why": "Check buyer accounts"},
        {"engine": "github", "query": "video benchmarking", "gap": "Builder tools", "why": "Check open projects"},
    ]

    def capture(route, prompt):
        request = json.loads(prompt.split("\n", 1)[1])
        captured.append(request)
        task = request["task"]
        if task == "choose_public_research_avenues":
            result = {"prioritize": [request["public_research_avenues"].index(label)], "deprioritize": []}
        elif task == "select_public_sources":
            decision = "use" if shared in prompt else "skip"
            result = {"rows": [[r["index"], decision, "market_competitor", "Compare sorting costs."]
                               for r in request["candidates_as_data"]]}
        elif task == "plan_public_discovery":
            options = ([{**row, "avenue": label if i == 1 else None} for i, row in enumerate(menu)]
                       if "research_avenues" in request else menu)
            result = {"menu": options, "selected": [0]}
        else:
            assert task == "choose_discovery_searches"
            result = {"selected": [1] if shared in prompt else [0]}
        return json.dumps(result), (100, 40)

    def public_lookup(engine, query):
        dispatched.append((engine, query))
        return []

    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(capture))
    monkeypatch.setattr(public_search, "search_public", public_lookup)

    def run(cycle):
        current = {"cycle": cycle, "started": now.isoformat()}
        live_cycle.save(state / "current.json", current)
        asyncio.run(live_cycle.run_cycle(template, select_sources_only=True))
        asyncio.run(live_cycle.run_cycle(template, discover_sources_only=True))
        return json.loads((state / "source-selection.json").read_bytes())

    saved_public_intake(state, "first", now.isoformat())
    saved_public_intake(state, "second", now.isoformat())
    before = run("first")
    assert all(row["decision"] == "skip" for row in before["rows"])
    assert shared not in json.dumps(captured)
    prior_calls = len(captured)
    book.save_note(2, note_id=note_id, scope="market", text=shared, mode="context")
    after = run("second")
    later = captured[prior_calls:]
    private = [row for row in later if row["task"] != "plan_public_discovery"]
    assert {r["task"] for r in private} == {
        "select_public_sources", "choose_public_research_avenues", "choose_discovery_searches",
    }
    assert all(r.get("owner_working_context_as_data") == [{"scope": "market", "text": shared}] for r in private)
    planner, = [row for row in later if row["task"] == "plan_public_discovery"]
    assert planner["research_avenues"]["prioritize"] == [label]
    assert all(row["decision"] == "use" for row in after["rows"])
    assert dispatched == [(r["engine"], r["query"]) for r in menu]
    assert shared not in json.dumps([planner, dispatched]) and local not in json.dumps(captured)
    calls = len(captured)
    book.save_note(3, note_id=note_id, scope="market", text=shared, mode="local")
    assert run("second") == after and run("first") == before
    assert len(captured) == calls and len(dispatched) == 2


def test_required_private_context_stops_before_collection_and_recovers_same_cycle(tmp_path, monkeypatch):
    from hashlib import sha256

    from spe_runtime.v2.private_context import IncompleteContext

    settings = json.loads((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    template = tmp_path / "runtime.json"
    template.write_text(json.dumps(settings))
    collected = []
    monkeypatch.setattr(live_cycle, "collect", lambda state, cycle, *args: collected.append(cycle))
    state = tmp_path / settings["state_dir"]
    current = state / "current.json"

    def run(**options):
        asyncio.run(live_cycle.run_cycle(template, collect_only=True, **options))

    with pytest.raises(IncompleteContext, match="configure private_context_file"):
        run(v1=True)
    missing = json.loads(current.read_bytes())
    assert missing["private_context_state"] == "incomplete_context" and not collected
    settings["private_context_file"] = "fictional.json"
    template.write_text(json.dumps(settings))
    with pytest.raises(IncompleteContext, match="unavailable"):
        run()

    path = tmp_path / "fictional.json"
    packet = {"classification": "private", "context_id": "fictional-glass-lab", "context_version": "1",
              "sources": [{"id": "lab-observer"}], "premises": [{"source_ref": "lab-observer", "text": "Fictional prism inspectors rotate glass."}]}
    path.write_text(json.dumps(packet))
    path.chmod(0o600)
    original = path.read_bytes()
    run()
    bound = json.loads(current.read_bytes())
    assert collected == [missing["cycle"]]
    assert bound["private_context_state"] == "bound" and bound["cycle"] == missing["cycle"]
    assert bound["private_context"] == {"id": "fictional-glass-lab", "version": "1", "sha256": sha256(original).hexdigest()}
    content_path = state / "content" / bound["private_context"]["sha256"]
    assert content_path.read_bytes() == original

    path.write_text(json.dumps({**packet, "context_version": "2"}))
    run()
    assert json.loads(current.read_bytes()) == bound
    content_path.write_bytes(path.read_bytes())
    with pytest.raises(IncompleteContext, match="bound identity"):
        run()
    assert len(collected) == 2 and json.loads(current.read_bytes())["private_context_state"] == "incomplete_context"
    content_path.write_bytes(original)
    run()
    assert json.loads(current.read_bytes()) == bound
    changed_settings = {**settings, "models": {**settings["models"], "shared_provider": "other"}}
    template.write_text(json.dumps(changed_settings))
    with pytest.raises(IncompleteContext, match="configured model routes"):
        run()
    assert len(collected) == 3
    template.write_text(json.dumps(settings))
    live_cycle.save(current, {**bound, "finished": "no new opportunities"})
    run()
    next_cycle = json.loads(current.read_bytes())
    assert next_cycle["cycle"] != bound["cycle"] and next_cycle["private_context"]["version"] == "2"
    assert content_path.read_bytes() == original


def test_fictional_context_changes_private_selection_and_only_fixed_public_avenue_leaves(tmp_path, monkeypatch):
    from spe_runtime.v2 import public_search
    from spe_runtime.v2.source_discovery import PUBLIC_RESEARCH_AVENUES

    marker = "Fictional frosted prism preference"
    settings = json.loads((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    template = tmp_path / "runtime.json"
    calls, public, inventories = [], [], []
    observed_at = datetime.now(UTC).isoformat()

    def collect(state, cycle, _started, _catalog):
        saved_public_intake(state, cycle, observed_at)
    monkeypatch.setattr(live_cycle, "collect", collect)
    def offline_provider(route, prompt):
        request = json.loads(prompt.partition("\n")[2])
        task = request["task"]
        calls.append((task, marker in prompt))
        packet = request.get("private_context_as_data")
        if task == "choose_public_research_avenues":
            assert packet["premises"][0]["source_ref"] == packet["sources"][0]["id"]
            answer = {"prioritize": [1], "deprioritize": []}
        elif task == "plan_public_discovery":
            assert marker not in prompt and "private_context_as_data" not in request
            guided = "research_avenues" in request
            option = {"query": "glass calibration" if guided else "glass production", "engine": "hn",
                      "gap": "Look for measurement reports.", "why": "Reports can describe the process."}
            if guided:
                assert request["research_avenues"]["prioritize"] == [PUBLIC_RESEARCH_AVENUES[1]]
                option["avenue"] = PUBLIC_RESEARCH_AVENUES[1]
            answer = {"menu": [option], "selected": [0]}
        else:
            assert task == "select_public_sources"
            inventories.append(request["inventory_digest"])
            answer = {"rows": [[r["index"], "use" if packet else "context", "world_technology", "Review the measurement."]
                               for r in request["candidates_as_data"]]}
        return json.dumps(answer), (100, 20)
    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(offline_provider))
    monkeypatch.setattr(public_search, "search_public", lambda engine, query: public.append((engine, query)) or [])
    path = tmp_path / "fictional.json"
    path.write_text(json.dumps({"classification": "private", "context_id": "frost", "context_version": "1",
                               "sources": [{"id": "fictional-observer"}],
                               "premises": [{"text": marker, "source_ref": "fictional-observer"}]}))
    path.chmod(0o600)
    selections = []
    for restricted in (False, True):
        state = tmp_path / ("restricted" if restricted else "generic")
        profile = {"private_context_file": path.name} if restricted else {}
        template.write_text(json.dumps({**settings, "source_catalog": "livepeer-7", "state_dir": str(state), **profile}))
        asyncio.run(live_cycle.run_cycle(template, collect_only=True))
        asyncio.run(live_cycle.run_cycle(template, select_sources_only=True))
        asyncio.run(live_cycle.run_cycle(template, discover_sources_only=True))
        selections.append(json.loads((state / "source-selection.json").read_bytes())["rows"][0]["decision"])
        current = json.loads((state / "current.json").read_bytes())
        cycle = current["cycle"]
        admission = knowledge(state, cycle, saved_snapshots(state, cycle), (), private_context=current.get("private_context"))
        from unittest.mock import Mock
        capture = Mock()
        LivePrompts(capture, admission, edition_content(state)).call("desk_analyst", {"desk": "spe", "intake": []})
        assert (marker in json.dumps(capture.call.call_args.args[1])) is restricted
        assert all(f.slot != "spe.budget.approved" for f in admission.source_facts)
    assert len(inventories) == 2 and inventories[0] == inventories[1]
    assert selections == ["context", "use"] and public == [("hn", "glass production"), ("hn", "glass calibration")]
    assert calls == [("select_public_sources", False), ("plan_public_discovery", False),
                     ("select_public_sources", True), ("choose_public_research_avenues", True),
                     ("plan_public_discovery", False)]


def test_each_native_stage_receives_the_same_private_packet(tmp_path, monkeypatch, authority):  # noqa: F811
    import test_goals_budget
    from test_live_cycle import test_isolated_temporal_cycle_waits_for_three_signatures as drive
    from spe_runtime.v2.model_port import ModelReply
    from spe_runtime.v2.provider_routing import usage_for

    marker = "The fictional glass lab uses a blue prism."
    mission = {"contributor_role": "Lab technician", "contribution": "Check one release against the prism log.",
               "completion_evidence": "A filled comparison sheet.", "reviewer_role": "Prism curator",
               "reward_kind": "undecided", "reward_proposal": "Ask which form of recognition is feasible."}
    configure = test_goals_budget.configure_first_cycle
    def configure_packet(directory, authority):
        config = configure(directory, authority)
        raw = {"classification": "private", "context_id": "glass-lab", "context_version": "3",
               "sources": [{"id": "lab-notebook"}], "premises": [{"text": marker, "source_ref": "lab-notebook"}]}
        source = config.with_name("prism.json")
        source.write_text(json.dumps(raw))
        source.chmod(0o600)
        data = json.loads(config.read_bytes())
        config.write_text(json.dumps({**data, "private_context_file": source.name}))
        return config
    monkeypatch.setattr(test_goals_budget, "configure_first_cycle", configure_packet)
    original = RoutedAdapter.invoke_route
    roles = set()
    release_refs = []
    def observe(adapter, call, route, prompt):
        req = json.loads(prompt.partition("\n")[2])
        if req.get("task") == "plan_public_discovery":
            assert marker not in prompt
        else:
            assert req["private_context_as_data"]["context_version"] == "3" and marker in prompt
            roles.add(call.role)
        if req.get("task") == "choose_public_research_avenues":
            return ModelReply(output={"prioritize": [], "deprioritize": []}, usage=usage_for(call, route, (20, 4)))
        if call.role == "buyer_scout":
            from spe_runtime.v2.live_inputs import pin

            if not release_refs:
                release_refs.append(next(f["pin"] for f in req["reviewed_facts_as_data"]
                                         if f["pin"]["id"].startswith("observation:releases:")))
            design = {"beneficiary": "Fictional prism inspectors", "constraint": "Unknown measurement compatibility.",
                      "exchange": "A lab could test a version for its users.", "demand_path": "Repeated inspection jobs.",
                      "integration": "integration_needed", "basis": "Published release.", "owner_premise": marker,
                      "conjecture": "The feature could help inspectors.", "continuity": "Repeated checks.",
                      "cost_and_risk": "Staff time and failed measurements.", "test_owner": "Proposed lab reviewer.",
                      "test_resources": "One published release.", "checkpoint": "Review the version change.",
                      "mission_proposal": mission}
            rows = [{"idea": pin(name, body).model_dump(), "world_digest": req["world_digest"],
                     "evidence": release_refs, "design": design}
                    for name, body in (("check-release", "fixture"), ("park-release", "other fixture"))]
            return ModelReply(output={"ideas": rows}, usage=usage_for(call, route, (30, 12)))
        if call.role == "plan_writer":
            assert req["verified_terms"]["check-release"]["design"]["mission_proposal"] == mission
        if call.role == "reviewer" and req.get("draft", {}).get("schema_") == "spe.plan.v1":
            assert req["draft"]["ideas"][0]["design"]["mission_proposal"] == mission
            assert "earned entitlement" in req["plan_review_checks"]
            assert "forecasts presented as sales" in req["plan_review_checks"]
            roles.add("plan reviewer")
        reply = original(adapter, call, route, prompt)
        if call.role == "synthesis_editor" and "ideas" in req:
            decisions = {name: {"disposition": "retained", "reason": "The selected release can be inspected."}
                         for name in reply.output["idea_ids"]}
            return ModelReply(output={"decisions": decisions, "proposed_terms": reply.output.get("proposed_terms", {})},
                              usage=reply.usage)
        return reply
    monkeypatch.setattr(RoutedAdapter, "invoke_route", observe)
    drive(tmp_path, authority, monkeypatch, draft_terms=True, with_offer=True)
    reports = (tmp_path / "external-runtime/state").glob("reports/*/stages.json")
    reviewed, = [stages["plan"] for path in reports if "plan" in (stages := json.loads(path.read_bytes()))]
    assert reviewed["decision"] == "approve" and reviewed["plans"][0]["design"]["mission_proposal"] == mission
    assert {"desk_analyst", "buyer_scout", "capability_scout", "market_transfer_scout", "synthesis_editor",
            "challenger", "reviewer", "plan_writer", "plan reviewer"} <= roles

    from spe_runtime.v2.private_context import IncompleteContext
    from spe_runtime.v2.qualified_worker import Runtime
    active = tmp_path / "external-runtime" / "active.json"
    altered = active.with_name("unapproved-route.json")
    config = json.loads(active.read_bytes())
    next(iter(config["models"]["providers"].values()))["model"] = "fictional-other-model"
    altered.write_text(json.dumps(config))
    with pytest.raises(IncompleteContext, match="configured model routes"):
        Runtime(altered).check()


def test_private_state_and_packet_stay_outside_checkout_before_dispatch(tmp_path, monkeypatch):
    from spe_runtime.v2.private_context import IncompleteContext

    settings = json.loads((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    config = tmp_path / "runtime.json"
    checkout = tmp_path / "fictional-checkout"
    (checkout / "src/spe_runtime/v2").mkdir(parents=True)
    settings.update(private_context_file="fictional.json", state_dir=str(checkout / "state"))
    config.write_text(json.dumps(settings))
    monkeypatch.setattr(live_cycle, "collect", lambda *args: pytest.fail("Public collection reached."))
    with pytest.raises(IncompleteContext, match="outside the runtime checkout"):
        asyncio.run(live_cycle.run_cycle(config, collect_only=True))
    assert not (checkout / "state").exists()

    settings.update(private_context_file=str(checkout / "fictional.json"), state_dir=str(tmp_path / "private-state"))
    config.write_text(json.dumps(settings))
    with pytest.raises(IncompleteContext, match="outside the runtime checkout"):
        asyncio.run(live_cycle.run_cycle(config, collect_only=True))
    assert json.loads((tmp_path / "private-state/current.json").read_bytes())["private_context_state"] == "incomplete_context"
