"""Synthetic offline fixture replay, not the public host or an evaluation arm."""

import argparse
import copy
import json
from pathlib import Path

from .contracts import digest
from .workload_contract import REVIEWER, REVISION, TASK, VERSION, OfflineContract

T1 = "2026-11-23T09:00:00Z"
T2 = "2026-11-23T10:00:00Z"
T3 = "2026-11-23T11:00:00Z"
EXPIRY = "2026-11-24T00:00:00Z"


def evidence(name, content, stamp):
    return {
        "locator": "synthetic://" + name,
        "origin": name,
        "revision": "fixture-1",
        "content": content,
        "sha256": digest(content),
        "published_at": stamp,
        "learned_at": stamp,
    }


def fixture():
    summary = evidence("caption-summary", "Two repeat jobs labelled buyer paid; settlement absent", T1)
    coverage = evidence("funding-coverage", "No dated spendable balance supplied", T1)
    capability = evidence("interface", "Documented caption interface; not measured demand", T1)
    edition = {
        "version": VERSION,
        "parent": None,
        "as_of": T1,
        "valid_until": EXPIRY,
        "claims": {
            "caption-repeat": {
                "domain": "livepeer",
                "status": "disputed",
                "value": "paid_repeat_disputed",
                "evidence": [summary],
            },
            "funding": {
                "domain": "markets",
                "status": "unknown",
                "value": "funding_unknown",
                "evidence": [coverage],
            },
            "interface": {
                "domain": "technology",
                "status": "supported",
                "value": "documented_only",
                "evidence": [capability],
            },
        },
    }
    dated = {"as_of": T1, "valid_until": EXPIRY}
    bundle = {
        "world": digest(edition),
        "mandate": {
            **dated,
            "goal": "incremental unsubsidized demand",
            "questions": ["Which small test discriminates demand?", "Is funding verified?"],
        },
        "registry": {
            **dated,
            "programs": [
                {
                    "id": "synthetic-WEAVE",
                    "rules": "operator/tool/application levers",
                    "eligibility": "unverified",
                    "funding_status": "unknown",
                    "available_amount": None,
                    "verification_locator": None,
                    "evidence": [coverage],
                }
            ],
        },
        "outcomes": {
            **dated,
            "items": [
                {
                    "candidate": "older-caption-idea",
                    "outcome": "no measured buyer result",
                    "revisit_trigger": "settlement and full cohort evidence",
                }
            ],
        },
    }
    for name in ("mandate", "registry", "outcomes"):
        bundle[name].update(id=name + "-fixture", revision="1")
    bundle["context"] = {
        "task_id": TASK,
        "revision_id": REVISION,
        "version": VERSION,
        "operation_id": "synthetic-caption-case",
        "cutoff": T1,
    }
    bundle["pins"] = {
        name: bundle[name] if name == "world" else digest(bundle[name])
        for name in ("world", "mandate", "registry", "outcomes")
    }
    return {
        "synthetic": True,
        "edition": edition,
        "bundle": bundle,
        "candidates": [
            {"id": "captions", "version": 1, "claims": ["caption-repeat"]},
            {"id": "funded-tool", "version": 1, "claims": ["funding"]},
            {"id": "independent-no-incentive", "version": 1, "claims": ["interface"]},
        ],
    }


def review(payload, name, stamp):
    return {
        "id": name,
        "reviewer": REVIEWER,
        "scope": "offline-fixture-only",
        "decision": "accept",
        "payload_hash": digest(payload),
        "reviewed_at": stamp,
        "expires_at": EXPIRY,
    }


QUESTIONS = {
    "captions": {
        "claim": "caption-repeat",
        "discriminator": "Were repeat jobs paid net of credits?",
        "resume_condition": "Chief-reviewed settlement and cohort coverage",
        "revisit_trigger": "new unsubsidized buyer",
    },
    "funded-tool": {
        "claim": "funding",
        "discriminator": "What funds are available under the dated rules?",
        "resume_condition": "Chief-reviewed funding evidence",
        "revisit_trigger": "program owner publishes verified balance",
    },
}


def seed_candidates(store, data):
    store.seed(data["edition"], review(data["edition"], "seed", T1), T1)
    for candidate in data["candidates"]:
        store.open_candidate(candidate, data["bundle"], T1)


def prepare(store, data):
    seed_candidates(store, data)
    captions = store.gap("captions", now=T1, **QUESTIONS["captions"])
    funding = store.gap("funded-tool", now=T1, **QUESTIONS["funded-tool"])
    independent = store.run_independent("independent-no-incentive", T1)
    return {"captions_gap": captions, "funding_gap": funding, "independent": independent}


def answer_for(store, gap_id, *, unknown=False):
    gap = store.get(gap_id)
    stamp = T3 if unknown else T2
    return {
        "gap": gap_id,
        "base_edition": store.head(),
        "claim": gap["claim"],
        "discriminator": gap["discriminator"],
        "desk": gap["desks"][0],
        "as_of": stamp,
        "valid_until": EXPIRY,
        "status": "unknown" if unknown else "resolved",
        "value": "funding_unknown" if unknown else "zero_unsubsidized_repeat",
        "evidence": [
            evidence(
                "funding-recheck" if unknown else "corrected-ledger",
                "No verified balance supplied; coverage cannot settle it"
                if unknown
                else "Both jobs used credits; complete cohort has zero unsubsidized repeat",
                stamp,
            )
        ],
        "revisit_trigger": "program owner publishes dated available balance" if unknown else None,
    }


def edition_for(store, answer):
    now = answer["as_of"]
    edition = copy.deepcopy(store.get(store.head()))
    edition["parent"], edition["as_of"] = store.head(), now
    edition["claims"][answer["claim"]].update(
        value=answer["value"],
        evidence=answer["evidence"],
        status="unknown" if answer["status"] == "unknown" else "supported",
    )
    return edition


def reviewed_answer(store, answer, name):
    now = answer["as_of"]
    ah = store.knowledge_return(answer, actor="Knowledge", now=now)
    edition = edition_for(store, answer)
    receipt = review({"answer": ah, "edition": digest(edition)}, name, now)
    store.review_answer(ah, edition, receipt, now)
    return receipt


def caption_return(store, gap, *, partial=False):
    caption_answer = answer_for(store, gap)
    if partial:
        caption_answer.update(
            status="unknown",
            value="repeat_payment_unknown",
            evidence=[evidence("partial-ledger", "Only one of two jobs covered; full cohort unknown", T2)],
            revisit_trigger="authoritative complete cohort/period settlement evidence",
        )
    return caption_answer


def resolve(store, *, partial=False):
    candidates = {c["id"]: c for c in store.snapshot()["candidates"]}
    caption_answer = caption_return(store, candidates["captions"]["gap"], partial=partial)
    reviewed_answer(store, caption_answer, "caption-correction")
    captions = store.resume("captions", "caption-correction", T2)
    funding_answer = answer_for(store, candidates["funded-tool"]["gap"], unknown=True)
    reviewed_answer(store, funding_answer, "funding-unknown")
    funding = store.resume("funded-tool", "funding-unknown", T3)
    return {"captions": captions, "funding": funding}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--phase", choices=["prepare", "resolve", "partial", "repeat"], required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--graph", action="store_true", help="use the checkpointed synthetic graph")
    args = parser.parse_args()
    data = json.loads(Path(args.fixture).read_text())
    if data.get("synthetic") is not True:
        raise ValueError("only synthetic fixture allowed")
    store = OfflineContract(args.db, fixture_mode=True)
    try:
        if args.graph:
            from .workload_graph_replay import graph_phase

            result = graph_phase(store, Path(args.db), data, args.phase)
        elif args.phase == "prepare":
            result = prepare(store, data)
        elif args.phase in {"resolve", "partial"}:
            result = resolve(store, partial=args.phase == "partial")
        else:
            result = {
                "captions": store.resume("captions", "caption-correction", T3),
                "funding": store.resume("funded-tool", "funding-unknown", T3),
            }
        output = {
            "synthetic": True,
            "fixture_hash": digest(data),
            "phase": args.phase,
            "result": result,
            "snapshot": store.snapshot(),
            "network_calls": 0,
            "model_calls": 0,
        }
        Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
        print(
            json.dumps({"phase": args.phase, "result": result, "snapshot_digest": digest(output["snapshot"])})
        )
    finally:
        store.close()


if __name__ == "__main__":
    main()
