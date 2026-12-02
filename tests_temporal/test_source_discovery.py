"""A private rating can choose a different public lookup but cannot write an outgoing query or link."""

import json
from pathlib import Path

import httpx
import pytest
from test_public_search import transport
from test_source_selection import port_for

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.public_search import PublicSearchError
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.source_discovery import PublicSearchOutcomeError, discover_sources
from spe_runtime.v2.source_selection import select_sources

SAMPLES = Path(__file__).parent / "fixtures/public-source-windows.json"
MENU = [
    {"engine": "github", "gap": "Would implementation examples justify capability research?",
     "why": "Inspect software maintainers' reproducible examples.", "query": "video editing inference"},
    {"engine": "hn", "gap": "Would working creators justify buyer interviews?",
     "why": "Look for users describing their workflows and competing tools.", "query": "video creator workflow"},
    {"engine": "crossref", "gap": "Would measured delay rule out the proposed workflow?",
     "why": "Look for independent timing measurements.", "query": "interactive video latency"},
]


@pytest.fixture
def snapshot(tmp_path):
    raw = json.loads(SAMPLES.read_bytes())["releases"]
    store = Store(tmp_path / "sources.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=raw))) as client:
            policy = SourcePolicy("releases", "test", "synthetic input", True, expires_at="2099-01-01T00:00:00Z")
            return PublicCollector(store, {"releases": policy}, client).collect(
                "fixture", "releases", "2026-12-02T00:00:00+00:00"
            )
    finally:
        store.db.close()


def test_legacy_private_choice_changes_next_search_but_only_public_text_crosses_the_http_boundary(
        tmp_path, monkeypatch, snapshot):
    private = "The private notebook calls this violet glass."
    feedback = [{"item_kind": "search", "rating": "try_another_route", "reason": private}]
    plan = {"menu": MENU, "selected": [0]}
    reason = "Inspect the creator's workflow and ask whether the reported feature has paying users."
    def replay(request):
        if request["task"] == "plan_public_discovery":
            assert "v1.2.3" in request["public_titles_as_data"][0]["title"]
            assert private not in json.dumps(request)
            return plan
        if request["task"] == "choose_discovery_searches":
            assert request["shared_discovery_feedback_as_data"] == feedback
            return {"selected": [1, 2]}
        assert request["task"] == "assess_discovery_leads" and private not in json.dumps(request)
        assert len(request["hits_as_data"]) == 1
        return {"keep": [[0, reason]]}

    port, calls = port_for(tmp_path, monkeypatch, replay)
    submitted = []
    retained_hit = json.loads(SAMPLES.read_bytes())["hn-video"]["hits"][0]
    def respond(request):
        assert private not in str(request.url) and not request.content
        submitted.append((request.url.host, dict(request.url.params)))
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"incomplete_results": False, "items": []})
        if request.url.host == "api.crossref.org":
            return httpx.Response(200, json={"status": "ok", "message": {"items": [
                {"title": ["Same returned URL"], "URL": retained_hit["url"]},
            ]}})
        assert request.url.host == "hn.algolia.com"
        return httpx.Response(200, json={"hits": [
            {"title": "Known release", "url": snapshot["records"][0]["url"]}, retained_hit,
        ]})

    transport(monkeypatch, respond)
    first = discover_sources(port, "before-feedback", [snapshot], guided_planning=False)
    assert first["searches"][0]["status"] == "completed" and first["searches"][0]["links"] == []
    assert len(calls) == 1 and submitted[0][1]["q"] == MENU[0]["query"]
    reviewed = discover_sources(port, "after-feedback", [snapshot], feedback=feedback, guided_planning=False)
    assert calls[0] == calls[1]  # A previously frozen cycle reuses its original planner request.
    hn, crossref = reviewed["searches"]
    assert [r["query"] for r in (hn, crossref)] == [MENU[1]["query"], MENU[2]["query"]]
    assert submitted[1][1]["query"] == hn["query"] and submitted[2][1]["query.bibliographic"] == crossref["query"]
    assert (hn["returned"], hn["duplicates"], len(hn["links"])) == (2, 1, 1)
    assert (crossref["returned"], crossref["duplicates"], crossref["links"]) == (1, 1, [])
    link = hn["links"][0]
    assert link["url"] == retained_hit["url"] and link["title"] == retained_hit["title"] and link["reason"] == reason
    assert hn["id"].startswith("search-") and link["id"].startswith("lead-")


@pytest.mark.parametrize("forged", [
    {"keep": [["https://fabricated.org/lead", "Invented"]]},
    {"keep": [[1, "Another index that was never returned"]]},
    {"keep": [[0, "Visit https://fabricated.org/lead instead"]]},
    {"keep": [[0, "A reason"]], "url": "https://fabricated.org/lead"},
])
def test_model_cannot_supply_a_result_url(tmp_path, monkeypatch, snapshot, forged):
    def replay(req):
        return {"menu": MENU, "selected": [0]} if req["task"] == "plan_public_discovery" else forged
    port, _ = port_for(tmp_path, monkeypatch, replay)
    actual = {"url": "https://example.org/sample/editor", "title": "Video editor", "snippet": ""}
    with pytest.raises(ValueError, match="Discovery|discovery"):
        discover_sources(port, "fake", [snapshot], search=lambda *_: [actual])


def test_private_response_cannot_inject_new_query(tmp_path, monkeypatch, snapshot):
    def replay(req):
        if req["task"] == "plan_public_discovery":
            return {"menu": MENU, "selected": [0]}
        return {"selected": [0], "query": "private copied search"}
    port, _ = port_for(tmp_path, monkeypatch, replay)
    with pytest.raises(ValueError, match="only selected indices"):
        discover_sources(port, "private-injection", [snapshot], feedback=[{"rating": "try_another_route"}],
                         guided_planning=False, search=lambda *_: pytest.fail("private model attempted to add a query"))


@pytest.mark.parametrize("forged", [
    {"prioritize": [0], "deprioritize": [], "query": "private copied search"},
    {"prioritize": ["private copied search"], "deprioritize": []},
    {"prioritize": [True], "deprioritize": []},
    {"prioritize": [0], "deprioritize": [0]},
    {"prioritize": [0, 1, 2, 3], "deprioritize": []},
])
def test_private_avenue_output_must_be_fixed_indices_before_public_planning(
        tmp_path, monkeypatch, snapshot, forged):
    port, requests = port_for(tmp_path, monkeypatch, lambda _: forged)
    with pytest.raises(ValueError, match="Discovery guidance"):
        discover_sources(port, "untrusted", [snapshot], feedback=[{"item_kind": "source_update", "text": "private"}],
                         search=lambda *_: pytest.fail("dispatched untrusted data"))
    assert [request["task"] for request in requests] == ["choose_public_research_avenues"]


def test_failed_and_uncertain_searches_do_not_block_concurrent_evidence_avenues(tmp_path, monkeypatch, snapshot):
    def replay(req):
        return {"menu": MENU, "selected": [0, 1, 2]}
    port, _ = port_for(tmp_path, monkeypatch, replay)
    def unavailable(engine, _):
        if engine == "github":
            raise PublicSearchError("private transport detail")
        if engine == "hn":
            raise PublicSearchOutcomeError("uncertain", "private recovery detail")
        return []
    rows = discover_sources(port, "unavailable", [snapshot], search=unavailable)["searches"]
    assert [(r["status"], r["returned"], r["duplicates"]) for r in rows] == [
        ("failed", None, None), ("uncertain", None, None), ("completed", 0, 0)
    ]
    assert all(r["links"] == r["other_links"] == [] for r in rows)
    assert rows[0]["error"] and rows[1]["error"] and "private" not in json.dumps(rows)


def test_shared_link_rating_changes_which_returned_link_is_shortlisted_for_the_same_search(
        tmp_path, monkeypatch, snapshot):
    feedback = [{"item_kind": "link", "rating": "low_relevance", "reason": "Private comment about vendor blurbs"}]
    def replay(req):
        if req["task"] == "choose_public_research_avenues":
            assert req["shared_feedback_as_data"] == feedback
            return {"prioritize": [], "deprioritize": []}  # The comment concerns only this link.
        if req["task"] == "plan_public_discovery":
            assert "Private comment" not in json.dumps(req)
            return {"menu": MENU, "selected": [0]}
        if req["task"] == "choose_discovery_searches":
            return {"selected": [0]}
        if req["shared_link_feedback_as_data"] == feedback:
            return {"keep": [[1, "Inspect the user's original workflow report for measured outcomes."]]}
        return {"keep": [[0, "Inspect the vendor's launch claims."]]}
    port, _ = port_for(tmp_path, monkeypatch, replay)
    queries = []
    def lookup(engine, query):
        queries.append((engine, query))
        return [{"url": "https://github.com/vendor/product", "title": "Our product", "snippet": "New"},
                {"url": "https://github.com/creator/workflow", "title": "User's workflow", "snippet": ""}]
    initial = discover_sources(port, "before", [snapshot], search=lookup)["searches"][0]
    later = discover_sources(port, "after", [snapshot], search=lookup, feedback=feedback)["searches"][0]
    assert queries == [("github", MENU[0]["query"])] * 2
    assert initial["links"][0]["id"] == later["other_links"][0]["id"]
    assert initial["other_links"][0]["id"] == later["links"][0]["id"]
    assert initial["other_links"][0]["reason"] is None and later["other_links"][0]["reason"] is None


def test_no_gap_does_not_dispatch(tmp_path, monkeypatch, snapshot):
    port, calls = port_for(tmp_path, monkeypatch, lambda _: {"menu": [], "selected": []})
    assert discover_sources(port, "quiet", [snapshot], search=lambda *_: pytest.fail("unexpected HTTP")) == {
        "cycle": "quiet", "searches": []
    }
    assert len(calls) == 1


def test_new_planner_can_search_public_tenders_without_private_guidance(tmp_path, monkeypatch, snapshot):
    public_query = "live captioning"
    def replay(request):
        assert request["task"] == "plan_public_discovery"
        if "ted" not in request["public_indexes"]:
            return {"menu": [], "selected": []}
        assert "award" in request["purpose"].lower() and "competition" in request["instructions"].lower()
        assert "unit price and paid volume" in request["instructions"]
        return {"menu": [{"engine": "ted", "query": public_query,
                          "gap": "Did a public buyer advertise work or award it?",
                          "why": "Inspect the notice type and buyer's published scope."}], "selected": [0]}
    port, calls = port_for(tmp_path, monkeypatch, replay)
    external = []
    def lookup(engine, query):
        external.append((engine, query))
        return []
    legacy = discover_sources(port, "legacy", [snapshot], guided_planning=False, search=lookup)
    current = discover_sources(port, "new", [snapshot], search=lookup)
    assert not legacy["searches"] and set(calls[0]["public_indexes"]) == {"hn", "github", "crossref"}
    assert len(calls) == 2 and external == [("ted", public_query)]
    assert current["searches"][0]["status"] == "completed" and current["searches"][0]["returned"] == 0


def test_guidance_can_change_the_three_search_menu_before_dispatch(tmp_path, monkeypatch, snapshot):
    # These are the engine/query pairs and reorder returned by the December 2 live calls.
    original = [("hn", "Livepeer streaming"), ("hn", "video transcoding costs"), ("github", "Livepeer transcoding")]
    private = "Consider international buyers. Private example: https://private.example/secret"
    feedback = [{"item_kind": "source_update", "text": private}]
    focus = "International buyers and deployments"
    other = "Independent builders and initiatives"
    new_query = "video streaming deployments international broadcasters"
    def replay(request):
        task = request["task"]
        if task == "choose_public_research_avenues":
            assert request["shared_feedback_as_data"] == feedback
            labels = request["public_research_avenues"]
            return {"prioritize": [labels.index(focus), labels.index(other)], "deprioritize": []}
        if task == "plan_public_discovery":
            assert private not in json.dumps(request) and "private.example" not in json.dumps(request)
            options = [{"engine": engine, "query": query, "gap": "Find evidence of a deployment.",
                        "why": "Find an operator's first-hand report."} for engine, query in original]
            if "research_avenues" in request:
                assert set(request["research_avenues"]["prioritize"]) == {focus, other}
                options = [{**row, "avenue": None} for row in options]
                options[0].update(query=new_query, avenue=focus)
            return {"menu": options, "selected": [0, 1, 2]}
        assert task == "choose_discovery_searches"
        return {"selected": [1, 0, 2]}
    port, _ = port_for(tmp_path, monkeypatch, replay)
    dispatched = []
    def lookup(engine, query):
        dispatched.append((engine, query))
        return []
    result = discover_sources(port, "new-guidance", [snapshot], feedback=feedback, search=lookup)
    assert ("hn", new_query) in dispatched and len(dispatched) == 3
    assert ("hn", original[0][1]) not in dispatched and "private.example" not in json.dumps(dispatched)
    assert result["avenue_coverage"] == [
        {"avenue": focus, "searches": 1, "returned": 0, "shortlisted": 0, "status": "no_results"},
        {"avenue": other, "searches": 0, "returned": 0, "shortlisted": 0, "status": "not_searched"},
    ]


def test_source_update_text_stays_private_while_its_public_avenue_reaches_planning(tmp_path, monkeypatch, snapshot):
    book = Notebook(tmp_path / "notebook", "source-update-fixture")
    suggested = "https://owner-suggestion.example.org/resource"
    note = f"Favor creator reports.\nA private source suggestion: {suggested}"
    key = book.save_source_update(0, text=note)
    opened = []
    received = {}
    def replay(request):
        task = request["task"]
        received.setdefault(task, []).append(request)
        if task == "select_public_sources":
            action = "context" if request["owner_coaching_as_data"] else "use"
            return {"rows": [[0, action, "world_technology", "A release announcement describes software changes."]]}
        if task == "choose_public_research_avenues":
            assert request["shared_feedback_as_data"][0]["text"] == note
            return {"prioritize": [0], "deprioritize": []}
        if task == "plan_public_discovery":
            if "research_avenues" in request:
                label, = request["research_avenues"]["prioritize"]
                return {"menu": [{**row, "avenue": label if row["engine"] == "hn" else None}
                                 for row in MENU], "selected": [0]}
            return {"menu": MENU, "selected": [0]}
        if task == "choose_discovery_searches":
            assert request["shared_discovery_feedback_as_data"] == []
            return {"selected": [1]}
        keep = [0] if request.get("shared_source_updates_as_data") else []
        return {"keep": [[i, "Inspect the creator's reported workflow."] for i in keep]}
    port, _ = port_for(tmp_path, monkeypatch, replay)
    recorded_hit = json.loads(SAMPLES.read_bytes())["hn-video"]["hits"][0]
    def respond(request):
        opened.append(str(request.url))
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"incomplete_results": False, "items": [
                {"full_name": "Public project", "html_url": recorded_hit["url"], "description": ""},
            ]})
        assert request.url.host == "hn.algolia.com"
        return httpx.Response(200, json={"hits": [recorded_hit]})
    transport(monkeypatch, respond)

    def research(cycle):
        selected = select_sources(port, cycle, [snapshot], coaching=book.model_context()["coaching"])
        discovered = discover_sources(port, cycle, [snapshot], feedback=book.discovery_feedback(cycle))
        return selected["rows"][0], discovered["searches"][0]
    before, earlier = research("private")
    book.save_source_update(1, update_id=key, text=note, share=True)
    after, later = research("shared")
    guidance = [{"item_kind": "source_update", "id": key, "authority": "owner_source_guidance", "text": note}]
    assert (before["decision"], after["decision"]) == ("use", "context")
    assert (earlier["engine"], later["engine"]) == ("github", "hn")
    assert earlier["links"] == [] and [r["url"] for r in later["links"]] == [recorded_hit["url"]]
    assert received["select_public_sources"][-1]["owner_coaching_as_data"] == guidance
    assert received["choose_discovery_searches"][0]["shared_source_updates_as_data"] == guidance
    assert received["assess_discovery_leads"][-1]["shared_source_updates_as_data"] == guidance
    assert "shared_source_updates_as_data" not in received["assess_discovery_leads"][0]
    assert "research_avenues" not in received["plan_public_discovery"][0]
    assert received["plan_public_discovery"][1]["research_avenues"]["prioritize"] == ["International buyers and deployments"]
    assert suggested not in json.dumps(received["plan_public_discovery"])
    assert len(opened) == 2 and all("owner-suggestion" not in url and "private" not in url for url in opened)
