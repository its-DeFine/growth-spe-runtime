"""S6 evaluation records and pure checks (S6 evaluation design).

The held-out POOL holds candidate IDs and source pins only. Labels, scores, grades and
expected answers stay with the chief reviewer and never enter this repository. Every model is
closed (``contracts.Closed``) and also refuses label-like field names by name.

Checks are pure ``check_*`` functions. They return rejection codes and never raise.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

from pydantic import BeforeValidator, Field, StringConstraints, ValidationError, model_validator

from .contracts import ID, Closed, Hash, NonNegDecimal, NonNegInt, Pin, Time, Usage


def _iso(value: Any) -> Any:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


# contracts.Time plus ISO parsing first: a model-level "before" validator hands the model a
# Python dict, and strict mode alone would then refuse an ISO string.
Stamp = Annotated[Time, BeforeValidator(_iso)]

# Field-name fragments that mark a label, score or judgement. A pool or frozen-list record
# with a field name containing one of them is refused, even before the closed-model check.
LABEL_WORDS = (
    "label",
    "score",
    "grade",
    "expected",
    "answer",
    "reference",
    "verdict",
    "judg",
    "rubric",
    "bits",
    "reason",
)

# Topics of the 15 development runs (offline-comparison-r1 window headings: builder thread
# 3386, go-livepeer release v0.10.0, survey thread 3397). Topic IDs only, no content.
DEVELOPMENT_TOPICS = frozenset(
    {
        "forum.livepeer.org/t/3386",
        "forum.livepeer.org/t/3397",
        "github.com/livepeer/go-livepeer/releases/tag/v0.10.0",
    }
)


def _refuse_label_names(data: Any, *, allowed: frozenset[str] = frozenset()) -> Any:
    if isinstance(data, dict):
        for name in data:
            low = str(name).lower()
            if name not in allowed and any(word in low for word in LABEL_WORDS):
                raise ValueError(f"label-like field refused: {name}")
    return data


def topic_of(citation: str) -> str:
    """The topic of a source item: a forum thread, or the citation itself without scheme."""
    bare = re.sub(r"^https?://", "", citation)
    match = re.match(r"(forum\.livepeer\.org/t/\d+)", bare)
    return match.group(1) if match else bare


class PoolCandidate(Closed):
    """One source window: one source item at one retained local capture."""

    candidate_id: ID
    source_id: ID
    record_id: ID
    citation: ID
    captured_at: Stamp
    capture_path: ID
    content_sha256: Hash

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: Any) -> Any:
        return _refuse_label_names(data)


class HeldoutPool(Closed):
    schema_: Literal["spe.s6.heldout_pool.v1"] = Field(alias="schema")
    unit: Literal["source_window"]
    candidates: list[PoolCandidate]

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: Any) -> Any:
        return _refuse_label_names(data)


class DevelopmentRuns(Closed):
    schema_: Literal["spe.s6.development_runs.v1"] = Field(alias="schema")
    source_path: ID
    source_sha256: Hash
    run_ids: list[ID]

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: Any) -> Any:
        return _refuse_label_names(data)


class FrozenList(Closed):
    """The chief reviewer's frozen held-out list: IDs and the SHA-256 of the label file only."""

    schema_: Literal["spe.s6.heldout_frozen.v1"] = Field(alias="schema")
    candidate_ids: list[ID]
    label_file_sha256: Hash
    frozen_by: ID
    frozen_at: Stamp

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: Any) -> Any:
        return _refuse_label_names(data, allowed=frozenset({"label_file_sha256"}))


def check_pool(pool: HeldoutPool, dev: DevelopmentRuns, *, root: Path) -> list[str]:
    """Pool rules: unique IDs, disjoint from development by ID and topic, pins match files."""
    codes: list[str] = []
    ids = [c.candidate_id for c in pool.candidates]
    if not ids:
        codes.append("pool_empty")
    if len(ids) != len(set(ids)):
        codes.append("pool_duplicate_id")
    if set(ids) & set(dev.run_ids):
        codes.append("pool_id_is_development_run")
    if any(topic_of(c.citation) in DEVELOPMENT_TOPICS for c in pool.candidates):
        codes.append("pool_topic_is_development_topic")
    for c in pool.candidates:
        path = root / c.capture_path
        if not path.is_file():
            codes.append(f"capture_missing:{c.candidate_id}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != c.content_sha256:
            codes.append(f"content_sha256_mismatch:{c.candidate_id}")
    return codes


def check_frozen(frozen: FrozenList, pool: HeldoutPool, dev: DevelopmentRuns) -> list[str]:
    """Frozen-list rules: every ID in the pool, none a development run, no duplicates."""
    codes: list[str] = []
    pool_ids = {c.candidate_id for c in pool.candidates}
    if not frozen.candidate_ids:
        codes.append("frozen_empty")
    if len(frozen.candidate_ids) != len(set(frozen.candidate_ids)):
        codes.append("frozen_duplicate_id")
    if set(frozen.candidate_ids) - pool_ids:
        codes.append("frozen_id_not_in_pool")
    if set(frozen.candidate_ids) & set(dev.run_ids):
        codes.append("frozen_id_is_development_run")
    return codes


# ---------------------------------------------------------------- ObservationV2
# The closed kind allowlist. It is the same list as ``contracts.Artifact.kind``; the as-built
# v1 check (``phoenix.validate_observation``) allows only the first three. S8 appends
# ``operator_statement`` (S23) and ``plan`` (S25): one schema change, one test.
# Import rule: the sink imports this schema module, never the reverse (no phoenix, no httpx).
ObservationKind = Literal[
    "report", "opportunities", "scenarios", "discovery_incentives", "operator_statement", "plan"
]
OBSERVATION_KINDS: tuple[str, ...] = get_args(ObservationKind)

# S8 (S26): kinds whose artifact holds ideas or a plan. Their observations carry a rubric
# result reference; every other kind carries none. ``opportunities`` is the idea output,
# ``discovery_incentives`` the combined job that holds those ideas, ``plan`` the S25 plan.
RUBRIC_KINDS: frozenset[str] = frozenset({"opportunities", "discovery_incentives", "plan"})
RUBRIC_ID = "spe.rubric.v1"

Bounded = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:/+\-]{1,160}$")]
TraceID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
SpanID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


# ---------------------------------------------------------------- UsageRecord
UsageState = Literal["measured", "unknown", "zero"]
NO_MODEL = "no_model_invoked"


class TokenUsage(Closed):
    state: UsageState
    input_tokens: NonNegInt | None
    output_tokens: NonNegInt | None

    @model_validator(mode="after")
    def _rules(self) -> TokenUsage:
        counts = (self.input_tokens, self.output_tokens)
        if self.state == "measured" and None in counts:
            raise ValueError("measured tokens have both counts")
        if self.state == "unknown" and counts != (None, None):
            raise ValueError("unknown tokens have null counts; unknown is never zero")
        if self.state == "zero" and counts != (0, 0):
            raise ValueError("zero tokens have counts 0")
        return self


class CostUsage(Closed):
    state: UsageState
    amount: NonNegDecimal | None
    currency: ID | None
    price_pin: Pin | None

    @model_validator(mode="after")
    def _rules(self) -> CostUsage:
        if self.state == "measured" and None in (self.amount, self.currency, self.price_pin):
            raise ValueError("measured cost has amount, currency and price pin")
        if self.state == "unknown" and self.amount is not None:
            raise ValueError("unknown cost has a null amount; unknown is never zero")
        if self.state == "zero" and self.amount != 0:
            raise ValueError("zero cost has amount 0")
        return self


class UsageRecord(Closed):
    """Usage of one step. Zero only without a model call; unknown is kept, never zeroed."""

    step_id: ID
    invocation_id: ID | None
    model_call: bool
    tokens: TokenUsage
    cost: CostUsage
    reason: ID | None

    @model_validator(mode="after")
    def _rules(self) -> UsageRecord:
        states = (self.tokens.state, self.cost.state)
        if not self.model_call:
            if states != ("zero", "zero") or self.invocation_id is not None or self.reason != NO_MODEL:
                raise ValueError(
                    "a step without a model call is zero, no invocation, reason no_model_invoked"
                )
            return self
        if self.invocation_id is None:
            raise ValueError("a model call has an invocation id")
        if "zero" in states:
            raise ValueError("a step with a model call is never zero")
        if self.tokens.state == "measured" and (self.tokens.input_tokens, self.tokens.output_tokens) == (
            0,
            0,
        ):
            raise ValueError("a model call measured at 0 tokens is refused; use unknown (D-7)")
        if self.cost.state == "measured" and self.tokens.state != "measured":
            raise ValueError("cost is measured only when tokens are measured")
        if "unknown" in states and self.reason is None:
            raise ValueError("unknown usage needs a reason")
        return self

    def as_contract_usage(self) -> Usage:
        """The token part as ``contracts.Usage``: zero maps to not_applicable."""
        status = {"measured": "measured", "unknown": "unknown", "zero": "not_applicable"}[self.tokens.state]
        reason = None if self.tokens.state == "measured" else self.reason
        return Usage(
            status=status,
            input_tokens=self.tokens.input_tokens,
            output_tokens=self.tokens.output_tokens,
            reason=reason,
        )


class CostCeiling(Closed):
    amount: NonNegDecimal
    currency: ID


def check_cost_gate(records: list[UsageRecord], ceiling: CostCeiling | None) -> list[str]:
    """Pure cost gate. Returns sorted reason codes; an empty list means the gate passes."""
    codes: set[str] = set()
    if not records:
        codes.add("usage_missing")
    if any("unknown" in (r.tokens.state, r.cost.state) for r in records):
        codes.add("usage_unknown")
    model_runs = [r for r in records if r.model_call]
    if model_runs and ceiling is None:
        codes.add("ceiling_unset")
    if ceiling is not None:
        measured = [r.cost for r in model_runs if r.cost.state == "measured"]
        if any(c.currency != ceiling.currency for c in measured):
            codes.add("currency_mismatch")
        elif sum((c.amount for c in measured), start=Decimal(0)) > ceiling.amount:
            codes.add("cost_above_ceiling")
    return sorted(codes)


class ObservationInput(Closed):
    operation_digest: Hash


class ObservationOutput(Closed):
    artifact_digest: Hash
    kind: ObservationKind
    generated: Literal[True]


class RubricResultRef(Closed):
    """Reference to one rubric result (S26 ``spe.rubric.v1``), by digest only.

    It points at the runtime's own rubric output; it is not a label and not a review verdict.
    """

    rubric: Literal["spe.rubric.v1"]
    rubric_sha256: Hash
    result_digest: Hash


class ObservationV2(Closed):
    """Metadata-only observation, v2. Replaces v1 ``model_tokens`` with a usage record.

    ``usage`` is one ``UsageRecord`` (unknown stays unknown; zero only without a model call).
    ``rubric_result`` is required for ``RUBRIC_KINDS`` and null for every other kind (S8).
    ``trace_id`` / ``span_id`` keep these exact names; S15 links spans into them.
    """

    schema_: Literal["spe.observation.v2"] = Field(alias="schema")
    workflow_version: Bounded
    task_id: Bounded
    revision_id: Bounded
    run_id: Bounded | None = None
    stage: Bounded
    observed_at: Bounded
    trace_id: TraceID | None
    span_id: SpanID | None
    input: ObservationInput
    observation: ObservationOutput
    usage: UsageRecord
    rubric_result: RubricResultRef | None
    reference: None
    reference_origin: Literal["unlabelled"]
    privacy: Literal["allowlisted_metadata_only"]
    training_permitted: Literal[False]

    @model_validator(mode="after")
    def _rubric(self) -> ObservationV2:
        needs = self.observation.kind in RUBRIC_KINDS
        if needs and self.rubric_result is None:
            raise ValueError("an idea or plan observation carries a rubric result reference")
        if not needs and self.rubric_result is not None:
            raise ValueError("only idea and plan observations carry a rubric result reference")
        return self


def check_observation(raw: str) -> list[str]:
    """Check a v2 observation. Any other schema, v1 included, is refused by its own schema
    check here; the v1 sink check stays in ``phoenix``. Returns codes; never raises."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return ["observation_not_json"]
    schema = payload.get("schema") if isinstance(payload, dict) else None
    if schema != "spe.observation.v2":
        return ["observation_schema_not_v2"]
    obs = payload.get("observation")
    kind = obs.get("kind") if isinstance(obs, dict) else None
    if isinstance(kind, str) and kind in RUBRIC_KINDS and payload.get("rubric_result") is None:
        return ["observation_rubric_result_missing"]
    try:
        ObservationV2.model_validate_json(raw)
    except ValidationError:
        return ["observation_v2_rejected"]
    return []
