"""Typed graph state for the v2 workloads (S2b).

Three graphs: W1 Knowledge/reporting, W2 Opportunity/combined, and the W1->W2 gap loop.
Each has an input schema, an output schema and a graph state. Run identity, revision,
operation and cutoff travel in the LangGraph context (``contracts.Context``), never in state.

Rule (chief review check D4): every state key has a type and declared writer node(s). A key that
more than one node writes, or that parallel branches write, has an explicit reducer.
``key_table`` builds the table from the annotations so the document cannot drift.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Annotated, TypedDict, get_args, get_origin, get_type_hints

from .contracts import (
    Artifact,
    Batch,
    Bundle,
    Candidate,
    Closed,
    Context,
    Continuation,
    Delivery,
    Gap,
    KnowledgeReturn,
    ReviewReceipt,
    ReviewRequest,
)
from .routes import ChiefOutcome, DayRoute, FailureRoute, GapRoute

__all__ = ["Context"]


class Failure(Closed):
    """A failure or rejection recorded in state; the route says where the graph goes."""

    route: FailureRoute
    node: str
    detail: str


def _union(name: str, identity: Callable) -> Callable:
    """Commutative, associative, idempotent merge: union by exact content, sorted.

    Two different bodies under one identity are both kept, so a conflict stays visible
    to the next node instead of being resolved by arrival order.
    """

    def reducer(left: tuple | None, right: tuple | None) -> tuple:
        items = {}
        for item in (*(left or ()), *(right or ())):
            body = item.model_dump_json(by_alias=True)
            items[(identity(item), body)] = item
        return tuple(items[k] for k in sorted(items, key=lambda k: (json.dumps(k[0]), k[1])))

    reducer.__name__ = reducer.__qualname__ = name
    return reducer


merge_batches = _union("merge_batches", lambda b: (b.source_id, b.pin.id))
merge_returns = _union("merge_returns", lambda r: (r.gap.id, r.desk))
# Candidate states ordered by the ledger's legal transitions (OfflineContract, read at 01c596c):
# open_candidate writes ready (workload_contract.py:195); gap() moves ready -> paused (:243,
# guard :225); run_independent moves ready -> evaluated (:354, guard :343); resume() moves
# paused -> parked (:404, guard :380) or paused -> resumed (:430, guard :380). Candidate states
# (contracts.Candidate.state): ledger paused = waiting_knowledge, parked = parked_unknown,
# evaluated and resumed = completed (a result exists, contracts.py:396). "running" is the
# graph-side state of a ledger row that is still ready, so it takes the ready transitions;
# ready -> running is legal because running is the later, graph-side state of the same row
# (Chief, S4-3e review).
# waiting_review and superseded have no transitions yet, so any copy of them next to another
# copy shows as a conflict. Add their transitions when their writers arrive (Chief, S4-3e review).
# Ordering by state only: accepted by Chief; revisit if IncentiveFit routes stop being
# exclusive for one candidate.
_STEPS = {
    "ready": {"running", "waiting_knowledge", "completed"},
    "running": {"waiting_knowledge", "completed"},
    "waiting_knowledge": {"parked_unknown", "completed"},
    # OP16 (S4-4e2): a Chief review with outcome unknown parks an evaluated candidate
    # (ledger evaluated -> parked_by_review, workload_contract.py:461/463).
    "completed": {"parked_by_review"},
}


def _closure(steps: dict[str, set[str]]) -> dict[str, frozenset[str]]:
    out = {k: set(v) for k, v in steps.items()}
    changed = True
    while changed:
        changed = False
        for dsts in out.values():
            more = set().union(*(out.get(d, set()) for d in dsts)) - dsts
            if more:
                dsts |= more
                changed = True
    return {k: frozenset(v) for k, v in out.items()}


LEGAL_LATER = _closure(_STEPS)


def merge_candidates(left: tuple | None, right: tuple | None) -> tuple:
    """One current copy per candidate id (Chief decision, review 1231e802).

    A copy whose state follows another copy's state by a legal transition replaces it. Copies
    with the same id that no legal transition orders are all kept, so the conflict stays
    visible; ``candidate_conflicts`` flags them. The result is the set of copies no other copy
    follows, so the merge is commutative, associative and idempotent.
    """
    items = {}
    for item in (*(left or ()), *(right or ())):
        items[(item.pin.id, item.model_dump_json(by_alias=True))] = item
    keep = {
        key: x
        for key, x in items.items()
        if not any(
            k[0] == key[0] and y.state in LEGAL_LATER.get(x.state, frozenset()) for k, y in items.items()
        )
    }
    return tuple(keep[k] for k in sorted(keep, key=lambda k: (json.dumps(k[0]), k[1])))


def candidate_conflicts(candidates: tuple | list) -> dict[str, tuple[str, ...]]:
    """Candidate ids with more than one current copy, and their states: the conflict flag."""
    seen: dict[str, list[str]] = {}
    for x in candidates:
        seen.setdefault(x.pin.id, []).append(x.state)
    return {k: tuple(v) for k, v in seen.items() if len(v) > 1}


merge_gaps = _union("merge_gaps", lambda g: g.pin.id)
merge_receipts = _union("merge_receipts", lambda r: (r.request.id, r.subject.id))
merge_deliveries = _union("merge_deliveries", lambda d: (d.destination, d.event_id))
merge_failures = _union("merge_failures", lambda f: (f.node, f.route.value))


# ---------------------------------------------------------------- W1 Knowledge / reporting
class KnowledgeInput(TypedDict):
    intake: tuple[Batch, ...]
    gaps: tuple[Gap, ...]


class KnowledgeOutput(TypedDict):
    day_route: DayRoute | None
    artifact: Artifact | None
    returns: tuple[KnowledgeReturn, ...]
    deliveries: tuple[Delivery, ...]
    failures: tuple[Failure, ...]


class KnowledgeState(TypedDict):
    intake: Annotated[tuple[Batch, ...], merge_batches]
    gaps: tuple[Gap, ...]
    day_route: DayRoute | None
    artifact: Artifact | None
    review_request: ReviewRequest | None
    review_receipt: ReviewReceipt | None
    returns: Annotated[tuple[KnowledgeReturn, ...], merge_returns]
    deliveries: Annotated[tuple[Delivery, ...], merge_deliveries]
    failures: Annotated[tuple[Failure, ...], merge_failures]


# ---------------------------------------------------------------- W2 Opportunity / combined
class OpportunityInput(TypedDict):
    bundle: Bundle


class OpportunityOutput(TypedDict):
    candidates: tuple[Candidate, ...]
    gaps: tuple[Gap, ...]
    artifact: Artifact | None
    chief_outcome: ChiefOutcome | None
    deliveries: tuple[Delivery, ...]
    failures: tuple[Failure, ...]


class OpportunityState(TypedDict):
    bundle: Bundle
    candidates: Annotated[tuple[Candidate, ...], merge_candidates]
    gaps: Annotated[tuple[Gap, ...], merge_gaps]
    artifact: Artifact | None
    review_request: ReviewRequest | None
    review_receipt: ReviewReceipt | None
    chief_outcome: ChiefOutcome | None
    deliveries: Annotated[tuple[Delivery, ...], merge_deliveries]
    failures: Annotated[tuple[Failure, ...], merge_failures]


# ---------------------------------------------------------------- W1 -> W2 gap loop
class GapLoopInput(TypedDict):
    candidate: Candidate
    gaps: tuple[Gap, ...]


class GapLoopOutput(TypedDict):
    gap_route: GapRoute | None
    continuations: tuple[Continuation, ...]
    failures: tuple[Failure, ...]


class GapLoopState(TypedDict):
    candidate: Candidate
    gaps: Annotated[tuple[Gap, ...], merge_gaps]
    returns: Annotated[tuple[KnowledgeReturn, ...], merge_returns]
    receipts: Annotated[tuple[ReviewReceipt, ...], merge_receipts]
    gap_route: GapRoute | None
    continuations: tuple[Continuation, ...]
    failures: Annotated[tuple[Failure, ...], merge_failures]


# ---------------------------------------------------------------- declared writers
# "input" means the caller supplies the key through the input schema. A name in
# PARALLEL is fanned out (one Send per source, desk or candidate), so even one node
# name means several concurrent writes.
ANY_NODE = "any node"

WORKLOADS = {
    "W1 Knowledge/reporting": {
        "state": KnowledgeState,
        "input": KnowledgeInput,
        "output": KnowledgeOutput,
        "writers": {
            "intake": ("input", "fetch_source"),
            "gaps": ("input",),
            "day_route": ("route_day",),
            "artifact": ("seal_report",),
            "review_request": ("request_review",),
            "review_receipt": ("record_review",),
            "returns": ("desk",),
            "deliveries": ("deliver",),
            "failures": (ANY_NODE,),
        },
        "parallel": {"fetch_source", "desk", "deliver"},
    },
    "W2 Opportunity/combined": {
        "state": OpportunityState,
        "input": OpportunityInput,
        "output": OpportunityOutput,
        "writers": {
            "bundle": ("input",),
            "candidates": ("discover", "evaluate_candidate"),
            "gaps": ("evaluate_candidate",),
            "artifact": ("seal_proposal",),
            "review_request": ("request_review",),
            "review_receipt": ("record_review",),
            "chief_outcome": ("route_chief",),
            "deliveries": ("deliver",),
            "failures": (ANY_NODE,),
        },
        "parallel": {"evaluate_candidate", "deliver"},
    },
    "W1->W2 gap loop": {
        "state": GapLoopState,
        "input": GapLoopInput,
        "output": GapLoopOutput,
        "writers": {
            "candidate": ("input",),
            "gaps": ("input", "request_knowledge"),
            "returns": ("desk",),
            "receipts": ("record_review",),
            "gap_route": ("route_gap",),
            "continuations": ("commit_continuation",),
            "failures": (ANY_NODE,),
        },
        "parallel": {"desk", "record_review"},
    },
}


def _type_name(tp) -> str:
    if get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    if isinstance(tp, type):
        return tp.__name__
    return (
        str(tp)
        .replace("spe_runtime.v2.contracts.", "")
        .replace("spe_runtime.v2.routes.", "")
        .replace("spe_runtime.v2.state.", "")
    )


def reducer_of(tp) -> Callable | None:
    if get_origin(tp) is Annotated:
        return next((m for m in get_args(tp)[1:] if callable(m)), None)
    return None


def needs_reducer(writers: tuple[str, ...], parallel: set[str]) -> bool:
    return len(writers) > 1 or ANY_NODE in writers or any(w in parallel for w in writers)


def key_table() -> list[dict[str, str]]:
    """One row per state key, built from the annotations and the declared writers."""
    rows = []
    for workload, spec in WORKLOADS.items():
        hints = get_type_hints(spec["state"], include_extras=True)
        for key, tp in hints.items():
            reducer = reducer_of(tp)
            rows.append(
                {
                    "workload": workload,
                    "key": key,
                    "type": _type_name(tp),
                    "writers": ", ".join(spec["writers"][key]),
                    "reducer": reducer.__name__ if reducer else "single writer",
                }
            )
    return rows
