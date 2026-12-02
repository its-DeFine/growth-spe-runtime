"""Offline stage-b datasets and deterministic rubric scorecards."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from fractions import Fraction
from typing import Annotated, Literal, Protocol

from pydantic import Field, TypeAdapter, model_validator

from .contracts import ID, Closed, Hash
from .evaluation import FrozenList, ObservationV2, SpanID, TraceID, _refuse_label_names
from .trace_export import Bounded, Criterion, ScoreResult

MIN_ROUNDS = 10


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class _CriterionResult(Closed):
    result: ScoreResult
    value: Annotated[float, Field(ge=0, le=1)] | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: object) -> object:
        return _refuse_label_names(data)


class _RunScoreRow(Closed):
    schema_: Literal["spe.run_score_row.v1"] = Field(alias="schema")
    trace_id: TraceID | None
    span_id: SpanID | None
    task_id: Bounded
    revision_id: Bounded
    stage: Bounded
    run_id: Bounded
    rubric_version: Bounded | None
    artifact_digest: Hash | None = None
    scores: dict[Criterion, _CriterionResult]

    @model_validator(mode="before")
    @classmethod
    def _no_labels(cls, data: object) -> object:
        # Only the stage-a schema's result container and version are exceptions.
        _refuse_label_names(data, allowed=frozenset({"scores", "rubric_version"}))
        if isinstance(data, dict):
            _refuse_label_names(data.get("scores"))
        return data

    @model_validator(mode="after")
    def _score_version(self) -> _RunScoreRow:
        if bool(self.scores) != (self.rubric_version is not None):
            raise ValueError("a rubric version is required exactly when scores are present")
        return self


class OfflinePhoenixDataset:
    """One in-memory dataset. Its version pins the exact rows, including trace links."""

    def __init__(self, name: str, *, minimum_rounds: int = MIN_ROUNDS) -> None:
        self._minimum_rounds = TypeAdapter(Annotated[int, Field(ge=1)]).validate_python(
            minimum_rounds, strict=True
        )
        self._name = TypeAdapter(Bounded).validate_python(name, strict=True)
        self._rows: dict[tuple[str, str, str, str], bytes] = {}

    def collect(self, raw: dict[str, object]) -> None:
        """Collect a stage-a row; exact retry is a no-op, conflicting retry is refused."""
        row = _RunScoreRow.model_validate(raw)
        self._collect(row)

    def collect_observed(self, raw: dict[str, object], observation: dict[str, object]) -> None:
        """Collect a stage-a score only when the v2 observation names the same artifact and span."""
        row = _RunScoreRow.model_validate(raw)
        observed = ObservationV2.model_validate_json(_json(observation))
        if (
            row.trace_id is None
            or row.span_id is None
            or (row.trace_id, row.span_id) != (observed.trace_id, observed.span_id)
            or (row.task_id, row.revision_id, row.stage)
            != (observed.task_id, observed.revision_id, observed.stage)
            or row.run_id != observed.run_id
            or row.artifact_digest != observed.observation.artifact_digest
        ):
            raise ValueError("observation does not match the scored span and artifact")
        self._collect(row)

    def _collect(self, row: _RunScoreRow) -> None:
        key = (row.task_id, row.revision_id, row.run_id, row.stage)
        payload = row.model_dump(mode="json", by_alias=True)
        if row.artifact_digest is None:
            del payload["artifact_digest"]
        encoded = _json(payload)
        if self._rows.setdefault(key, encoded) != encoded:
            raise ValueError("conflicting score row for run stage")

    def experiment(self, *, smoke: bool = False) -> bytes:
        """Return a canonical JSON scorecard (suitable for saving verbatim)."""
        rows = [json.loads(self._rows[key]) for key in sorted(self._rows)]
        rounds = len({key[:3] for key in self._rows})
        if not rounds or (rounds < self._minimum_rounds and not smoke):
            raise ValueError(
                f"experiment needs at least {self._minimum_rounds} rounds (or nonempty smoke data)"
            )

        # Rule evaluator: count all outcomes per rubric, stage and criterion. Do not
        # average away failures or treat an unscored stage as a pass.
        outcomes: dict[tuple[str, str, str], Counter[str]] = {}
        for row in rows:
            for criterion, score in row["scores"].items():
                key = (row["rubric_version"], row["stage"], criterion)
                outcomes.setdefault(key, Counter())[score["result"]] += 1
        report = {
            "schema": "spe.dataset_experiment.v1",
            "dataset": self._name,
            "dataset_version": _digest(
                _json({"schema": "spe.run_score_dataset.v1", "name": self._name, "rows": rows})
            ),
            "rounds": rounds,
            "rows": len(rows),
            "smoke": smoke,
            "unscored_rows": sum(not row["scores"] for row in rows),
            "scorecard": [
                {
                    "rubric_version": rubric,
                    "stage": stage,
                    "criterion": criterion,
                    **{result: counts[result] for result in ("pass", "fail", "unknown")},
                }
                for (rubric, stage, criterion), counts in sorted(outcomes.items())
            ],
        }
        return _json({**report, "report_sha256": _digest(_json(report))})


class ExternalLabels(Protocol):
    """Read the label keeper's pinned JSON bytes, not a file in the dataset."""

    def read(self) -> bytes: ...


def heldback_not_worse(
    frozen: FrozenList,
    baseline: dict[str, bool],
    v2: dict[str, bool],
    *,
    labels: ExternalLabels,
) -> bool:
    """Compare fact precision on the exact frozen cohort, with no label persistence."""
    cohort = set(frozen.candidate_ids)
    if not cohort or len(cohort) != len(frozen.candidate_ids):
        raise ValueError("invalid frozen cohort")

    adapter = TypeAdapter(dict[ID, bool])
    baseline = adapter.validate_python(baseline, strict=True)
    v2 = adapter.validate_python(v2, strict=True)
    if baseline.keys() != cohort or v2.keys() != cohort:
        raise ValueError("predictions must cover the frozen cohort exactly")

    raw = labels.read()
    if _digest(raw) != frozen.label_file_sha256:
        raise ValueError("external label pin mismatch")
    reference = adapter.validate_json(raw, strict=True)
    if reference.keys() != cohort:
        raise ValueError("external labels must cover the frozen cohort exactly")

    def precision(predictions: dict[str, bool]) -> Fraction:
        positives = {candidate for candidate, positive in predictions.items() if positive}
        return Fraction(sum(reference[candidate] for candidate in positives), len(positives) or 1)

    return precision(v2) >= precision(baseline)
