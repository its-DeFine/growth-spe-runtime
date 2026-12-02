"""Audit public snapshots written by the collector, including repeat observations and edits."""

import json
from datetime import UTC, datetime, timedelta

import httpx

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import ENDPOINTS, PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.source_duplicates import check_source_duplicates, main


def test_collector_repeats_revisions_and_related_threads(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    store = Store(state / "public-sources.db")
    start = datetime(2026, 11, 1, tzinfo=UTC)
    title = "Survey Results"
    posts = [
        {"id": 10, "post_number": 1, "version": 1, "updated_at": start.isoformat(), "cooked": "<p>Yes.</p>"},
        {"id": 11, "post_number": 2, "version": 1, "updated_at": start.isoformat(), "cooked": "<p>Yes.</p>"},
    ]

    def respond(request):
        if str(request.url) == ENDPOINTS["forum"]:
            return httpx.Response(200, json={"topic_list": {"topics": [{"id": 3397, "title": title}]}})
        return httpx.Response(
            200, json={"id": 3397, "title": title, "posts_count": 2, "post_stream": {"posts": posts}}
        )

    policies = {
        s: SourcePolicy(s, "fixture", "private test", True, expires_at="2099-01-01T00:00:00Z")
        for s in ("forum", "forum-survey", "forum-demand")
    }
    try:
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            collector = PublicCollector(store, policies, client)
            index = collector.collect("first", "forum", start.isoformat())
            original = collector.collect("first", "forum-survey", start.isoformat())
            posts[1].update(
                cooked="<p>No.</p>", version=2, updated_at=(start + timedelta(days=1)).isoformat()
            )
            # A different feed returns the same canonical post through the real collector.
            repeat = collector.collect("next", "forum-demand", (start + timedelta(days=2)).isoformat())
    finally:
        store.db.close()

    result = check_source_duplicates([index, original, repeat])
    rows = result["records"]
    assert result["counts"] == {
        "records": 5,
        "unique_records": 4,
        "feeds": 3,
        "records_by_source": {"forum": 1, "forum-survey": 2, "forum-demand": 2},
        "exact_duplicate_groups": 1,
        "exact_duplicate_rows": 1,
        "revision_groups": 1,
        "related_threads": 1,
    }
    assert (
        original["records"][0]["text"] != repeat["records"][0]["text"]
    )  # The collector embeds the fetch time.
    assert original["response_sha256"] != repeat["response_sha256"]  # The reply changed.
    assert [r["duplicate_of"] for r in rows] == [None, None, None, 1, None]
    assert [r["record_id"] for r in rows] == ["3397", "10", "11", "10", "11"]
    assert [r["url"] for r in rows] == [
        f"https://forum.livepeer.org/t/3397{p}" for p in ("", "/1", "/2", "/1", "/2")
    ]
    assert result["exact_duplicates"][0]["members"] == [1, 3]
    (revision,) = result["revisions"]
    assert revision["members"] == [2, 4]
    assert [v["members"] for v in revision["variants"]] == [[2], [4]]
    assert result["related_threads"] == [
        {"topic_id": "3397", "title_members": [0], "post_members": [1, 2, 3, 4], "members": list(range(5))}
    ]
    assert [r["index"] for r in rows] == list(range(5))
    assert [(r["snapshot_index"], r["row_index"]) for r in rows] == [(0, 0), (1, 0), (1, 1), (2, 0), (2, 1)]

    # The read-only command must use current.json, even when the database contains a later snapshot.
    (state / "current.json").write_text(json.dumps({"cycle": "first"}))
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"state_dir": "state"}))
    main(["--config", str(config)])
    current = json.loads(capsys.readouterr().out)
    assert current["cycle"] == "first"
    assert current["counts"]["records"] == 3 and current["counts"]["exact_duplicate_rows"] == 0
    assert (
        current["records"] == check_source_duplicates({"forum": index, "forum-survey": original})["records"]
    )
