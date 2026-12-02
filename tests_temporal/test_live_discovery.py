"""Exercise unsigned discovery with the live runner, its private journal and metered research calls."""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_live_source_review import saved_public_intake

from spe_runtime.contracts import canonical
from spe_runtime.public_sources import saved_snapshots
from spe_runtime.v2 import live_cycle, public_search
from spe_runtime.v2.claim_preview import DRAFT_NAME, Draft
from spe_runtime.v2.live_inputs import knowledge, knowledge_context
from spe_runtime.v2.provider_routing import RoutedAdapter
from spe_runtime.v2.qualified_worker import private_dir
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.truth_loop import scope_of


@pytest.fixture
def discovery(tmp_path, monkeypatch):
    state = private_dir(tmp_path / "state")
    config = tmp_path / "runtime.json"
    config.write_bytes((Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes())
    cycle, now = "saved-active-cycle", datetime.now(UTC)
    live_cycle.save(state / "current.json", {"cycle": cycle, "started": now.isoformat()})
    saved_public_intake(state, cycle, now.isoformat())
    notebook = Notebook(state, scope_of("default", knowledge_context(cycle, now)))
    notebook.save_note(0, scope="market", text="PRIVATE-NOTE-MUST-STAY-LOCAL")
    notebook.save_note(1, scope="market", text="PRIVATE-HYPOTHESIS-OUTSIDE-DISCOVERY", mode="hypothesis")
    rating = {"cycle": "earlier-cycle", "scope": "market", "origin": "hn", "subject": "Earlier search",
              "decision": "searched", "item_kind": "search", "item_key": "earlier/1", "rating": "effective"}
    notebook.save_coaching(2, **rating, share=True, reason="RELEASED-SEARCH-COMMENT")
    notebook.save_coaching(3, **{**rating, "item_key": "another"}, reason="PRIVATE-RATING")
    monkeypatch.setattr(sys, "argv", ["spe_runtime.v2.live_cycle", "--config", str(config), "--discover-sources"])
    monkeypatch.setattr(live_cycle, "collect", lambda *_: pytest.fail("recollected public intake"))
    return state, cycle, notebook


MENU = [{"engine": "github", "gap": "Find implementation evidence", "why": "Check active public projects",
         "query": "Livepeer gateway workloads"},
        {"engine": "hn", "gap": "Find published deployment experience", "why": "Check operator accounts",
         "query": "video inference gateway deployment"},
        {"engine": "crossref", "gap": "Find comparative benchmarks", "why": "Check independent evidence",
         "query": "distributed video workload benchmarks"}]


def capture_models(monkeypatch, calls):
    def transport(route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        assert "PRIVATE-" not in prompt
        calls.append(req["task"])
        if req["task"] == "choose_public_research_avenues":
            assert "RELEASED-SEARCH-COMMENT" in prompt
            index = req["public_research_avenues"].index("Operator deployments and unit costs")
            out = {"prioritize": [index], "deprioritize": []}
        elif req["task"] == "plan_public_discovery":
            assert "RELEASED-SEARCH-COMMENT" not in prompt
            label, = req["research_avenues"]["prioritize"]
            out = {"menu": [{**row, "avenue": label if row["engine"] == "hn" else None}
                            for row in MENU], "selected": [0]}
        elif req["task"] == "choose_discovery_searches":
            assert "RELEASED-SEARCH-COMMENT" in prompt
            out = {"selected": [0, 1, 2]}
        else:
            assert req["task"] == "assess_discovery_leads"
            out = {"keep": [[r["index"], "Read the public source for independent evidence."]
                            for r in req["hits_as_data"]]}
        return json.dumps(out), (100, 50)
    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(transport))


def test_cli_freezes_feedback_and_reuses_each_dispatched_search(discovery, monkeypatch):
    state, cycle, notebook = discovery
    preserved = {name: canonical({"cycle": cycle, "test": name}).encode() for name in (
        "source-selection.json", "claim-review-desk-results.json")}
    preserved[DRAFT_NAME] = Draft(scope=notebook.project, cycle=cycle, choices={
        "a" * 64: {"selected": True, "comment": "Keep the saved choice."}
    }).model_dump_json().encode()
    for name, content in preserved.items():
        (state / name).write_bytes(content)
    calls, dispatched = [], []
    capture_models(monkeypatch, calls)

    def search(engine, query):
        assert (engine, query) in [(r["engine"], r["query"]) for r in MENU]
        dispatched.append((engine, query))
        return [{"title": "A public result for " + engine, "snippet": "A result excerpt",
                 "url": "https://example.org/" + engine}]
    monkeypatch.setattr(public_search, "search_public", search)
    write = live_cycle.write_immutable

    def stop_between_searches(path, data):
        if data == canonical({k: MENU[1][k] for k in ("engine", "query")}).encode():
            raise OSError("interrupt before second query is dispatched")
        write(path, data)
    monkeypatch.setattr(live_cycle, "write_immutable", stop_between_searches)
    with pytest.raises(SystemExit, match="before second query"):
        live_cycle.main()
    assert len(dispatched) == 1 and not (state / "source-discovery.json").exists()
    notebook.delete_coaching(4, next(k for k, v in notebook.read()["coaching"].items() if v["share"]))
    monkeypatch.setattr(live_cycle, "write_immutable", write)
    live_cycle.main()
    result = json.loads((state / "source-discovery.json").read_bytes())
    assert result["cycle"] == cycle
    assert [(r["engine"], r["query"]) for r in result["searches"]] == dispatched
    assert [r["links"][0]["url"] for r in result["searches"]] == [
        "https://example.org/" + r["engine"] for r in MENU]
    assert calls == ["choose_public_research_avenues", "plan_public_discovery",
                     "choose_discovery_searches", "assess_discovery_leads"]
    assert result["avenue_coverage"] == [{"avenue": "Operator deployments and unit costs", "searches": 1,
                                         "returned": 1, "shortlisted": 1, "status": "leads_only"}]
    assert len(dispatched) == 3 and all(len(row) == 2 for row in dispatched)
    assert "stages" not in json.loads((state / "current.json").read_bytes())
    with closing(sqlite3.connect(state / "provider-ledger.db")) as db:
        assert db.execute("SELECT count(*), count(usage) FROM provider_calls").fetchone() == (4, 4)
    for name, expected in preserved.items():
        assert (state / name).read_bytes() == expected
    (state / "source-discovery.json").unlink()  # The immutable journal copy restores the owner-visible view.
    live_cycle.main()
    assert json.loads((state / "source-discovery.json").read_bytes()) == result
    assert len(dispatched) == 3 and len(calls) == 4


@pytest.mark.parametrize("outcome", ["failed", "uncertain"])
def test_one_failed_search_preserves_other_queries_and_prevents_redispatch(discovery, monkeypatch, outcome):
    state, _, _ = discovery
    calls, external = [], []
    capture_models(monkeypatch, calls)

    def transport(engine, query):
        external.append((engine, query))
        if engine == "hn":
            if outcome == "failed":
                raise public_search.PublicSearchError("hn returned HTTP 503.")
            raise KeyboardInterrupt  # Lost process after dispatch, before journaling the response.
        return [{"url": "https://example.org/" + engine, "title": "Public source", "snippet": "Research lead"}]

    monkeypatch.setattr(public_search, "search_public", transport)
    if outcome == "uncertain":
        with pytest.raises(SystemExit, match="Stopped local worker"):
            live_cycle.main()
    else:
        write = live_cycle.write_immutable

        def stop_after_known_failure(path, data):
            if data == canonical({k: MENU[2][k] for k in ("engine", "query")}).encode():
                raise OSError("interrupted before the third search")
            write(path, data)
        monkeypatch.setattr(live_cycle, "write_immutable", stop_after_known_failure)
        with pytest.raises(SystemExit, match="third search"):
            live_cycle.main()
        monkeypatch.setattr(live_cycle, "write_immutable", write)
    live_cycle.main()
    result = json.loads((state / "source-discovery.json").read_bytes())
    assert [r["status"] for r in result["searches"]] == ["completed", outcome, "completed"]
    assert len(result["searches"][0]["links"]) == len(result["searches"][2]["links"]) == 1
    missed = result["searches"][1]
    assert missed["error"] and missed["returned"] is None and missed["links"] == []
    live_cycle.main()
    assert result["avenue_coverage"] == [{"avenue": "Operator deployments and unit costs", "searches": 1,
                                         "returned": None, "shortlisted": 0, "status": "incomplete"}]
    assert external == [(row["engine"], row["query"]) for row in MENU] and len(calls) == 4
    # A pre-admission discovery reservation needs the same missing-ledger refusal as ordinary Knowledge.
    (state / "provider-ledger.db").rename(state / "temporarily-detached-test-ledger")
    with pytest.raises(SystemExit, match="incomplete worker state"):
        live_cycle.main()


def test_explicit_discovery_preserves_an_existing_legacy_admission(discovery, capsys):
    state, cycle, _ = discovery
    raw = live_cycle.read(state / "current.json")
    manifest = knowledge(state, cycle, saved_snapshots(state, cycle), ())
    key = live_cycle.admit(state.parent, live_cycle.read(state.parent / "runtime.json"), raw, manifest)
    admission = (state / "admissions" / (key + ".json")).read_bytes()
    live_cycle.main()
    assert "predates public discovery" in capsys.readouterr().out
    assert (state / "admissions" / (key + ".json")).read_bytes() == admission
    assert not (state / "source-discovery.json").exists() and not (state / "provider-ledger.db").exists()


def test_shortlisted_sources_are_read_once_before_knowledge(discovery, monkeypatch):
    state, cycle, _ = discovery
    calls, reads = [], []
    capture_models(monkeypatch, calls)

    def search(engine, query):
        return [{"title": f"Public {engine} record {i}", "snippet": "Index metadata.",
                 "url": f"https://example.org/{engine}/{i}"} for i in range(2)]

    def reader(lead):
        reads.append(lead["url"])
        assert set(lead) == {"url", "title", "snippet", "id", "reason"}
        return {"status": "unavailable", "url": lead["url"], "text": "",
                "source_kind": "external_page", "reason": "No supported public reader."}

    monkeypatch.setattr(public_search, "search_public", search)
    monkeypatch.setattr(public_search, "read_discovery_lead", reader)
    live_cycle.main()
    result = json.loads((state / "source-discovery.json").read_bytes())
    assert reads == [f"https://example.org/{engine}/0" for engine in ("github", "hn", "crossref")]
    assert [row["lead_url"] for row in result["evidence"]] == reads
    assert all(row["status"] == "unavailable" and not row["text"] for row in result["evidence"])
    recorded = len(calls)
    (state / "source-discovery.json").unlink()
    live_cycle.main()
    assert len(reads) == 3 and len(calls) == recorded
    assert json.loads((state / "source-discovery.json").read_bytes()) == result
