"""Bounded public snapshots. Fixed endpoints, no credentials, redirects or source-driven tools."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from html.parser import HTMLParser
from itertools import islice

import httpx

from .contracts import canonical, digest, instant, redact, safe_url
from .source_catalog import DEFAULT_CATALOG, LEGACY_SOURCES, SOURCES, source_ids
from .source_catalog import ENDPOINTS as CATALOG_ENDPOINTS
from .source_feeds import project

# Existing callers, including the original one-shot host, request these seven feeds.
ENDPOINTS = {name: CATALOG_ENDPOINTS[name] for name in LEGACY_SOURCES}
MAX_BYTES = 2_000_000


def request(client, source, method="GET", payload=None):
    with client.stream(method, CATALOG_ENDPOINTS[source], json=payload) as response:
        response.raise_for_status()
        if response.is_redirect:
            raise ValueError("redirect not allowed")
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError("public snapshot exceeds byte budget")
        return bytes(data), {
            k: response.headers[k] for k in ("etag", "last-modified", "date") if k in response.headers
        }


def rpc(client, method, params):
    if method not in {"eth_chainId", "eth_getBlockByNumber"}:
        raise ValueError("unapproved RPC method")
    raw, headers = request(
        client, "chain", "POST", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )
    result = json.loads(raw)
    if result.get("id") != 1 or "error" in result or result.get("result") is None:
        raise ValueError("RPC result absent")
    return result["result"], raw, headers


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def parse(source, raw):
    """Return bounded excerpts and source-native revision fields; absence is NOT a deletion."""
    if source.startswith("forum-"):
        topic = json.loads(raw)
        result = []
        for post in topic["post_stream"]["posts"][:20]:
            parser = PlainText()
            parser.feed(post["cooked"])
            stamp = post.get("updated_at", post.get("created_at"))
            result.append(
                {
                    "id": str(post["id"]),
                    "url": f"https://forum.livepeer.org/t/{topic['id']}/{post['post_number']}",
                    "text": f"{topic['title']} | source updated {stamp}\n" + " ".join(parser.parts)[:8000],
                    "source_updated_at": stamp,
                    "native_revision": {
                        "topic_id": topic["id"],
                        "post_number": post["post_number"],
                        "version": post.get("version"),
                        "topic_posts_count": topic.get("posts_count"),
                        "fetched_posts": len(topic["post_stream"]["posts"]),
                    },
                }
            )
        return result
    if source == "forum":
        topics = json.loads(raw)["topic_list"]["topics"]
        return [
            {
                "id": str(t["id"]),
                "url": f"https://forum.livepeer.org/t/{t['id']}",
                "text": t["title"],
                "source_updated_at": t.get("last_posted_at"),
                "native_revision": {
                    "highest_post_number": t.get("highest_post_number"),
                    "posts_count": t.get("posts_count"),
                },
            }
            for t in topics[:30]
        ]
    if source == "releases":
        return [
            {
                "id": str(r["id"]),
                "url": safe_url(r["html_url"]),
                "text": f"{r['tag_name']}: {r.get('name') or ''}\n{r.get('body') or ''}"[:8000],
                "source_updated_at": r.get("published_at"),
                "native_revision": {"tag": r["tag_name"], "prerelease": r["prerelease"]},
            }
            for r in json.loads(raw)[:3]
        ]
    if source == "docs":
        lines = raw.decode("utf-8").splitlines()
        # Inventory, not a claim that every linked page or capability has been verified.
        return [
            {
                "id": "llms-index",
                "url": ENDPOINTS["docs"],
                "text": "\n".join(
                    line
                    for line in lines
                    if any(
                        k in line.lower()
                        for k in ("pipeline", "transcod", "inference", "contract", "gateway")
                    )
                )[:24000],
                "source_updated_at": None,
                "native_revision": {"index_only": True},
            }
        ]
    if source == "chain":
        block = json.loads(raw)["result"]
        if not block.get("hash") or not block.get("number"):
            raise ValueError("block identity absent")
        return [
            {
                "id": "finalized-head",
                "url": f"https://arbiscan.io/block/{int(block['number'], 16)}",
                "text": f"Arbitrum One finalized block {int(block['number'], 16)}, hash {block['hash']}, timestamp {int(block['timestamp'], 16)}. Chain context only; no Livepeer fees, demand, capacity or fund availability measured.",
                "source_updated_at": None,
                "native_revision": {
                    "block_hash": block["hash"],
                    "block_number": int(block["number"], 16),
                    "timestamp": int(block["timestamp"], 16),
                    "chain_id": 42161,
                },
            }
        ]
    if source in SOURCES:
        entry = SOURCES[source]
        return list(islice(project(entry, raw), entry["max_items"]))
    raise ValueError("unknown source")


def unavailable_feed_message(snapshot):
    return f"{snapshot['source']} unavailable (HTTP {snapshot['http_status']}). No records collected."


def saved_snapshots(state, cycle, source_catalog=DEFAULT_CATALOG):
    """Read one complete recorded intake in catalog order without fetching missing feeds."""
    feeds = source_ids(source_catalog)
    uri = (state / "public-sources.db").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("SELECT source,body FROM public_snapshots WHERE operation=?", (cycle,))
            snapshots = {name: json.loads(body) for name, body in rows}
    except sqlite3.OperationalError as error:
        raise ValueError("The saved source intake could not be read.") from error
    if set(snapshots) != set(feeds) or any(snapshots[name].get("source") != name for name in feeds):
        raise ValueError("The current cycle has incomplete source snapshots for its public source catalog.")
    return [snapshots[name] for name in feeds]


class PublicCollector:
    """Single-host caller lock required. One atomic snapshot ledger per operation/source.

    Successful snapshots are reused on retry; failed sources do not move watermarks.
    Local monotonic sequence denotes observations, never upstream historical completeness.
    """

    def __init__(self, store, policies, client=None, *, optional_sources=()):
        self.store, self.policies = store, policies
        self.client = client
        self.optional_sources = optional_sources
        store.db.executescript("""
        CREATE TABLE IF NOT EXISTS public_snapshots(operation TEXT, source TEXT, fingerprint TEXT, body TEXT,
          PRIMARY KEY(operation,source));
        CREATE TABLE IF NOT EXISTS public_heads(source TEXT PRIMARY KEY, sequence INTEGER);
        """)
        store.db.commit()

    def collect(self, operation, source, now):
        policy = self.policies[source]
        policy.check(now)
        fingerprint = digest([CATALOG_ENDPOINTS[source], policy.revision])
        row = self.store.db.execute(
            "SELECT fingerprint,body FROM public_snapshots WHERE operation=? AND source=?",
            (operation, source),
        ).fetchone()
        if row:
            if row[0] != fingerprint:
                raise ValueError("snapshot operation policy changed")
            return json.loads(row[1])
        try:
            if self.client is None:
                with httpx.Client(
                    timeout=20,
                    follow_redirects=False,
                    trust_env=False,
                    headers={"User-Agent": "SPE-private-research/0.2"},
                ) as client:
                    return self._fetch(client, operation, source, now, fingerprint)
            return self._fetch(self.client, operation, source, now, fingerprint)
        except httpx.HTTPStatusError as exc:
            if source not in self.optional_sources or exc.response.status_code != 403:
                raise
            # Preserve the observed denial for this cycle without advancing the source watermark.
            snapshot = {"source": source, "endpoint": CATALOG_ENDPOINTS[source], "retrieved_at": now,
                        "coverage": "unavailable", "http_status": 403, "records": [], "provenance": []}
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO public_snapshots VALUES(?,?,?,?)",
                    (operation, source, fingerprint, canonical(snapshot)),
                )
            return snapshot

    def _fetch(self, client, operation, source, now, fingerprint):
        if source == "chain":
            chain, _, _ = rpc(client, "eth_chainId", [])
            if int(chain, 16) != 42161:
                raise ValueError("wrong chain")
            _, raw, headers = rpc(client, "eth_getBlockByNumber", ["finalized", False])
        else:
            raw, headers = request(client, source)
        parsed = parse(source, raw)
        if not parsed:
            raise ValueError("empty source snapshot")
        prior = self.store.db.execute(
            "SELECT sequence FROM public_heads WHERE source=?", (source,)
        ).fetchone()
        sequence = prior[0] + 1 if prior else 1
        rows = []
        for item in parsed:
            if item["source_updated_at"]:
                instant(item["source_updated_at"])
            rows.append(
                {
                    "source_id": source,
                    "record_id": item["id"],
                    "cursor": sequence,
                    "observed_at": now,
                    "url": item["url"],
                    "text": redact(
                        f"Source date: {item['source_updated_at'] or 'unknown'}; fetched {now}. "
                        + item["text"]
                    ),
                    "deleted": False,
                    "policy_revision": self.policies[source].revision,
                }
            )
        snapshot = {
            "source": source,
            "endpoint": CATALOG_ENDPOINTS[source],
            "retrieved_at": now,
            "response_sha256": sha256(raw).hexdigest(),
            "response_bytes": len(raw),
            "headers": headers,
            "watermark": sequence,
            "coverage": "bounded_snapshot_not_full_history",
            "deletion_coverage": "none; missing items are not tombstones",
            "records": rows,
            "provenance": [{k: v for k, v in i.items() if k != "text"} for i in parsed],
        }
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO public_snapshots VALUES(?,?,?,?)",
                (operation, source, fingerprint, canonical(snapshot)),
            )
            self.store.db.execute("INSERT OR REPLACE INTO public_heads VALUES(?,?)", (source, sequence))
        return snapshot
