"""Verify the actual saved PublicCollector rows on the production Knowledge request boundary."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import ENDPOINTS, PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.execution import ActivityContext
from spe_runtime.v2.knowledge import build_knowledge_graph
from spe_runtime.v2.knowledge_edition import EditionSealNode
from spe_runtime.v2.live_cycle import admit
from spe_runtime.v2.live_inputs import knowledge
from spe_runtime.v2.live_prompts import LivePrompts, source_duplicate_report
from spe_runtime.v2.provider_ledger import ProviderLedger
from spe_runtime.v2.provider_routing import RoutedAdapter, prompt_for
from spe_runtime.v2.qualified_worker import edition_content, load_admission
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.runtime_config import RuntimeConfig


@pytest.mark.parametrize("budget", [60_000, 12_500])
def test_saved_rows_reach_their_desks_with_explicit_text_limits(tmp_path, monkeypatch, budget):
    feeds = ("forum", "docs", "releases", "forum-demand")
    when = datetime(2026, 11, 1, tzinfo=UTC).isoformat()
    policies = {s: SourcePolicy(s, "fixture", "test", True, expires_at="2099-01-01T00:00:00Z") for s in feeds}

    def response(request):
        source = next(s for s in feeds if ENDPOINTS[s] == str(request.url))
        if source == "docs":
            return httpx.Response(200, text="Pipeline documentation.")
        if source == "forum":
            data = {"topic_list": {"topics": [{"id": 3386, "title": "Preproposal"}, {"id": 20, "title": "Network"}]}}
        elif source == "releases":
            data = [{"id": i, "html_url": f"https://example.com/releases/{i}", "tag_name": f"v{i}",
                     "body": f"Release {i}", "prerelease": False, "published_at": when} for i in (3, 2, 1)]
        else:
            posts = [{"id": 100 + i, "post_number": i, "updated_at": when, "cooked": f"<p>{i} {'α' * 2500}</p>"}
                     for i in (1, 2, 3)]
            data = {"id": 3386, "title": "Preproposal", "post_stream": {"posts": posts}}
        return httpx.Response(200, json=data)

    store = Store(tmp_path / "snapshots.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(response)) as client:
            collector = PublicCollector(store, policies, client)
            snapshots = [collector.collect("coverage", s, when) for s in feeds]
    finally:
        store.db.close()
    # Saved public intake may predate the owner's release. Freeze the notes only at Knowledge admission.
    book = Notebook(tmp_path, "test-project")
    notes = []
    if budget == 60_000:
        for scope in ("spe", "livepeer", "market"):
            row = {"scope": scope, "text": f"Working note for {scope}."}
            key = book.save_note(book.read()["revision"], **row)
            book.save_note(book.read()["revision"], note_id=key, mode="context", **row)
            notes.append(row)
        for mode in ("local", "hypothesis", "premise"):
            book.save_note(book.read()["revision"], scope="spe", text=f"Separate {mode} note.", mode=mode)
        assert book.model_context()["hypotheses"] == [{"scope": "spe", "text": "Separate hypothesis note."}]
        assert book.discovery_feedback("coverage") == []
    assert book.working_context() == notes
    admission = knowledge(tmp_path, "coverage", snapshots, (), working_context=book.working_context())
    key = admit(tmp_path, {"state_dir": "."}, {"cycle": "coverage"}, admission)
    if notes:
        for ident, note in book.read()["notes"].items():
            if note["mode"] == "context":
                book.delete_note(book.read()["revision"], ident)
        assert Notebook(tmp_path, "test-project").working_context() == []
    else:
        assert "working_context" not in admission.model_dump()
    admission = load_admission(tmp_path, key)
    assert admission.model_dump_json(by_alias=True).encode() == (tmp_path / "admissions" / f"{key}.json").read_bytes()
    content = edition_content(tmp_path)
    actual = {s["source"]: s for s in snapshots}
    pinned = {}
    for batch in admission.batches:
        snapshot = actual[batch.source_id]
        for record, row, meta in zip(batch.records, snapshot["records"], snapshot["provenance"], strict=True):
            body = json.loads(content.read(record.content.pin))
            assert body == {"record": row, "provenance": meta, "response_sha256": snapshot["response_sha256"]}
            pinned[f"{record.content.pin.id}@{record.content.pin.sha256[:12]}"] = body
    assert len(pinned) == 9
    assert {f.source_pin for f in admission.source_facts} == {
        b.records[0].content.pin.sha256 for b in admission.batches if b.source_id in ("docs", "releases")
    }
    report = source_duplicate_report(content, admission)
    assert report["counts"]["records"] == 9 and report["counts"]["related_threads"] == 1

    # Capture the final routed prompt after the ledger's real configured size gate, before transport.
    config = RuntimeConfig.model_validate_json(
        (Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes()
    )
    provider = config.models.route("desk_analyst", "primary").model_copy(update={"max_input_bytes": budget})
    routing = config.models.model_copy(update={"providers": {config.models.shared_provider: provider}})
    adapter = RoutedAdapter(routing, enabled=True)
    prompts = {}

    def capture(call, route, prompt):
        body = json.loads(prompt.split("\n", 1)[1])
        assert prompt == prompt_for(body)
        prompts[body.get("desk", call.role)] = body
        raise LookupError("Captured before model execution")

    monkeypatch.setattr(adapter, "invoke_route", capture)
    # Stop after observing the transport boundary; each desk has its own isolated pending ledger.
    for step in ("desk/livepeer", "desk/market_competitor", "desk/world_technology", "desk/spe", "reviewer"):
        ledger = ProviderLedger(tmp_path / (step.replace("/", "-") + ".db"), adapter, config.budget)
        model = LivePrompts(ledger.scoped("capture"), admission, content)
        seal = EditionSealNode(content, admission.rights, lambda _: admission.source_facts)
        graph = build_knowledge_graph(intake=None, seal=seal, fetch=lambda _: admission.batches, model_port=model,
                                      verifier=None, rubric=admission.rubric, policy=admission.policy,
                                      record_decision=None)
        state = {**admission.state(), "intake": admission.batches, "desk_targets": (), "desk_results": ()}
        ctx = ActivityContext(admission.context, "local", "local", "capture")
        if step == "reviewer":
            state.update(graph.steps["seal_edition"](state, ctx))
        graph.steps[step](state, ctx)
    assert set(prompts) == {"livepeer", "market_competitor", "world_technology", "spe", "reviewer"}
    scopes = {"livepeer": "livepeer", "market_competitor": "market", "world_technology": "market", "spe": "spe"}
    for desk, req in prompts.items():
        if notes:
            expected = [row for row in notes if desk == "reviewer" or row["scope"] == scopes[desk]]
            assert req["owner_working_context_as_data"] == expected
            assert "unverified background" in req["data_handling"]
            rest = json.dumps({k: v for k, v in req.items() if k != "owner_working_context_as_data"})
            assert "Working note" not in rest and "Separate " not in json.dumps(req)
        else:
            assert "owner_working_context_as_data" not in req and "working notes" not in req["data_handling"]
    assert all(len(prompt_for(request).encode()) <= budget for request in prompts.values())
    assert "source_excerpts_as_data" not in prompts["spe"]
    full = set()
    for desk, req in prompts.items():
        if desk == "spe":
            continue
        assert req["duplicate_check_as_data"]["counts"] == report["counts"]
        for row in req["source_excerpts_as_data"]:
            original = pinned[row["citation_id"]]
            assert row["url"] == original["record"]["url"]
            assert row["source_updated_at"] == original["provenance"]["source_updated_at"]
            assert original["record"]["text"].startswith(row["excerpt"])
            assert (row["text_scope"] == "full") == (original["record"]["text"] == row["excerpt"])
            if desk != "reviewer" and row["text_scope"] == "full":
                full.add(row["citation_id"])
            if row["source"] == "forum-demand":
                assert "proposal documents suggested work" in row["context"]
    coverage = prompts["livepeer"]["source_text_coverage"]
    assert coverage["assigned"] == 3
    assert len(prompts["reviewer"]["source_excerpts_as_data"]) == 9
    if budget == 60_000:
        assert full == set(pinned) and coverage["assigned_full"] == 3
    else:
        assert full < set(pinned) and coverage["assigned_full"] < 3
