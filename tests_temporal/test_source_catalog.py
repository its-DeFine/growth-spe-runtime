"""Use the public collector and its normal checkpoint path with HTTP transport replaced."""

import asyncio
import json
from collections import Counter
from pathlib import Path

import httpx
import pytest

from spe_runtime.public_sources import ENDPOINTS as ORIGINAL_ENDPOINTS
from spe_runtime.public_sources import saved_snapshots
from spe_runtime.source_catalog import DEFAULT_CATALOG, ECOSYSTEM_CATALOG, ENDPOINTS, SOURCES
from spe_runtime.v2.live_cycle import run_cycle

ROOT = Path(__file__).resolve().parents[1]


def test_collect_only_pins_the_feed_set_and_retries_only_the_missing_feed(tmp_path, monkeypatch):
    # Synthetic responses exercise the supported formats without live requests.
    window = json.loads((ROOT / "tests_temporal/fixtures/public-source-windows.json").read_bytes())
    source_at = {url: name for name, url in ENDPOINTS.items()}
    calls = Counter()
    unavailable = set()

    def reply(request):
        source = source_at[str(request.url)]
        calls[source] += 1
        if source in unavailable:
            return httpx.Response(503)
        spec = SOURCES[source]
        parser = spec.get("parser", spec["kind"])
        if parser == "github_releases":
            return httpx.Response(200, json=window["releases"])
        if parser == "hn_stories":
            return httpx.Response(200, json=window["hn-video"])
        if parser == "venice_models":
            return httpx.Response(200, json=window["venice"])
        if parser == "rss":
            items = "".join(window["runpod"])
            return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")
        if parser == "atom":
            entry = '<entry><title>Fixture</title><link href="https://example.org/blog"/></entry>'
            return httpx.Response(200, text=f'<feed xmlns="http://www.w3.org/2005/Atom">{entry}</feed>')
        if parser == "aethir_articles":
            return httpx.Response(200, text='<a href="/blog-posts/fixture"><span>Fixture</span></a>')
        if parser == "lambda_prices":
            table = "<tr><th>Plan</th><th>PRICE/GPU/HR*</th></tr><tr><td>HGX B200</td><td>$9.86</td></tr>"
            return httpx.Response(200, text=f"<table>{table}</table>")
        if parser == "docs_index":
            return httpx.Response(200, text="Fixture pipeline documentation")
        if parser == "forum_topics":
            return httpx.Response(200, json={"topic_list": {"topics": [{"id": 1, "title": "Fixture"}]}})
        if parser == "forum_posts":
            post = {"id": 1, "post_number": 1, "cooked": "<p>Fixture</p>"}
            return httpx.Response(200, json={"id": 1, "title": "Fixture", "post_stream": {"posts": [post]}})
        assert parser == "jsonrpc"
        method = json.loads(request.content)["method"]
        result = "0xa4b1" if method == "eth_chainId" else {"hash": "0x1", "number": "0x1", "timestamp": "0x1"}
        return httpx.Response(200, json={"id": 1, "result": result})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    settings = json.loads((ROOT / "deploy/local-live/runtime.json").read_bytes())
    config = tmp_path / "runtime.json"
    assert settings["source_catalog"] == ECOSYSTEM_CATALOG
    # Exercise a narrow enrollment explicitly. Existing cycles retain its frozen set of feeds.
    config.write_text(json.dumps({**settings, "source_catalog": DEFAULT_CATALOG}))
    state = tmp_path / settings["state_dir"]
    asyncio.run(run_cycle(config, collect_only=True))
    current = json.loads((state / "current.json").read_bytes())
    original = saved_snapshots(state, current["cycle"])
    assert list(ORIGINAL_ENDPOINTS) == [s["source"] for s in original]
    assert set(calls) == set(ORIGINAL_ENDPOINTS) and len(calls) == 7

    # Before catalog selection existed, the stored checkpoint had no catalog key.
    current.pop("source_catalog", None)
    (state / "current.json").write_text(json.dumps(current))
    config.write_text(json.dumps({**settings, "source_catalog": ECOSYSTEM_CATALOG}))
    calls.clear()
    asyncio.run(run_cycle(config, collect_only=True))
    assert calls == {} and saved_snapshots(state, current["cycle"]) == original

    # A separate, explicitly opted-in cycle requests the wider sources.
    wide_state = tmp_path / "wide"
    config.write_text(json.dumps({**settings, "state_dir": "wide", "source_catalog": ECOSYSTEM_CATALOG}))
    unavailable.add("arxiv")
    with pytest.raises(ValueError, match="arxiv"):
        asyncio.run(run_cycle(config, collect_only=True))
    wide = json.loads((wide_state / "current.json").read_bytes())
    assert wide["source_catalog"] == ECOSYSTEM_CATALOG
    assert len(calls) == 25
    with pytest.raises(ValueError, match="incomplete"):
        saved_snapshots(wide_state, wide["cycle"], ECOSYSTEM_CATALOG)

    # The next config selects seven; the active partial cycle still owns its original 25.
    calls.clear()
    unavailable.clear()
    config.write_text(json.dumps({**settings, "state_dir": "wide", "source_catalog": DEFAULT_CATALOG}))
    asyncio.run(run_cycle(config, collect_only=True))
    assert calls == {"arxiv": 1}
    saved = {s["source"]: s for s in saved_snapshots(wide_state, wide["cycle"], ECOSYSTEM_CATALOG)}
    assert set(saved) == set(ENDPOINTS)
    assert Counter(SOURCES[s]["desk"] for s in saved) == {"livepeer": 9, "market_competitor": 13, "world_technology": 3}
    assert saved["hn-video"]["records"][0]["record_id"] == "202"
    assert len(saved["runpod"]["records"]) == len(saved["venice"]["records"]) == 2
    assert "$0.25" in saved["venice"]["records"][0]["text"]
    assert saved["venice"]["records"][0]["policy_revision"] != original[0]["records"][0]["policy_revision"]
    assert saved_snapshots(state, current["cycle"]) == original
