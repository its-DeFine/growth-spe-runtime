"""Check saved public evidence for repeats while retaining each observation and citation."""

import argparse
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from ..contracts import safe_url
from ..public_sources import ENDPOINTS


def _citation(url):
    canonical = safe_url(url)
    parts = urlsplit(canonical)
    if parts.netloc.lower() == "forum.livepeer.org":
        match = re.fullmatch(r"/t/(\d+)(?:/(\d+))?/?", parts.path)
        if match:
            topic, post = match.groups()
            canonical = f"https://forum.livepeer.org/t/{topic}" + (f"/{post}" if post else "")
            return canonical, topic, "post_members" if post else "title_members"
    return canonical, None, None


def _content_hash(row, meta, fetched):
    # Only strip strings added by PublicCollector. Preserve original spacing, title and body.
    updated = meta.get("source_updated_at")
    observed = row.get("observed_at", fetched)
    prefix = f"Source date: {updated or 'unknown'}; fetched {observed}. "
    text = row["text"].removeprefix(prefix)
    if "post_number" in meta.get("native_revision", {}):
        title, newline, body = text.partition("\n")
        if newline:
            text = title.removesuffix(f" | source updated {updated}") + newline + body
    return sha256(text.encode()).hexdigest()


def check_source_duplicates(snapshots):
    """Compare exact saved content per canonical URL in input order; indices refer to records."""
    if isinstance(snapshots, Mapping):
        snapshots = snapshots.values()
    records = []
    counts = Counter()
    variants = defaultdict(dict)
    threads = {}
    for snapshot_index, snapshot in enumerate(snapshots):
        source, fetched = snapshot["source"], snapshot["retrieved_at"]
        pairs = zip(snapshot["records"], snapshot["provenance"], strict=True)
        for row_index, (row, meta) in enumerate(pairs):
            if meta["id"] != row["record_id"] or meta.get("url", row["url"]) != row["url"]:
                raise ValueError(f"Provenance differs from {source} record {row['record_id']}")
            url, topic, member_type = _citation(row["url"])
            checksum = _content_hash(row, meta, fetched)
            members = variants[url].setdefault(checksum, [])
            index = len(records)
            records.append(
                {
                    "index": index,
                    "snapshot_index": snapshot_index,
                    "row_index": row_index,
                    "source": source,
                    "record_id": row["record_id"],
                    "url": row["url"],
                    "canonical_url": url,
                    "content_sha256": checksum,
                    "duplicate_of": members[0] if members else None,
                    "source_updated_at": meta.get("source_updated_at"),
                    "retrieved_at": fetched,
                    "response_sha256": snapshot["response_sha256"],
                }
            )
            members.append(index)
            counts[source] += 1
            if topic:
                group = threads.setdefault(
                    topic, {"topic_id": topic, "members": [], "title_members": [], "post_members": []}
                )
                group["members"].append(index)
                group[member_type].append(index)

    exact, revisions = [], []
    for url, contents in variants.items():
        versions = [
            {"content_sha256": checksum, "members": members} for checksum, members in contents.items()
        ]
        exact.extend({"canonical_url": url, **v} for v in versions if len(v["members"]) > 1)
        if len(versions) > 1:
            revisions.append(
                {
                    "canonical_url": url,
                    "variants": versions,
                    "members": sorted(i for group in contents.values() for i in group),
                }
            )
    related = [g for g in threads.values() if len({records[i]["canonical_url"] for i in g["members"]}) > 1]
    extra = sum(len(g["members"]) - 1 for g in exact)
    return {
        "counts": {
            "records": len(records),
            "unique_records": len(records) - extra,
            "feeds": len(counts),
            "records_by_source": dict(counts),
            "exact_duplicate_groups": len(exact),
            "exact_duplicate_rows": extra,
            "revision_groups": len(revisions),
            "related_threads": len(related),
        },
        "records": records,
        "exact_duplicates": exact,
        "revisions": revisions,
        "related_threads": related,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=os.environ.get("SPE_RUNTIME_CONFIG", "deploy/local-live/runtime.json")
    )
    args = parser.parse_args(argv)
    try:
        state = args.config.parent / json.loads(args.config.read_bytes())["state_dir"]
        cycle = json.loads((state / "current.json").read_bytes())["cycle"]
        uri = (state / "public-sources.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            snapshots = {
                source: json.loads(body)
                for source, body in db.execute(
                    "SELECT source,body FROM public_snapshots WHERE operation=? ORDER BY source", (cycle,)
                )
            }
        if not snapshots or any(s != b["source"] or s not in ENDPOINTS for s, b in snapshots.items()):
            raise ValueError(f"Missing or invalid saved snapshots for cycle {cycle}")
        ordered = [snapshots[s] for s in ENDPOINTS if s in snapshots]
        print(
            json.dumps(
                {
                    "cycle": cycle,
                    "missing_feeds": [s for s in ENDPOINTS if s not in snapshots],
                    **check_source_duplicates(ordered),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    except (OSError, KeyError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Source duplicate check unavailable: {exc}\n")


if __name__ == "__main__":
    main()
