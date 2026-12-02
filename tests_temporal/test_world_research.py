"""Exercise saved feed revisions, frozen model inputs and the live Knowledge ballot reader."""

import json
from contextlib import closing
from datetime import datetime
from pathlib import Path

import httpx

from spe_runtime.contracts import SourcePolicy
from spe_runtime.public_sources import PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.live_inputs import knowledge_context
from spe_runtime.v2.model_port import ModelReply
from spe_runtime.v2.provider_routing import RoutedAdapter, usage_for
from spe_runtime.v2.research_choices_summary import WorldResearch
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.truth_loop import scope_of
from spe_runtime.v2.world_research import _ballot, prepare_world_research, world_candidates

CONFIG = Path(__file__).resolve().parents[1] / "deploy/local-live/runtime.json"


def test_recurring_ballot_freezes_feedback_and_requires_new_dated_evidence(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    feed = "amd-news"
    url = "https://www.amd.com/en/newsroom/press-releases/gpu-capacity.html"
    store = Store(state / "public-sources.db")
    policy = SourcePolicy(feed, "test", "public", True, expires_at="2099-01-01T00:00:00Z")
    calls = []

    def respond(cycle, route, prompt):
        payload = json.loads(prompt.split("\n", 1)[1])
        calls.append(payload)
        assert cycle.role == "desk_analyst" and cycle.slot == "primary"
        assert len(prompt.encode()) <= min(route.max_input_bytes, route.max_input_tokens)
        (row,) = payload["candidates_as_data"]
        quote = row["excerpt"].split("\n")[-1]
        repeat = None
        if row["title"] == "Another outlet reports the shipment":
            prior = payload["earlier_events_as_data"]
            repeat = next(r["index"] for r in prior if r["claim"] == "The company reports shipping 40 racks.")
        return ModelReply(
            output={
                "items": [
                    {
                        "index": row["index"],
                        "event": "GPU shipment update",
                        "repeat_of": repeat,
                        "quote": quote,
                        "claim": quote,
                        "relevance": "The shipment changes available capacity.",
                        "limitation": "Shipment does not establish utilization.",
                    }
                ]
            },
            usage=usage_for(cycle, route, (200, 50)),
        )

    monkeypatch.setattr(RoutedAdapter, "invoke_route", staticmethod(respond))

    def intake(cycle, stamp, body, *, title="GPU shipments", link=url):
        when = "2026-12-02T17:00:00Z"
        x = f"""<rss><channel><item><guid>shipment</guid><title>{title}</title><link>{link}</link>
          <pubDate>{stamp}</pubDate><description>{body}</description></item></channel></rss>"""
        with httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=x))
        ) as client:
            snapshot = PublicCollector(store, {feed: policy}, client).collect(cycle, feed, when)
        return (
            {"cycle": cycle, "started": when},
            [snapshot],
            knowledge_context(cycle, datetime.fromisoformat(when)),
        )

    def write(args):
        current, snapshots, context = args
        return prepare_world_research(
            CONFIG, state, current, snapshots, {"cycle": current["cycle"], "rows": []}, context
        )

    with closing(store.db):
        first = intake("first", "2026-11-28T12:00:00Z", "The company reports shipping 40 racks.")
        scope = scope_of("default", first[2])
        notebook = Notebook(state, scope)
        notebook.save_source_update(
            0, text="Prioritize capacity figures.", share=True, review_topic="Market competitor desk"
        )
        notebook.save_source_update(1, text="Private comment stays local.", share=False)
        notebook.save_coaching(
            2,
            scope="livepeer",
            cycle="prior",
            item_kind="claim",
            item_key="r1",
            subject="Earlier GPU comparison",
            decision="proposed",
            rating="useful",
            reason="Compare capex.",
            share=True,
        )
        owner_note = "The fictional grower wants to compare sorting capacity."
        notebook.save_note(3, scope="market", text=owner_note, mode="context")
        write(first)
        assert calls[0]["owner_working_context_as_data"] == [{"scope": "market", "text": owner_note}]
        (article,) = WorldResearch.for_review(state, "first", scope).items
        assert (article.category, article.url, str(article.date)) == ("GPU market", url, "2026-11-28")
        assert "40 racks" in article.claim and article.relevance and article.limitation
        assert "Prioritize capacity figures." in json.dumps(calls) and "Private comment" not in json.dumps(
            calls
        )
        assert "Compare capex." in json.dumps(calls[0]) and "decision" not in json.dumps(
            calls[0]["shared_relevance_feedback_as_data"]
        )
        (row,) = calls[0]["candidates_as_data"]
        bad = {
            "index": row["index"],
            "event": "Shipment",
            "repeat_of": None,
            "claim": "Implied sales.",
            "relevance": "Demand.",
            "limitation": "Unknown sales.",
            "quote": row["title"],
        }
        valid = {**bad, "claim": "The company reported shipments.", "quote": "reports shipping 40 racks."}
        unsupported = _ballot("first", scope, calls[0], {"items": [bad, valid]})
        assert len(unsupported.items) == 1 and unsupported.items[0].claim == valid["claim"]
        long_quote = " ".join(["rack"] * 26)
        request = {**calls[0], "candidates_as_data": [{**row, "excerpt": "Headline\n" + long_quote}]}
        assert not _ballot("first", scope, request, {"items": [{**valid, "quote": long_quote}]}).items
        notebook.save_source_update(
            4,
            text="New instruction applies to the next cycle.",
            share=True,
            review_topic="World technology desk",
        )
        packet = (state / "world-research" / "first.json").read_bytes()
        write(first)
        assert (state / "world-research" / "first.json").read_bytes() == packet and len(calls) == 1
        # A new fetch and a changed publication stamp alone do not create a finding.
        same = intake("second", "2026-12-01T09:00:00Z", "The company reports shipping 40 racks.")
        assert world_candidates(state, "second", scope, same[1], {"rows": []}) == []
        write(same)
        assert not WorldResearch.for_review(state, "second", scope).items and len(calls) == 1
        changed = intake("third", "2026-12-02T12:00:00Z", "The company reports shipping 80 racks.")
        write(changed)
        (revised,) = WorldResearch.for_review(state, "third", scope).items
        assert revised.url == url and str(revised.date) == "2026-12-02" and "80 racks" in revised.claim
        assert len(calls) == 2 and "New instruction" in json.dumps(calls[-1])
        copy = intake(
            "fourth",
            "2026-12-02T15:30:00Z",
            "Last week the company shipped forty racks.",
            title="Another outlet reports the shipment",
            link="https://press.example.org/shipment",
        )
        write(copy)
        assert not WorldResearch.for_review(state, "fourth", scope).items
        assert len(calls) == 3 and {event["date"] for event in calls[-1]["earlier_events_as_data"]} == {
            "2026-11-28",
            "2026-12-02",
        }
