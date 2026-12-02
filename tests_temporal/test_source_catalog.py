"""Use the public collector and its normal checkpoint path with HTTP transport replaced."""

import asyncio
import json
import sqlite3
from contextlib import closing
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from spe_runtime.public_sources import ENDPOINTS as ORIGINAL_ENDPOINTS
from spe_runtime.public_sources import parse, saved_snapshots
from spe_runtime.source_catalog import (
    DEFAULT_CATALOG,
    ECOSYSTEM_CATALOG,
    ENDPOINTS,
    GPU_MARKET_CATALOG,
    SOURCES,
    source_ids,
)
from spe_runtime.v2.live_cycle import run_cycle
from spe_runtime.v2.live_inputs import knowledge, source_rights
from spe_runtime.v2.claim_preview import Preview, controls
from spe_runtime.v2.review_form import review_page
from spe_runtime.v2.run_report import stage_snapshot
from spe_runtime.v2.source_selection import select_sources

ROOT = Path(__file__).resolve().parents[1]


def catalog_http(monkeypatch, article_response=None):
    # Synthetic responses exercise the supported formats without live requests.
    window = json.loads((ROOT / "tests_temporal/fixtures/public-source-windows.json").read_bytes())
    source_at = {url: name for name, url in ENDPOINTS.items()}
    calls = Counter()
    unavailable = {}

    def reply(request):
        source = source_at[str(request.url)]
        calls[source] += 1
        if source in unavailable:
            if unavailable[source] == "timeout":
                raise httpx.ReadTimeout("fixture timeout", request=request)
            return httpx.Response(unavailable[source], text="Private refusal body")
        if article_response and (response := article_response(source)) is not None:
            return response
        spec = SOURCES[source]
        parser = spec.get("parser", spec["kind"])
        if parser == "arxiv_datacite":
            paper = {"id": "10.48550/arxiv.1234.56789", "attributes": {
                "url": "https://arxiv.org/abs/1234.56789", "titles": [{"title": "Fictional paper"}],
                "dates": [{"date": "2026-11-01T12:00:00Z", "dateType": "Submitted"}], "descriptions": []}}
            return httpx.Response(200, json={"data": [paper]})
        if parser == "dated_blog_cards":
            return httpx.Response(200, text='<a href="/blog/fixture"><time datetime="2026-11-01T12:00:00Z">'
                                            '</time><h3>Fictional article</h3></a>')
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
    return calls, unavailable


def test_collect_only_pins_the_feed_set_and_retries_only_the_missing_feed(tmp_path, monkeypatch):
    calls, unavailable = catalog_http(monkeypatch)
    settings = json.loads((ROOT / "deploy/local-live/runtime.json").read_bytes())
    config = tmp_path / "runtime.json"
    assert settings["source_catalog"] == GPU_MARKET_CATALOG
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
    unavailable["arxiv"] = 503
    with pytest.raises(ValueError, match="arxiv"):
        asyncio.run(run_cycle(config, collect_only=True))
    wide = json.loads((wide_state / "current.json").read_bytes())
    assert wide["source_catalog"] == ECOSYSTEM_CATALOG
    assert len(calls) == 25
    with pytest.raises(ValueError, match="incomplete"):
        saved_snapshots(wide_state, wide["cycle"], ECOSYSTEM_CATALOG)

    # The new profile is configured, but this unfinished cycle still owns its original 25.
    calls.clear()
    unavailable.clear()
    config.write_text(json.dumps({**settings, "state_dir": "wide", "source_catalog": GPU_MARKET_CATALOG}))
    asyncio.run(run_cycle(config, collect_only=True))
    assert calls == {"arxiv": 1}
    saved = {s["source"]: s for s in saved_snapshots(wide_state, wide["cycle"], ECOSYSTEM_CATALOG)}
    assert tuple(saved) == source_ids(ECOSYSTEM_CATALOG)
    assert source_rights(ECOSYSTEM_CATALOG).sha256 == "fc89d2a0ad9751c8a13113885671c3cdeec7ef09726d574fecbabe1961041023"
    assert Counter(SOURCES[s]["desk"] for s in saved) == {"livepeer": 9, "market_competitor": 13, "world_technology": 3}
    assert saved["hn-video"]["records"][0]["record_id"] == "202"
    assert len(saved["runpod"]["records"]) == len(saved["venice"]["records"]) == 2
    assert "$0.25" in saved["venice"]["records"][0]["text"]
    assert saved["venice"]["records"][0]["policy_revision"] != original[0]["records"][0]["policy_revision"]
    assert saved_snapshots(state, current["cycle"]) == original

    # The real host received a 403 for an editorial feed and timed out on DataCite.
    gpu = tmp_path / "gpu"
    config.write_text(json.dumps({**settings, "state_dir": "gpu", "source_catalog": GPU_MARKET_CATALOG}))
    unavailable.update({"hpcwire-gpu": "timeout", "arxiv-video-serving": "timeout"})
    with pytest.raises(ValueError, match="arxiv-video-serving"):
        asyncio.run(run_cycle(config, collect_only=True))
    cycle = json.loads((gpu / "current.json").read_bytes())["cycle"]

    def checkpoints():
        with closing(sqlite3.connect(gpu / "public-sources.db")) as db:
            rows = dict(db.execute("SELECT source,body FROM public_snapshots WHERE operation=?", (cycle,)))
            return rows, dict(db.execute("SELECT source,sequence FROM public_heads"))

    successful, original_heads = checkpoints()
    assert len(successful) == len(original_heads) == 29
    unavailable["hpcwire-gpu"] = 403
    calls.clear()
    with pytest.raises(ValueError, match="arxiv-video-serving") as partial:
        asyncio.run(run_cycle(config, collect_only=True))
    assert "hpcwire-gpu" not in str(partial.value)
    assert calls == {"arxiv-video-serving": 1, "hpcwire-gpu": 1}
    first, heads = checkpoints()
    assert all(first[k] == v for k, v in successful.items()) and heads == original_heads
    assert len(first) == 30 and len(heads) == 29 and "hpcwire-gpu" not in heads
    calls.clear()
    unavailable.pop("arxiv-video-serving")
    asyncio.run(run_cycle(config, collect_only=True))
    assert calls == {"arxiv-video-serving": 1}
    later, later_heads = checkpoints()
    assert all(later[k] == v for k, v in first.items())
    assert later_heads == {**heads, "arxiv-video-serving": 1}
    daily = saved_snapshots(gpu, cycle, GPU_MARKET_CATALOG)
    denied, = [s for s in daily if s["coverage"] == "unavailable"]
    assert denied["source"] == "hpcwire-gpu" and denied["http_status"] == 403
    assert denied["records"] == denied["provenance"] == [] and "response_sha256" not in denied
    assert "Private refusal body" not in json.dumps(denied)

    def choose(role, request, **kwargs):
        return SimpleNamespace(output={"rows": [[r["index"], "context", "world_technology", "Background."]
                                                for r in request["candidates_as_data"]]})

    selected = select_sources(SimpleNamespace(call=choose), cycle, daily)
    assert selected["unavailable_sources"] == [{"source": "hpcwire-gpu", "http_status": 403}]
    assert all(row["source"] != "hpcwire-gpu" for row in selected["rows"])
    admission = knowledge(gpu, cycle, daily, (), selection=selected, source_catalog=GPU_MARKET_CATALOG)
    gap, = [b for b in admission.batches if b.coverage.status == "unavailable"]
    assert gap.source_id == "hpcwire-gpu" and gap.records == [] and gap.cursor_after is None
    assert [error.class_ for error in gap.errors] == ["HTTP 403"]
    assert not any(f.fact_id.startswith("observation:hpcwire-gpu:") for f in admission.source_facts)
    assert stage_snapshot("knowledge", {"intake": admission.batches}, None)["gaps"] == gap.coverage.missing
    preview = Preview.load(config)
    token, draft, proposals, summary = preview.current()
    preview_html = controls(preview, token, draft.choices, proposals, summary)
    page = SimpleNamespace(draft_fields={}, admission=admission, subject=admission.prior_edition, research=None,
                           draft_notice="", state={}, pending={"run": cycle}, items={}, artifact_click=False,
                           config=config)
    for html in (preview_html, review_page(page)):
        assert "hpcwire-gpu" in html and "HTTP 403" in html and "Private refusal body" not in html

    # In a new cycle an unavailable required source still blocks, even for the same status.
    unavailable.update({"docs": 403, "hpcwire-gpu": 503})
    config.write_text(json.dumps({**settings, "state_dir": "required", "source_catalog": GPU_MARKET_CATALOG}))
    with pytest.raises(ValueError) as required:
        asyncio.run(run_cycle(config, collect_only=True))
    assert "docs (403)" in str(required.value) and "hpcwire-gpu (503)" in str(required.value)


def test_daily_catalog_collects_targeted_article_sources_without_changing_the_old_catalog():
    daily = source_ids(GPU_MARKET_CATALOG)
    old = source_ids(ECOSYSTEM_CATALOG)
    assert set(old) - set(daily) == {"arxiv"}
    new = {name: SOURCES[name]["review_category"] for name in daily if name not in old}
    assert new == {
        "arxiv-serving": "Research papers", "arxiv-video-serving": "Research papers",
        "akash-news": "Competitor news", "coreweave-news": "Competitor news",
        "silicondata-market": "GPU market", "hpcwire-gpu": "GPU market", "amd-news": "GPU market",
    }
    for source in ("arxiv-serving", "arxiv-video-serving"):
        query = httpx.URL(ENDPOINTS[source]).params
        assert query["prefix"] == "10.48550" and query["sort"] == "-created"
        assert "descriptions.description:(GPU OR GPUs)" in query["query"]
        assert "latency OR throughput" in query["query"]
    assert "titles.title:video" in httpx.URL(ENDPOINTS["arxiv-video-serving"]).params["query"]
    assert httpx.URL(ENDPOINTS["hpcwire-gpu"]).params["post_type"] == "post"


def test_article_provenance_from_publisher_responses():
    # Relevant fields from the Dec 2 article listings. DataCite indexes the arXiv deposit.
    doi = "10.48550/arxiv.2611.23226"
    entry = {
        "id": doi,
        "attributes": {
            "titles": [{"title": "FastFrames: Video Generation at Interactive Latency"}],
            "url": "https://arxiv.org/abs/2611.23226",
            "descriptions": [],
            "dates": [
                {"date": "2026-11-17T18:59:13Z", "dateType": "Submitted", "dateInformation": "v1"},
                {"date": "2026-11-26T08:16:07Z", "dateType": "Submitted", "dateInformation": "v2"},
                {"date": "2026-11-30T02:18:19Z", "dateType": "Updated", "dateInformation": "v2"},
                {"date": "2026-11", "dateType": "Available", "dateInformation": "v1"},
            ],
        },
    }
    paper, = parse("arxiv-video-serving", json.dumps({"data": [entry]}).encode())
    assert paper["url"] == entry["attributes"]["url"]
    assert paper["source_updated_at"] == "2026-11-26T08:16:07Z"
    assert paper["native_revision"] == {"doi": doi, "first_submitted_at": "2026-11-17T18:59:13Z"}
    entry["attributes"]["url"] = "https://arxiv.org/abs/2611.41045"
    with pytest.raises(ValueError, match="arXiv article"):
        parse("arxiv-serving", json.dumps({"data": [entry]}).encode())

    # Both official blog listings use linked headings. Akash supplies an ISO day,
    # Silicon Data prints its byline and day together. A navigation link has neither.
    akash = b'<a href="/blog/">Blog</a><a href="/blog/introducing-akash-compute-forwards"><span>' \
            b'<time datetime="2026-11-17T00:00:00.000Z"> Nov 17, 2026 </time></span>' \
            b'<h3> Introducing Akash Compute Forwards: A Forward Market for the GPU-Hour </h3></a>'
    post, = parse("akash-news", akash)
    assert post["url"] == "https://akash.network/blog/introducing-akash-compute-forwards"
    assert post["source_updated_at"] == "2026-11-17T00:00:00.000Z"
    silicon = ('<a href="/blog/gpu-rents-outrun-forward-curve-h100-b200">'
               '<p>Steve Hou<!-- --> • <!-- -->Dec 1, 2026</p>'
               '<h3>GPU Rents Have Outrun Their Own Forward Curve for a Year</h3></a>')
    article, = parse("silicondata-market", silicon.encode())
    assert article["url"].endswith("/blog/gpu-rents-outrun-forward-curve-h100-b200")
    assert article["source_updated_at"] == "2026-12-01T00:00:00+00:00"
    assert article["text"] == "GPU Rents Have Outrun Their Own Forward Curve for a Year"


def test_competitor_category_contains_article_evidence_from_multiple_publishers():
    # Excerpts from the first articles in the Dec 2 publisher responses. IR feeds
    # in the same window supplied only titles and cannot support an article claim.
    entries = {
        "coreweave": (
            "Introducing SUNK: A Slurm on Kubernetes Implementation for HPC and Large Scale AI",
            "https://wf.coreweave.com/blog/sunk-slurm-on-kubernetes-implementations",
            "Tue, 01 Dec 2026 15:46:03 GMT",
            "CoreWeave's SUNK, a Slurm on Kubernetes implementation, simplifies running HPC and large-scale AI workloads",
        ),
        "together": (
            "Distilling Kimi-K3.1-Pro into Qwen3.8-27B: Teaching a model a new language",
            "https://www.together.ai/blog/distilling-kimi-into-qwen",
            "Thu, 26 Nov 2026 00:00:00 GMT",
            "Qwen3.8-27B answered in Thai when asked for Lao.",
        ),
    }
    for source, (title, link, date, body) in entries.items():
        assert source in source_ids(GPU_MARKET_CATALOG)
        assert SOURCES[source]["review_category"] == "Competitor news"
        raw = (f"<rss><channel><item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate>"
               f"<description>{body}</description></item></channel></rss>")
        article, = parse(source, raw.encode())
        assert article["url"] == link and article["source_updated_at"]
        assert article["text"].splitlines() == [title, body]
