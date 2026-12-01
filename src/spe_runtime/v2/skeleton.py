"""Standalone S3 design fixtures, with model boundaries on native Activities."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Protocol, TypedDict, get_args, get_type_hints


from ..contracts import digest
from . import state as s
from .contracts import Bundle, Candidate, Pin
from .execution import Workload
from .interfaces import Desk

# Placeholder bounds. S12 sets the real values from the release limits (open point OP7).
SOURCE_TIMEOUT = timedelta(minutes=10)
DESK_TIMEOUT = timedelta(minutes=30)

DESKS: tuple[Desk, ...] = get_args(Desk)
SCOUTS = ("buyer_scout", "capability_scout", "market_transfer_scout")


def _slice(name: str, schema: type, keys: tuple[str, ...]) -> type:
    hints = get_type_hints(schema, include_extras=True)
    return TypedDict(name, {key: hints[key] for key in keys})


DeskOutput = _slice("DeskOutput", s.KnowledgeState, ("returns", "failures"))
DiscoverOutput = _slice("DiscoverOutput", s.OpportunityState, ("candidates", "failures"))
EvaluateOutput = _slice("EvaluateOutput", s.OpportunityState, ("candidates", "gaps", "failures"))
IncentiveOutput = _slice("IncentiveOutput", s.OpportunityState, ("gaps", "failures"))
EvaluateInput = TypedDict("EvaluateInput", {"bundle": Bundle, "candidate": Candidate})
EvaluateState = TypedDict(
    "EvaluateState", get_type_hints(s.OpportunityState, include_extras=True) | {"candidate": Candidate}
)


class ModelPort(Protocol):
    """The only way a node reaches a model. S11 adds the real port and its fixtures."""

    def complete(self, role: str, request: Mapping[str, Any]) -> dict[str, Any]: ...


class NoModel:
    """Skeleton port: records the role, returns an empty update, calls nothing."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, role: str, request: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(role)
        return {}


def incentive_gap_pin(candidate: Candidate) -> Pin:
    """Gap pin for an unknown incentive fit, keyed by the question like the ledger's
    question_key (workload_contract.py:223). The full Gap record is raised in S12."""
    question = {"candidate": candidate.pin.id, "question": "incentive_fit"}
    return Pin(id=f"gap-{candidate.pin.id}-incentive-fit", version="v1", sha256=digest(question))


def _wait_for_knowledge(state: Mapping[str, Any]) -> dict[str, Any]:
    """Record the Knowledge request as a gap pin; the candidate waits. Built through
    Candidate.model_validate so its rules run (waiting_knowledge needs at least one gap)."""
    waiting = []
    for x in [state["candidate"]] if state.get("candidate") else []:
        body = x.model_dump(by_alias=True, mode="json")
        pin = incentive_gap_pin(x).model_dump(mode="json")
        body["gaps"] = body["gaps"] + ([pin] if pin not in body["gaps"] else [])
        body["state"] = "waiting_knowledge"
        waiting.append(Candidate.model_validate(body))
    return {"candidates": tuple(waiting)}


def result_pin(candidate: Candidate) -> Pin:
    """Result pin of the independent run, keyed like the ledger's result key 'initial:<id>'
    (workload_contract.py:338). The result body is computed by run_independent in S10."""
    key = {"candidate": candidate.pin.id, "result": "initial"}
    return Pin(id=f"result-{candidate.pin.id}-initial", version="v1", sha256=digest(key))


def _run_independent(candidate: Candidate) -> Candidate:
    """Graph side of OfflineContract.run_independent (ledger ready -> evaluated, :343/:354):
    the candidate is completed with its result pin. The ledger call is wired in S10."""
    body = candidate.model_dump(by_alias=True, mode="json")
    body |= {"state": "completed", "result": result_pin(candidate).model_dump(mode="json")}
    return Candidate.model_validate(body)


def _evaluate_independent(state: Mapping[str, Any]) -> dict[str, Any]:
    """challenge_join (OP11, Chief S4-4a): the only writer of ledger 'evaluated'. It runs once,
    after all three challengers. Guards: the candidate is ready (run_independent's from-state,
    workload_contract.py:343), and this candidate has no waiting_knowledge copy, so the
    IncentiveFit.unknown path never calls run_independent."""
    x = state.get("candidate")
    if x is None or x.state != "ready":
        return {}
    if any(c.pin.id == x.pin.id and c.state == "waiting_knowledge" for c in state.get("candidates") or ()):
        return {}
    return {"candidates": (_run_independent(x),)}


def _park_by_review(state: Mapping[str, Any]) -> dict[str, Any]:
    """W2.park_candidate (OP16, Chief S4-4a option c; S4-4d D1): the only writer of ledger
    'parked_by_review', from 'evaluated' only: a completed copy whose result is its own
    initial result pin (OP11). waiting_knowledge copies are left unchanged; GAP stays their
    only exit owner. The ledger call (OfflineContract.park_by_review) is wired in S10."""
    parked = tuple(
        Candidate.model_validate(x.model_dump(by_alias=True, mode="json") | {"state": "parked_by_review"})
        for x in state.get("candidates") or ()
        if x.state == "completed" and x.result == result_pin(x)
    )
    return {"candidates": parked} if parked else {}


# The S3 design fixtures keep their route table and candidate behavior. Only
# their optionally injected model callbacks need Activities.
def _model_steps(port: ModelPort | None, *roles: str) -> dict:
    port = port or NoModel()

    def bind(role):
        def complete(state):
            return port.complete(role, {})
        return complete

    return {role: bind(role) for role in roles}


def desk_graph(state_cls: type = s.KnowledgeState, port: ModelPort | None = None):
    return Workload("design_desk", state_cls, _model_steps(port, "analyst"), output=DeskOutput)


def discover_graph(port: ModelPort | None = None):
    return Workload("design_discover", s.OpportunityState, _model_steps(port, *SCOUTS, "synthesis_editor"),
                    output=DiscoverOutput)


def incentive_graph(port: ModelPort | None = None):
    return Workload("design_incentive", s.OpportunityState, _model_steps(port, "diagnose", "compare"),
                    output=IncentiveOutput)


def evaluate_graph(port: ModelPort | None = None, choose: Mapping[str, str] | None = None):
    steps = _model_steps(port, "demand_reviewer", "delivery_reviewer", "diagnose", "compare")
    return Workload("design_evaluate", EvaluateState, steps, EvaluateInput, EvaluateOutput,
                    metadata=dict(choose or {}))


def knowledge_builder(port: ModelPort | None = None, choose: Mapping[str, str] | None = None):
    return Workload("design_knowledge", s.KnowledgeState, _model_steps(port, "analyst"),
                    s.KnowledgeInput, s.KnowledgeOutput, metadata=dict(choose or {}))


def opportunity_builder(port: ModelPort | None = None, choose: Mapping[str, str] | None = None):
    return Workload(
        "design_opportunity", s.OpportunityState,
        _model_steps(port, *SCOUTS, "synthesis_editor", "demand_reviewer", "delivery_reviewer", "diagnose", "compare"),
        s.OpportunityInput, s.OpportunityOutput, metadata=dict(choose or {}),
    )


def gap_loop_builder(port: ModelPort | None = None, choose: Mapping[str, str] | None = None):
    return Workload("design_gap", s.GapLoopState, _model_steps(port, "analyst"),
                    s.GapLoopInput, s.GapLoopOutput, metadata=dict(choose or {}))


BUILDERS = {"W1": knowledge_builder, "W2": opportunity_builder, "GAP": gap_loop_builder}
SUBGRAPHS = {
    "desk": desk_graph,
    "W2.discover": discover_graph,
    "W2.evaluate_candidate": evaluate_graph,
    "W2.incentive_reviewer": incentive_graph,
}
