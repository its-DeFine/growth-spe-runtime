"""JSON payloads for the existing SPE contracts. Decode only registered SPE types."""

from dataclasses import fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
import json
from types import MappingProxyType
from typing import Any, get_type_hints

from . import (
    built, contracts, evaluation, gap_loop, interfaces, knowledge, knowledge_edition,
    knowledge_intake, knowledge_spe, model_port, operator_intake, opportunity,
    opportunity_triage, plan_loop, plan_outbox, plan_writer, receipt_verifier, review_authority, routes,
    run_scoring, skeleton, state,
)
from .contracts import Closed
from .execution import Replace
from .state import reducer_of

_TAG = "$spe"
_TYPES = {
    f"{cls.__module__}.{cls.__name__}": cls
    for mod in (
        built, contracts, evaluation, interfaces, knowledge, knowledge_edition, model_port,
        operator_intake, opportunity_triage, plan_loop, plan_writer, review_authority, routes, run_scoring, state,
    )
    for cls in vars(mod).values()
    if isinstance(cls, type) and cls.__module__ == mod.__name__
    and (issubclass(cls, (Closed, Enum)) or is_dataclass(cls))
}

SCHEMAS = {
    "knowledge": (knowledge.W1State, knowledge.KnowledgeGraphInput, knowledge.W1Output),
    "desks": (interfaces.KnowledgeState, None, interfaces.KnowledgeDeskUpdate),
    "intake": (knowledge_intake.IntakeState, None, None),
    "spe": (knowledge_spe.SPEState, None, None),
    "opportunity": (opportunity.OpportunityRunState, interfaces.OpportunityGraphInput, None),
    "shortlist": (interfaces.OpportunityState, interfaces.OpportunityGraphInput, interfaces.ShortlistUpdate),
    "challenger": (interfaces.OpportunityState, None, interfaces.ChallengeUpdate),
    "lever_join": (interfaces.OpportunityState, None, interfaces.ChallengeUpdate),
    "triage": (opportunity_triage.TriageState, None, None),
    "plan": (interfaces.PlanState, interfaces.PlanGraphInput, None),
    "plan_review": (plan_outbox.PlanReviewState, plan_outbox.PlanReviewInput, None),
    "plan_loop": (plan_loop.LoopState, None, None),
    "gap": (gap_loop.GapLoopState, gap_loop.GapLoopInput, None),
    "review": (interfaces.ReviewState, None, None),
    "final_review": (receipt_verifier.FinalReviewState, None, None),
    "design_desk": (state.KnowledgeState, None, skeleton.DeskOutput),
    "design_discover": (state.OpportunityState, None, skeleton.DiscoverOutput),
    "design_evaluate": (skeleton.EvaluateState, skeleton.EvaluateInput, skeleton.EvaluateOutput),
    "design_incentive": (state.OpportunityState, None, skeleton.IncentiveOutput),
    "design_knowledge": (state.KnowledgeState, state.KnowledgeInput, state.KnowledgeOutput),
    "design_opportunity": (state.OpportunityState, state.OpportunityInput, state.OpportunityOutput),
    "design_gap": (state.GapLoopState, state.GapLoopInput, state.GapLoopOutput),
    **{kind: (built.BuiltState, None, None) for kind in built.KINDS},
}


def _state_layout(schema: type, inputs: type | None, outputs: type | None) -> tuple:
    fields = get_type_hints(schema, include_extras=True)
    reducers = {
        name: reducer for name, annotation in fields.items()
        if (reducer := reducer_of(annotation)) is not None
    }
    return (
        frozenset(fields),
        frozenset(get_type_hints(inputs) if inputs is not None else fields),
        frozenset(get_type_hints(outputs) if outputs is not None else fields),
        MappingProxyType(reducers),
    )


# Resolve Python forward references once outside the workflow sandbox. Replays
# read the same immutable layout without consulting sandboxed module globals.
_LAYOUTS = {kind: _state_layout(*schemas) for kind, schemas in SCHEMAS.items()}


def encode(value: Any) -> Any:
    if isinstance(value, Replace):
        return {_TAG: "replace", "value": encode(value.value)}
    if isinstance(value, tuple):
        return {_TAG: "tuple", "value": [encode(item) for item in value]}
    if isinstance(value, list):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        body = {name: encode(item) for name, item in value.items()}
        return {_TAG: "dict", "value": body} if _TAG in body else body
    if isinstance(value, Enum):
        return {_TAG: "enum", "type": _type_key(value), "value": value.value}
    if isinstance(value, Closed):
        return {_TAG: "model", "type": _type_key(value), "value": value.model_dump_json(by_alias=True)}
    if is_dataclass(value):
        return {_TAG: "record", "type": _type_key(value),
                "value": {item.name: encode(getattr(value, item.name)) for item in fields(value)}}
    if isinstance(value, datetime):
        return {_TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {_TAG: "decimal", "value": str(value)}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported activity payload type {type(value).__name__}")


def _type_key(value: object) -> str:
    cls = type(value)
    key = f"{cls.__module__}.{cls.__name__}"
    if key not in _TYPES:
        raise TypeError(f"Unregistered activity payload type {key}")
    return key


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if _TAG not in value:
        return {name: decode(item) for name, item in value.items()}
    tag, body = value[_TAG], value["value"]
    if tag == "tuple":
        return tuple(decode(item) for item in body)
    if tag == "replace":
        return Replace(decode(body))
    if tag == "dict":
        return {name: decode(item) for name, item in body.items()}
    if tag == "decimal":
        return Decimal(body)
    if tag == "datetime":
        return datetime.fromisoformat(body)
    cls = _TYPES[value["type"]]
    if tag == "model" and issubclass(cls, Closed):
        return cls.model_validate_json(body)
    if tag == "enum" and issubclass(cls, Enum):
        return cls(body)
    if tag == "record" and is_dataclass(cls):
        return cls(**decode(body))
    raise ValueError("Invalid typed activity payload")


def wire_json(value: Any) -> str:
    return json.dumps(encode(value), separators=(",", ":"), sort_keys=True, allow_nan=False)


class WorkflowState:
    """Apply the existing field reducers in deterministic order. Filter only declared fields."""

    def __init__(self, kind: str, initial: dict, *, retained: dict | None = None) -> None:
        self.fields, allowed, self.outputs, self.reducers = _LAYOUTS[kind]
        self.values = {name: () for name in self.reducers}
        if retained:
            self.values.update({key: value for key, value in retained.items() if key in self.fields})
        self.apply({key: value for key, value in initial.items() if key in allowed})

    def apply(self, update: dict) -> None:
        for name, value in update.items():
            if name in self.fields:
                reducer = self.reducers.get(name)
                if isinstance(value, Replace):
                    self.values[name] = value.value
                elif reducer is not None:
                    self.values[name] = reducer(self.values[name], value)
                else:
                    self.values[name] = value

    def output(self) -> dict:
        return {name: value for name, value in self.values.items() if name in self.outputs}
