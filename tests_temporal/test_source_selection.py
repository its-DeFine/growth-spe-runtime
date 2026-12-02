"""PublicCollector → bounded, metered source choice → original source identities, offline."""

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import ENDPOINTS, PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.live_inputs import knowledge
from spe_runtime.v2.model_port import CallIdConflict
from spe_runtime.v2.provider_ledger import ProviderLedger
from spe_runtime.v2.provider_routing import RoutedAdapter
from spe_runtime.v2.runtime_config import RuntimeConfig
from spe_runtime.v2.source_selection import select_sources, source_candidates


@pytest.fixture
def snapshots(tmp_path):
    when = "2026-11-01T12:00:00+00:00"
    sources = ("forum", "releases", "forum-demand")
    policies = {s: SourcePolicy(s, "fixture", "test", True, expires_at="2099-01-01T00:00:00Z")
                for s in sources}
    def respond(request):
        if str(request.url) == ENDPOINTS["forum"]:
            data = {"topic_list": {"topics": [{"id": 3386, "title": "Demand Growth preproposal"}]}}
        elif str(request.url) == ENDPOINTS["releases"]:
            data = [
                {"id": i, "html_url": f"https://example.org/releases/{i}", "tag_name": f"v{i}",
                 "body": text, "published_at": when, "prerelease": False}
                for i, text in ((9, "Adds a workload that previously failed."),
                                (8, "Reorders changelog entries."))
            ]
        else:
            data = {"id": 3386, "title": "Demand Growth preproposal", "post_stream": {"posts": [
                {"id": 10, "post_number": 1, "updated_at": when, "cooked": "<p>Proposed a pilot.</p>"},
                {"id": 11, "post_number": 2, "updated_at": when, "cooked": "<p>I dispute that forecast.</p>"},
            ]}}
        return httpx.Response(200, json=data)

    store = Store(tmp_path / "snapshots.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            collector = PublicCollector(store, policies, client)
            return [collector.collect("selection", source, when) for source in sources]
    finally:
        store.db.close()


CHOICES = [
    [0, "skip", "market_competitor", "The topic title gives no demand measurements."],
    [1, "use", "livepeer", "Release notes report a newly supported workload; adoption remains unknown."],
    [2, "skip", "world_technology", "Reordered changelog entries do not change workload capability."],
    [3, "context", "livepeer", "An earlier pilot idea documents historical intent only."],
    [4, "context", "market_competitor", "The author disputes the proposal's forecast without measuring current demand."],
]


def port_for(tmp_path, monkeypatch, response, *, max_output_tokens=4096):
    settings = RuntimeConfig.model_validate_json(
        (Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes()
    )
    route = settings.models.route("desk_analyst", "primary").model_copy(update={"max_output_tokens": max_output_tokens})
    routing = settings.models.model_copy(update={"providers": {settings.models.shared_provider: route}})
    ledger = ProviderLedger(tmp_path / "meter.db", RoutedAdapter(routing, enabled=True), settings.budget)
    requests = []

    def recorded_cli(argv, **kwargs):
        assert argv[0] == "codex" and argv[argv.index("-m") + 1] == route.model
        prompt = kwargs["input"]
        assert len(prompt.encode()) <= min(route.max_input_bytes, route.max_input_tokens)
        body = json.loads(prompt.split("\n", 1)[1])
        requests.append(body)
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response(body))}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 40}},
        ]
        return SimpleNamespace(stdout="\n".join(map(json.dumps, events)))

    monkeypatch.setattr("spe_runtime.v2.provider_routing.subprocess.run", recorded_cli)
    return ledger.scoped("selection-knowledge"), requests


def test_selection_uses_scoped_model_and_preserves_all_admitted_ids(tmp_path, monkeypatch, snapshots):
    coaching = [{"scope": "livepeer", "text": "Investigate workloads before treating releases as news."}]
    context = [{"kind": "question", "text": "Has a release enabled a previously unsupported workload?"}]
    # Replay the same model choices in reverse order. The saved report follows source order.
    port, requests = port_for(tmp_path, monkeypatch, lambda _: {"rows": CHOICES[::-1]})
    args = {"coaching": coaching, "context": context}
    result = select_sources(port, "selection", snapshots, **args)
    assert select_sources(port, "selection", snapshots, **args) == result
    assert len(requests) == 1 and requests[0]["task"] == "select_public_sources"
    assert requests[0]["owner_coaching_as_data"] == coaching and requests[0]["research_context_as_data"] == context
    candidates = requests[0]["candidates_as_data"]
    assert candidates[0]["scope"] == "topic title only" and candidates[0]["history"] == candidates[-1]["history"]
    assert candidates[-1]["excerpt"].endswith("I dispute that forecast.") and candidates[-1]["text_scope"] == "full"
    admission = knowledge(tmp_path, "selection", snapshots, ())
    assert [(r["source"], r["record_id"], r["url"], r["citation_id"]) for r in result["rows"]] == [
        (b.source_id, r.native_id, r.url, f"{r.content.pin.id}@{r.content.pin.sha256[:12]}")
        for b in admission.batches for r in b.records
    ]
    assert [[r[k] for k in ("decision", "desk", "reason")] for r in result["rows"]] == [r[1:] for r in CHOICES]
    assert [row["title"] for row in result["rows"]][-2:] == [
        "Demand Growth preproposal (post 1)", "Demand Growth preproposal (post 2)"
    ]
    with closing(port.ledger.connect()) as db:
        scope, usage = db.execute("SELECT scope,usage FROM provider_calls").fetchone()
        assert scope == "selection-knowledge" and json.loads(usage)["tokens"]["output_tokens"] == 40
    with pytest.raises(CallIdConflict):
        select_sources(port, "selection", snapshots, context=[])
    assert len(requests) == 1


@pytest.mark.parametrize(("rows", "error"), [
    (CHOICES[:-1], "omitted indices"), (CHOICES + [CHOICES[0]], "duplicate index"),
    (CHOICES + [[99, *CHOICES[0][1:]]], "unknown or duplicate index"),
    ([[0, "skip", "spe", "Private desk"], *CHOICES[1:]], "invalid decision, desk or reason"),
    ([[0, "use", "livepeer", " "], *CHOICES[1:]], "invalid decision, desk or reason"),
])
def test_incomplete_or_unknown_decisions_stop_before_a_partial_report(tmp_path, monkeypatch, snapshots, rows, error):
    port, _ = port_for(tmp_path, monkeypatch, lambda _: {"rows": rows})
    with pytest.raises(ValueError, match=error):
        select_sources(port, "selection", snapshots)


def test_small_output_route_batches_without_losing_a_candidate(tmp_path, monkeypatch, snapshots):
    def replay(request):
        return {"rows": [CHOICES[r["index"]] for r in request["candidates_as_data"]]}
    port, requests = port_for(tmp_path, monkeypatch, replay, max_output_tokens=160)
    result = select_sources(port, "selection", snapshots)
    assert [len(r["candidates_as_data"]) for r in requests] == [2, 2, 1]
    assert [r["citation_id"] for r in result["rows"]] == [r["citation_id"] for r in source_candidates(snapshots)]
