"""Look up public leads on three fixed, anonymous search APIs. Never fetch a returned URL."""

import json
import re
from urllib.parse import urlsplit

import httpx

from ..contracts import redact, safe_url
from ..source_feeds import plain
from .operator_intake import credential_like

ENDPOINTS = {
    "hn": "https://hn.algolia.com/api/v1/search",
    "github": "https://api.github.com/search/repositories",
    "crossref": "https://api.crossref.org/works",
}
ENGINES = tuple(ENDPOINTS)
MAX_HITS = 5
MAX_BYTES = 512 * 1024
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


def search_public(engine: str, query: str) -> list[dict[str, str]]:
    query = validate_query(query)
    if engine not in ENGINES:
        raise ValueError("Unknown public search engine.")
    params = {
        "hn": {"query": query, "tags": "story", "hitsPerPage": MAX_HITS},
        "github": {"q": query, "per_page": MAX_HITS},
        "crossref": {"query.bibliographic": query, "rows": MAX_HITS, "select": "URL,title,abstract"},
    }[engine]
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "SPE-public-research"}
    try:
        with (
            httpx.Client(timeout=20, follow_redirects=False, trust_env=False, headers=headers) as client,
            client.stream("GET", ENDPOINTS[engine], params=params) as response,
        ):
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise PublicSearchError(f"{engine} search exceeded the response size limit.")
                data.extend(chunk)
        return _results(engine, json.loads(data))
    except httpx.HTTPStatusError as error:
        raise PublicSearchError(f"{engine} returned HTTP {error.response.status_code}.") from None
    except httpx.HTTPError:
        raise PublicSearchError(f"{engine} search could not be read.") from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise PublicSearchError(f"{engine} returned invalid search data.") from None
