"""Deterministic artifact scoring and the optional graph telemetry hook."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Literal

from opentelemetry.trace import Tracer

from ..contracts import digest
from .contracts import Context, ModelReceipt, Pin
from .evaluation import RUBRIC_ID, RUBRIC_KINDS, CostUsage, RubricResultRef, TokenUsage, UsageRecord
from .model_port import FIXTURE_CURRENCY
from .observation import ObserverV2, usage_from_receipt
from .trace_export import (
    RunIds,
    RunScore,
    ScoreResult,
    attach_run_scores,
    build_trace_route,
    link_fields,
    run_span,
)

LOG = logging.getLogger(__name__)
ObservationOutcome = Literal["recorded", "replayed", "refused"]
IDEA_GATES = tuple(f"g{n}" for n in range(1, 7))

# Versioned rule manifest. Changing rule semantics requires a new pin.
RULES = {
    "version": RUBRIC_ID,
    "edition": ("evidence_present", "evidence_identified"),
    "ideas": IDEA_GATES,
    "plan": ("goal_named", "recommendations_match_goal", "within_budget", "testable"),
    "aggregation": "fail_before_unknown_before_pass; empty_is_unknown",
}


def _result(checks: Iterable[bool | None]) -> ScoreResult:
    results = set(checks)
    if False in results:
        return "fail"
    return "pass" if results == {True} else "unknown"


def score_artifact(kind: str, body: dict) -> tuple[RunScore, ...]:
    """Evaluate evidence structure, not truth, and never infer absent rubric gates."""
    if kind == "report":
        evidence = body.get("facts", body.get("items", ()))
        checks = {
            "evidence_present": _result([bool(evidence)]),
            "evidence_identified": _result(
                bool(row.get("sha256") or (row.get("citation") and row.get("record_id"))) for row in evidence
            ),
        }
    elif kind in RUBRIC_KINDS - {"plan"}:
        criteria = body.get("criteria", {})
        checks = {
            gate: _result(
                {"pass": True, "fail": False}.get(
                    next((row["verdict"] for row in rows if row["gate"].lower() == gate), "unknown")
                )
                for rows in criteria.values()
            )
            for gate in IDEA_GATES
        }
    elif kind == "plan":
        ideas = body["ideas"]
        checks = {
            "goal_named": ("unknown" if body["goal_id"] is None and not ideas
                           else _result([bool((body["goal_id"] or "").strip())])),
            "recommendations_match_goal": _result(row["goal_id"] == body["goal_id"] for row in ideas),
            "within_budget": _result(Decimal(row["cost"]) <= Decimal(row["budget"]) for row in ideas),
            "testable": _result(
                bool(
                    row["stop_rule"].strip()
                    and row["actions"]
                    and all(a["measure"].strip() for a in row["actions"])
                )
                for row in ideas
            ),
        }
    else:
        return ()
    return tuple(
        RunScore(criterion=key, result=result, rubric_version=RUBRIC_ID) for key, result in checks.items()
    )


def _run_usage(
    stage: str,
    receipts: Sequence[ModelReceipt],
    usage: Sequence[UsageRecord],
    *,
    price_pin: Pin | None,
    synthetic: bool,
) -> UsageRecord:
    by_invocation = {row.invocation_id: row for row in usage if row.model_call}
    for receipt in receipts:
        row = usage_from_receipt(stage, receipt, price_pin=price_pin)
        if row.model_call:
            by_invocation[row.invocation_id] = row
    records = list(by_invocation.values())
    if not records:
        return usage_from_receipt(stage, None)
    synthetic = synthetic or any(
        row.cost.currency == FIXTURE_CURRENCY or (row.reason or "").startswith("fixture_") for row in records
    )
    measured = all(row.tokens.state == "measured" for row in records)
    tokens = TokenUsage(
        state="measured" if measured else "unknown",
        input_tokens=sum(row.tokens.input_tokens for row in records) if measured else None,
        output_tokens=sum(row.tokens.output_tokens for row in records) if measured else None,
    )
    prices = {(row.cost.currency, row.cost.price_pin) for row in records if row.cost.state == "measured"}
    if not synthetic and len(prices) == 1 and all(row.cost.state == "measured" for row in records):
        currency, pin = prices.pop()
        cost = CostUsage(
            state="measured",
            amount=sum((row.cost.amount for row in records), Decimal(0)),
            currency=currency,
            price_pin=pin,
        )
    else:
        cost = CostUsage(state="unknown", amount=None, currency=None, price_pin=None)
    return UsageRecord(
        step_id=stage,
        invocation_id=records[0].invocation_id if len(records) == 1 else digest(sorted(by_invocation)),
        model_call=True,
        tokens=tokens,
        cost=cost,
        reason="synthetic_fixture_usage"
        if synthetic
        else "run_usage_incomplete"
        if "unknown" in (tokens.state, cost.state)
        else None,
    )


class RunScoring(Tracer):
    """A tracer-compatible hook; plain tracers remain valid and do not write observations."""

    def __init__(self, observer: ObserverV2, tracer: Tracer | None = None, *, synthetic: bool = False):
        self.observer = observer
        self.tracer = tracer if tracer is not None else build_trace_route().tracer
        self.synthetic = synthetic

    def start_as_current_span(self, *args, **kwargs):
        return self.tracer.start_as_current_span(*args, **kwargs)

    def start_span(self, *args, **kwargs):
        return self.tracer.start_span(*args, **kwargs)

    def record(
        self,
        context: Context,
        stage: str,
        kind: str,
        body: dict,
        *,
        artifact_pin: Pin | None = None,
        receipts: Sequence[ModelReceipt] = (),
        usage: Sequence[UsageRecord] = (),
        price_pin: Pin | None = None,
    ) -> ObservationOutcome:
        try:
            ids = RunIds(
                task_id=context.task_id, revision_id=context.revision_id, stage=stage, run_id=context.run_id
            )
            artifact_digest = digest(body)
            if artifact_pin is not None and artifact_pin.sha256 != artifact_digest:
                raise ValueError("observation_artifact_pin_mismatch")
            with run_span(self.tracer, ids) as span:
                span.set_attribute("spe.artifact_digest", artifact_digest)
                try:
                    prior = self.observer.find(
                        context.task_id,
                        context.revision_id,
                        context.operation_id,
                        stage,
                        run_id=context.run_id,
                    )
                    if prior is not None:
                        if prior["observation"]["artifact_digest"] != artifact_digest:
                            raise ValueError("observation_artifact_conflict")
                        span.set_attribute("spe.observation.outcome", "replayed")
                        return "replayed"
                    scores = score_artifact(kind, body)
                    rubric = None
                    if kind in RUBRIC_KINDS:
                        rubric = RubricResultRef(
                            rubric=RUBRIC_ID,
                            rubric_sha256=digest(RULES),
                            result_digest=digest(
                                [artifact_digest, [score.model_dump(mode="json") for score in scores]]
                            ),
                        )
                    record = _run_usage(stage, receipts, usage, price_pin=price_pin, synthetic=self.synthetic)
                    if record.reason == "synthetic_fixture_usage":
                        span.set_attribute("spe.usage.origin", "synthetic_fixture")
                    observed = self.observer.record(
                        task_id=context.task_id,
                        revision_id=context.revision_id,
                        operation_id=context.operation_id,
                        stage=stage,
                        observed_at=context.cutoff.isoformat(),
                        kind=kind,
                        artifact=body,
                        artifact_digest=artifact_digest,
                        run_id=context.run_id,
                        usage=record,
                        rubric_result=rubric,
                        span=span,
                    )
                    links = link_fields(span)
                    if any(observed[key] != value for key, value in links.items()):
                        span.set_attribute("spe.observation.outcome", "replayed")
                        return "replayed"
                    if scores and links["span_id"] is not None:
                        attach_run_scores(span, scores)
                except Exception:
                    span.set_attribute("spe.observation.outcome", "refused")
                    raise
                span.set_attribute("spe.observation.outcome", "recorded")
                return "recorded"
        except Exception:  # noqa: BLE001 - isolate telemetry from the business job
            # Do not log payloads, exception messages, or tracebacks from external adapters.
            LOG.warning("run observation refused")
            return "refused"


def record_scored_run(
    tracer: Tracer | RunScoring | None, context: Context, stage: str, kind: str, body: dict, **kwargs
) -> ObservationOutcome | None:
    """Stage-node adapter for the optional tracer parameter on each workload."""
    if isinstance(tracer, RunScoring):
        return tracer.record(context, stage, kind, body, **kwargs)
    return None
