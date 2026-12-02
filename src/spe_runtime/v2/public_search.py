"""Search and read public records through fixed, anonymous service APIs."""

import base64
import json
import re
from time import monotonic
from urllib.parse import quote, urlsplit

import httpx

from ..contracts import redact, safe_url
from ..source_feeds import plain
from . import ted_search
from .operator_intake import credential_like

ENDPOINTS = {
    "hn": "https://hn.algolia.com/api/v1/search",
    "github": "https://api.github.com/search/repositories",
    "crossref": "https://api.crossref.org/works",
    "ted": ted_search.ENDPOINT,
}
ENGINES = tuple(ENDPOINTS)
MAX_HITS = 5
MAX_BYTES = 512 * 1024
MAX_SOURCE_TEXT = 4000
_PUBLIC_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.ASCII)


class PublicSearchError(RuntimeError):
    """The search service did not deliver a complete, readable response."""


def validate_query(query: str) -> str:
    """Accept a short public topic. The caller must derive it from public inputs only."""
    if isinstance(query, str):
        query = query.strip(" ")
        if (2 <= len(query) <= 160 and any(c.isalpha() for c in query)
                and all(c.isalnum() or c in " +-" for c in query)
                and not credential_like(query) and redact(query) == query):
            return query
    raise ValueError("Use a short public search topic made of words, numbers, spaces, hyphens or plus signs.")


def _eligible_url(url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"""[\s\x00-\x1f\x7f<>"\\]""", url):
        return False
    try:
        if safe_url(url) != url or credential_like(url):
            return False
        parts = urlsplit(url)
        host = parts.hostname
        return (parts.netloc.lower() in {host, f"{host}:443"} and _PUBLIC_HOST.fullmatch(host) is not None
                and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa",
                                       ".invalid", ".test", ".example", ".onion")))
    except ValueError:
        return False


def _results(engine, body):
    if engine == "hn":
        hits = body["hits"]
    elif engine == "github":
        if body["incomplete_results"] is not False:
            raise PublicSearchError("GitHub reported an incomplete search.")
        hits = body["items"]
    else:
        if body["status"] != "ok":
            raise PublicSearchError("Crossref reported an unsuccessful search.")
        hits = body["message"]["items"]
    if not isinstance(hits, list):
        raise TypeError("invalid result list")

    leads = []
    for hit in hits[:MAX_HITS]:
        if not isinstance(hit, dict):
            raise TypeError("invalid search hit")
        if engine == "hn":
            url, title, snippet = hit.get("url"), hit["title"], hit.get("story_text")
            # Text submissions often have no outbound URL. Cite the author's story.
            if not url and snippet and re.fullmatch(r"[1-9][0-9]{0,11}", str(hit.get("objectID", ""))):
                url = f"https://hn.algolia.com/api/v1/items/{hit['objectID']}"
        elif engine == "github":
            url, title, snippet = hit["html_url"], hit["full_name"], hit.get("description")
        else:
            titles = hit.get("title") or []
            if not isinstance(titles, list):
                raise ValueError("invalid Crossref title")
            url, title, snippet = hit["URL"], next(iter(titles), ""), hit.get("abstract")
        if not _eligible_url(url) or not isinstance(title, str):
            continue
        title = plain(title)[:240]
        if title:
            leads.append({"url": url, "title": title, "snippet": plain(snippet or "")[:700]})
    return leads


def _api_record(engine, endpoint, params=None, *, payload=None):
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "SPE-public-research"}
    deadline = monotonic() + 20
    try:
        with (
            httpx.Client(timeout=20, follow_redirects=False, trust_env=False, headers=headers) as client,
            client.stream("GET" if payload is None else "POST", endpoint, params=params, json=payload) as response,
        ):
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if monotonic() > deadline:
                    raise PublicSearchError(f"{engine} response took too long.")
                if len(data) + len(chunk) > MAX_BYTES:
                    raise PublicSearchError(f"{engine} search exceeded the response size limit.")
                data.extend(chunk)
        return json.loads(data)
    except httpx.HTTPStatusError as error:
        raise PublicSearchError(f"{engine} returned HTTP {error.response.status_code}.") from None
    except httpx.HTTPError:
        raise PublicSearchError(f"{engine} search could not be read.") from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise PublicSearchError(f"{engine} returned invalid search data.") from None


def search_public(engine: str, query: str) -> list[dict[str, str]]:
    query = validate_query(query)
    if engine not in ENGINES:
        raise ValueError("Unknown public search engine.")
    try:
        if engine == "ted":
            return ted_search.search(_api_record, query, MAX_HITS)
        params = {
            "hn": {"query": query, "tags": "story", "hitsPerPage": MAX_HITS},
            "github": {"q": query, "per_page": MAX_HITS},
            "crossref": {"query.bibliographic": query, "rows": MAX_HITS, "select": "URL,title,abstract"},
        }[engine]
        return _results(engine, _api_record(engine, ENDPOINTS[engine], params))
    except (ValueError, KeyError, TypeError, RecursionError):
        raise PublicSearchError(f"{engine} returned invalid search data.") from None


def read_discovery_lead(lead: dict) -> dict:
    """Read a retained public lead. Index snippets and titles never substitute for source text."""
    url = lead.get("url")
    hn = (re.fullmatch(r"https://news\.ycombinator\.com/item\?id=([1-9][0-9]{0,11})", url)
          if isinstance(url, str) else None)
    if hn:
        url = f"https://hn.algolia.com/api/v1/items/{hn[1]}"
    good_url = _eligible_url(url) and redact(url) == url
    result = {"status": "unavailable", "url": url if good_url else "", "text": "",
              "reason": "No supported public source reader for this link.", "source_kind": "external_page"}
    if not good_url:
        return result
    parts = urlsplit(url)
    repo = re.fullmatch(r"/([a-zA-Z0-9][a-zA-Z0-9-]{0,38})/([a-zA-Z0-9_.-]{1,100})/?", parts.path)
    doi = re.fullmatch(r"/(10\.[0-9]{4,9}/[-a-zA-Z0-9._;()/+:]+)", parts.path)
    story = re.fullmatch(r"/api/v1/items/([1-9][0-9]{0,11})", parts.path)
    try:
        if notice := ted_search.NOTICE_URL.fullmatch(url):
            result["source_kind"] = "ted_notice"
            citation = url
            text = ted_search.read(_api_record, url, notice[1])
        elif parts.hostname == "github.com" and repo and repo[2] not in {".", ".."}:
            result["source_kind"] = "github_readme"
            name = f"{repo[1]}/{repo[2]}"
            data = _api_record("github", f"https://api.github.com/repos/{name}/readme")
            citation = data["html_url"]
            if (data["type"] != "file" or data["encoding"] != "base64" or not _eligible_url(citation)
                    or not citation.lower().startswith(f"https://github.com/{name.lower()}/blob/")):
                raise ValueError
            text = base64.b64decode("".join(data["content"].split()), validate=True).decode("utf-8-sig")
        elif parts.hostname in {"doi.org", "dx.doi.org"} and doi and not {".", ".."} & set(doi[1].split("/")):
            result["source_kind"] = "crossref_abstract"
            data = _api_record("crossref", "https://api.crossref.org/works/" + quote(doi[1], safe="/"))
            record = data["message"]
            if data["status"] != "ok" or record["DOI"].casefold() != doi[1].casefold():
                raise ValueError
            citation = "https://doi.org/" + record["DOI"]
            text = record.get("abstract")
        elif parts.hostname == "hn.algolia.com" and story:
            result["source_kind"] = "hn_story"
            citation = "https://hn.algolia.com/api/v1/items/" + story[1]
            data = _api_record("hn", citation)
            if data["id"] != int(story[1]) or data["type"] != "story" or not data.get("author"):
                raise ValueError
            text = data.get("text")
        else:
            return result
        if not isinstance(text, str) or not (text := plain(text).strip()):
            result["reason"] = "The public record contains no source text."
            return result
        text = re.sub(r"(?i)\b0x[0-9a-f]{40,64}\b", "[REDACTED]", redact(text))
        if credential_like(text) or redact(citation) != citation:
            result["reason"] = "The source contains restricted data."
            return result
        return {**result, "status": "read", "url": citation, "reason": "", "text": text[:MAX_SOURCE_TEXT]}
    except PublicSearchError as exc:
        result["reason"] = str(exc)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        result["reason"] = "The public API returned an unusable source record."
    return result
