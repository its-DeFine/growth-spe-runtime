import json
from pathlib import Path

import httpx
import pytest

from spe_runtime.v2 import public_search


def transport(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **opts: client(transport=httpx.MockTransport(handler), **opts))


def test_public_lookups_return_only_provider_fields(monkeypatch):
    hn = json.loads((Path(__file__).parent / "fixtures/public-source-windows.json").read_text())["hn-video"]
    github = {"incomplete_results": False, "items": [{"full_name": "sample-org/video-tool",
              "html_url": "https://github.com/sample-org/video-tool", "description": "Sample video tool",
              "url": "https://api.github.com/repos/sample-org/video-tool"}]}
    crossref = {"status": "ok", "message": {"items": [{"title": ["Video codecs"],
                "URL": "https://doi.org/10.5555/12345678", "abstract": "<jats:p>Codec latency.</jats:p>"}]}}
    cases = [
        ("hn", hn, {"tags": "story", "query": "C++ video", "hitsPerPage": "5"},
         {"title": hn["hits"][0]["title"], "url": hn["hits"][0]["url"], "snippet": ""}),
        ("github", github, {"q": "C++ video", "per_page": "5"},
         {"title": "sample-org/video-tool", "url": "https://github.com/sample-org/video-tool",
          "snippet": "Sample video tool"}),
        ("crossref", crossref, {"query.bibliographic": "C++ video", "rows": "5", "select": "URL,title,abstract"},
         {"title": "Video codecs", "url": "https://doi.org/10.5555/12345678", "snippet": "Codec latency."}),
    ]
    responses = {public_search.ENDPOINTS[name]: (body, params) for name, body, params, _ in cases}
    seen = []

    def serve(request):
        endpoint = str(request.url.copy_with(query=None))
        body, params = responses[endpoint]
        assert request.method == "GET" and not request.content
        assert dict(request.url.params) == params
        assert not ({"authorization", "cookie", "proxy-authorization"} & set(request.headers))
        seen.append(endpoint)
        return httpx.Response(200, json=body)

    transport(monkeypatch, serve)
    for engine, _, _, expected in cases:
        assert public_search.search_public(engine, " C++ video ") == [expected]
    assert seen == list(responses)


def test_search_rejects_unsafe_inputs_and_unusable_links(monkeypatch):
    targets = ["http://example.org/a", "https://localhost/a", "https://127.0.0.1/a", "file:///x",
               "https://host.local/a", "https://user@example.org/x", "https://host.com/x?id=5",
               "https://bad\\host.com/a", "https://host.com:8000/a", "https://host.com/#title",
               "https://@host.com/path", "https://host.com:/path"]
    calls = []

    def serve(request):
        calls.append(request.url.host)
        start = (len(calls) - 1) * public_search.MAX_HITS
        chunk = targets[start:start + public_search.MAX_HITS]
        return httpx.Response(200, json={"hits": [{"title": "Source", "url": url} for url in chunk]})

    transport(monkeypatch, serve)
    for engine, query in [("unknown", "GPU inference"), ("hn", "https://example.com/"),
                          ("github", "person@example.org"), ("crossref", "two\nlines"),
                          ("hn", "Bearer abcd1234"), ("hn", "x" * 161)]:
        with pytest.raises(ValueError):
            public_search.search_public(engine, query)
    assert not calls
    assert public_search.search_public("hn", "video models") == []
    assert public_search.search_public("hn", "video codecs") == []
    assert public_search.search_public("hn", "video rendering") == []
    assert calls == ["hn.algolia.com"] * 3


def test_empty_search_and_failure_are_distinct(monkeypatch):
    responses = iter([
        httpx.Response(200, json={"items": [], "incomplete_results": False}),
        httpx.Response(302, headers={"Location": "https://other.org/landing"}),
        httpx.Response(429), httpx.Response(200, json={"items": [], "incomplete_results": True}),
        httpx.Response(200, json={"unexpected": []}), httpx.Response(200, content=b"x" * (public_search.MAX_BYTES + 1)),
    ])
    transport(monkeypatch, lambda request: next(responses))
    assert public_search.search_public("github", "video decoder") == []
    for message in ("HTTP 302", "HTTP 429", "incomplete", "invalid search data", "size limit"):
        with pytest.raises(public_search.PublicSearchError, match=message):
            public_search.search_public("github", "video decoder")
