import json
from base64 import b64encode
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


def test_retained_leads_read_the_original_public_record(monkeypatch):
    # Fields and brief excerpts from the actual public records at the three API URLs below.
    github = "https://github.com/livepeer/stream-tester"
    readme = github + "/blob/master/README.md"
    doi = "10.61336/bn5zm292"
    hn = "https://hn.algolia.com/api/v1/items/2262748"
    data = {
        "https://api.github.com/repos/livepeer/stream-tester/readme": {
            "type": "file", "encoding": "base64", "html_url": readme, "path": "README.md",
            "content": b64encode(b"# Stream tester").decode()},
        "https://api.crossref.org/works/" + doi: {"status": "ok", "message": {
            "DOI": doi, "URL": "https://doi.org/" + doi, "abstract": "<jats:p>Digital payment systems</jats:p>"}},
        hn: {"type": "story", "id": 2262748, "author": "auston", "text": "Last September I started",
             "children": [{"text": "A comment by a different person"}]},
    }
    fetched = []

    def read(request):
        fetched.append(str(request.url))
        assert request.method == "GET" and not ({"authorization", "cookie"} & set(request.headers))
        return httpx.Response(200, json=data[str(request.url)])

    transport(monkeypatch, read)
    for url, citation, kind, text in [
        (github, readme, "github_readme", "# Stream tester"),
        ("https://doi.org/" + doi, "https://doi.org/" + doi, "crossref_abstract", "Digital payment systems"),
        (hn, hn, "hn_story", "Last September I started"),
    ]:
        result = public_search.read_discovery_lead({"url": url, "title": "Public result", "snippet": "Index only"})
        assert result == {"status": "read", "url": citation, "source_kind": kind, "text": text, "reason": ""}
    assert fetched == list(data)
    hn_post = {"objectID": "2262748", "url": None, "title": "Tell HN: live streaming", "story_text": "By the author"}
    assert public_search._results("hn", {"hits": [hn_post]})[0]["url"] == hn
    linked = {**hn_post, "url": "https://livepeer.com"}
    assert public_search._results("hn", {"hits": [linked]})[0]["url"] == linked["url"]


def test_lead_reader_keeps_unread_pages_as_leads(monkeypatch):
    calls = []

    def read(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": "https://example.org/private"})
        if len(calls) == 2:
            return httpx.Response(200, json={"id": 1, "type": "story", "author": "person", "text": None})
        return httpx.Response(200, content=b"x" * (public_search.MAX_BYTES + 1))

    transport(monkeypatch, read)
    assert public_search._eligible_url("https://example.org/team/project")
    for url in ["https://livepeer.com", "https://github.com/../local", "https://127.0.0.1/private",
                "https://github.com.evil.com/team/project", "https://user:pass@example.org/team/project",
                "https://doi.org/10.61336/bn5zm292", "https://hn.algolia.com/api/v1/items/1",
                "https://github.com/livepeer/stream-tester"]:
        result = public_search.read_discovery_lead({"url": url, "title": "A title", "snippet": "Never use this"})
        assert result["status"] == "unavailable" and result["text"] == "" and result["reason"]
    assert calls == ["https://api.crossref.org/works/10.61336/bn5zm292",
                     "https://hn.algolia.com/api/v1/items/1", "https://api.github.com/repos/livepeer/stream-tester/readme"]


def test_lead_excerpt_is_plain_redacted_bounded_and_tied_to_the_item(monkeypatch):
    item = {"id": 2262748, "type": "story", "author": "auston"}
    address = "0x" + "1" * 40
    content = f"<script>hidden()</script><p>Contact researcher@example.org {address}.</p>" + " data" * 950
    replies = iter([{**item, "text": content}, {**item, "id": 10, "text": "Wrong item"}])
    transport(monkeypatch, lambda request: httpx.Response(200, json=next(replies)))
    lead = {"url": "https://news.ycombinator.com/item?id=2262748"}
    text = public_search.read_discovery_lead(lead)["text"]
    assert len(text) == public_search.MAX_SOURCE_TEXT
    assert text.startswith("Contact [EMAIL] [REDACTED].") and "hidden()" not in text
    assert public_search.read_discovery_lead(lead)["status"] == "unavailable"
