"""The unsigned source review and the signed Knowledge intake share one immutable decision."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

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


def saved_public_intake(state, cycle, when, *, archived_index=False):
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

    policies = {s: SourcePolicy(s, "fixture", "research", True, expires_at="2099-01-01T00:00:00Z")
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
