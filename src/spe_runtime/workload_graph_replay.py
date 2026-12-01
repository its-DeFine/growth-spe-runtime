"""Synthetic multi-process replay of the Temporal gap loop.

The fixture oracle accepts only the envelope it builds for the current binding.
It does not provide authentication, issuer trust, or a production review port.
"""

import asyncio
from pathlib import Path

from .contracts import digest, instant
from .v2.contracts import Actor, Pin, ReviewReceipt
from .v2.gap_loop import build_gap_loop
from .v2.local_temporal import existing, local_worker, open_workload, respond, snapshot
from .v2.review_authority import InterruptBinding, SignedReviewReceipt
from .workload_replay import (
    EXPIRY,
    QUESTIONS,
    T1,
    T2,
    T3,
    answer_for,
    caption_return,
    edition_for,
    seed_candidates,
)

REVIEW = {"captions": ("caption-correction", T2), "funded-tool": ("funding-unknown", T3)}


def request(candidate):
    return {
        "candidate": candidate,
        "question": QUESTIONS[candidate],
        "now": T1,
        "operation_id": candidate,
        "policy_digest": digest("synthetic-fixture-policy"),
    }


def envelope(expected):
    receipt_id, issued = REVIEW[expected.operation_id]
    subject = Pin(id="fixture-edition", version="1", sha256=expected.artifact_digest)
    return SignedReviewReceipt(
        schema="spe.review.envelope.v1",
        binding=expected,
        receipt_id=receipt_id,
        key_id="fixture-oracle",
        alg="fixture-exact-match",
        signature="fixture-only",
        receipt=ReviewReceipt(
            schema="spe.review.receipt.v1",
            request=subject,
            subject=subject,
            candidate=None,
            parent_edition=subject,
            actor=Actor(
                issuer="fixture-oracle",
                audience="fixture-replay",
                subject="fixture-reviewer",
                role="reviewer",
                delegation=None,
            ),
            decision="accept",
            approved_output=subject,
            issued=instant(issued),
            expires=instant(EXPIRY),
            revocation_version="fixture",
            auth_receipt=receipt_id,
            continuation_id=receipt_id,
        ),
    )


def verify(received, expected):
    return [] if received == envelope(expected) else ["subject_mismatch"]


def knowledge(store, candidate, gap, *, partial=False):
    if candidate == "captions":
        answer = caption_return(store, gap, partial=partial)
    else:
        answer = answer_for(store, gap, unknown=True)
    return {"answer": answer, "edition": edition_for(store, answer), "now": answer["as_of"]}


async def approve(handle):
    state, gate = await snapshot(handle)
    if gate is None and state.get("status") == "complete":
        return state["result"] | {"executed": False}
    binding = InterruptBinding.model_validate(state["binding"])
    response = {"decision": "approve", "envelope": envelope(binding).model_dump(mode="json", by_alias=True)}
    state, _ = await respond(handle, gate, response)
    return checked(state, "complete")["result"]


def checked(state, status):
    if state.get("status") != status:
        raise ValueError(f"fixture expected {status}: {state.get('refusals')}")
    return state


def graph_phase(store, path: Path, data, phase):
    if data.get("synthetic") is not True:
        raise ValueError("only synthetic fixture allowed")
    return asyncio.run(_phase(store, path, data, phase))


async def _phase(store, path, data, phase):
    workload = build_gap_loop(path, verify=verify)
    async with local_worker(path.with_suffix(".activities.db"), {"gap": workload}) as (client, queue):
        def workflow_id(candidate, copy="original"):
            return f"{queue}/{candidate}/{copy}"

        async def open_candidate(candidate, copy="original"):
            return await open_workload(
                client, queue, workflow_id(candidate, copy), "gap", workload, request(candidate)
            )

        if phase == "prepare":
            seed_candidates(store, data)
            gaps = {}
            for candidate, alias in (("captions", "captions_gap"), ("funded-tool", "funding_gap")):
                handle = await open_candidate(candidate)
                state, _ = await snapshot(handle)
                if "gap" not in state:
                    checked(state, "awaiting_knowledge")
                gaps[alias] = state["gap"]
            return gaps | {"independent": store.run_independent("independent-no-incentive", T1)}

        results = {}
        for candidate, alias in (("captions", "captions"), ("funded-tool", "funding")):
            original = await existing(client, workflow_id(candidate))
            if original is None:
                raise ValueError("prepare the fixture before resolving")
            repeat = await existing(client, workflow_id(candidate, "repeat"))
            if phase in {"resolve", "partial"}:
                state, gate = await snapshot(original)
                if gate is not None and gate.channel == "knowledge_return":
                    patch = knowledge(store, candidate, state["gap"], partial=phase == "partial")
                    if repeat is None:
                        repeat = await open_candidate(candidate, "repeat")
                    _, replay_gate = await snapshot(repeat)
                    if replay_gate is not None and replay_gate.channel == "knowledge_return":
                        state, _ = await respond(repeat, replay_gate, patch)
                        checked(state, "awaiting_review")
                    state, _ = await respond(original, gate, patch)
                    checked(state, "awaiting_review")
            results[alias] = await approve(repeat if phase == "repeat" else original)
        return results
