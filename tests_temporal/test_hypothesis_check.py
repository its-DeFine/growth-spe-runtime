"""Exercise saved public snapshots and the metered routing boundary without a live model."""

import json
from pathlib import Path

import httpx
import pytest

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.hypothesis_check import _checked_answer, check_hypotheses
from spe_runtime.v2.live_inputs import observation
from spe_runtime.v2.model_port import ModelReply
from spe_runtime.v2.provider_ledger import ProviderLedger
from spe_runtime.v2.provider_routing import RoutedAdapter, usage_for
from spe_runtime.v2.runtime_config import RuntimeConfig


def test_checked_notes_bind_to_saved_quote_and_retry_uses_ledger(tmp_path, monkeypatch):
    quote = "Quartz encoding shipped in this build."
    releases = [{"id": 12, "html_url": "https://example.org/release/12", "tag_name": "v12",
                 "body": "Earlier maintenance. " * 340 + quote, "prerelease": False}]
    policy = SourcePolicy("releases", "test", "test", True, expires_at="2099-01-01T00:00:00Z")
    store = Store(tmp_path / "snapshots.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=releases))) as client:
            snapshot = PublicCollector(store, {"releases": policy}, client).collect(
                "cycle", "releases", "2026-01-01T00:00:00Z"
            )
    finally:
        store.db.close()
    (tmp_path / "content").mkdir()
    batch, _ = observation(tmp_path, snapshot)
    pin = batch.records[0].content.pin
    evidence = {"citation_id": f"{pin.id}@{pin.sha256[:12]}", "url": releases[0]["html_url"], "quote": quote}

    config = RuntimeConfig.model_validate_json(
        (Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json").read_bytes()
    )
    route = config.models.route("reviewer", "primary").model_copy(update={"max_input_bytes": 4600})
    routing = config.models.model_copy(update={"providers": {config.models.shared_provider: route}})
    provider = RoutedAdapter(routing, enabled=True)
    port = ProviderLedger(tmp_path / "calls.db", provider, config.budget).scoped("knowledge")
    hypotheses = [
        {"scope": "livepeer", "text": "Quartz encoding shipped."},
        {"scope": "market", "text": "Quartz encoding never shipped."},
        {"scope": "spe", "text": "Did Quartz encoding increase sales?"},
    ]
    reasons = ["The release records this feature.", "The announcement says it shipped.", "Sales are unknown."]
    calls = []

    def recorded(call, route, prompt):
        body = json.loads(prompt.split("\n", 1)[1])
        index = hypotheses.index(body["hypothesis_as_data"])
        assert call.role == "reviewer" and len(prompt.encode()) <= route.max_input_bytes
        assert any(row["citation_id"] == evidence["citation_id"] and row["url"] == evidence["url"]
                   and quote in row["excerpt"] for row in body["source_excerpts_as_data"])
        calls.append(call.call_id)
        answer = {"status": ("supported", "contradicted", "unresolved")[index], "reason": reasons[index],
                  "evidence": [evidence] if index != 2 else []}
        return ModelReply(output=answer, usage=usage_for(call, route, (80, 10)))

    monkeypatch.setattr(provider, "invoke_route", recorded)
    expected = [{**note, "status": status, "reason": reason, "evidence": [] if status == "unresolved" else [evidence]}
                for note, status, reason in zip(hypotheses, ("supported", "contradicted", "unresolved"), reasons)]
    assert check_hypotheses(port, "cycle", [snapshot], hypotheses) == expected
    assert check_hypotheses(port, "cycle", [snapshot], hypotheses) == expected
    assert len(set(calls)) == len(calls) == 3


def test_empty_and_nonexported_notes_never_call_or_read_sources():
    assert check_hypotheses(None, "cycle", None, []) == []
    for bad in ({"scope": "spe", "text": "Keep locally", "mode": "local"},
                {"scope": "spe", "text": "A private premise", "mode": "premise"}):
        with pytest.raises(ValueError, match="hypothes"):
            check_hypotheses(None, "cycle", None, [{"scope": "spe", "text": "Shared"}, bad])


@pytest.mark.parametrize("bad_evidence", [
    [],
    [{"citation_id": "unknown", "url": "https://example.org/a", "quote": "Quartz shipped."}],
    [{"citation_id": "a", "url": "https://example.org/b", "quote": "Quartz shipped."}],
    [{"citation_id": "a", "url": "https://example.org/a", "quote": "Pricing doubled."}],
    [{"citation_id": "a", "url": "https://example.org/a", "quote": "Quartz sold out."}],
])
def test_decisive_answers_need_exact_id_url_and_quote_in_the_same_passage(bad_evidence):
    excerpts = [{"citation_id": "a", "url": "https://example.org/a", "excerpt": "Quartz shipped."},
                {"citation_id": "b", "url": "https://example.org/b", "excerpt": "Pricing doubled."}]
    for status in ("supported", "contradicted"):
        answer = _checked_answer({"status": status, "reason": "An unmatched assertion.", "evidence": bad_evidence},
                                 excerpts)
        assert answer["status"] == "unresolved" and answer["evidence"] == []
        assert "unmatched assertion" not in answer["reason"]
