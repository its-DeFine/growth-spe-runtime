"""S15 trace route: one exporter, off by default, with per-run scores on the trace.

Design: evaluation design, section 5 (S6), and engineering note S15.

- ONE route. The runtime ``TracerProvider`` gets at most one span processor with one
  exporter, sent to one collector endpoint. Phoenix is the primary destination; SigNoz is
  an optional second destination of the SAME route (the collector fans out). The runtime
  never adds a second exporter, so a second destination cannot double the span stream.
- OFF by default. ``TraceExportConfig()`` exports nothing: no exporter is built, the
  exporter factory is never called and no network is touched.
- Stage (a) evaluation (owner, 27 Nov 18:53): scores computed in the runtime are attached
  to the run's span as attributes ``spe.score.<criterion>`` plus one ``spe.score`` event
  per criterion, under the fixed schema ``spe.score.v1``. ``score_rows`` turns exported
  spans into the ``spe.run_score_row.v1`` rows that S16 collects into a dataset.
- A failed export never blocks, repeats or changes the business job.

This module imports only the OpenTelemetry API/SDK and pydantic. It names no host
application and reads no host files.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span, Tracer, format_span_id, format_trace_id
from pydantic import Field, StringConstraints, field_validator, model_validator

from .contracts import Closed

LOG = logging.getLogger(__name__)

SCORE_SCHEMA = "spe.score.v1"
ROW_SCHEMA = "spe.run_score_row.v1"
SCORE_PREFIX = "spe.score."
SCORE_EVENT = "spe.score"
_RESERVED = {"schema", "rubric_version"}
RUN_ATTRS = ("task_id", "revision_id", "stage", "run_id")
TRACER_NAME = "spe-runtime-v2"

Destination = Literal["phoenix", "signoz"]
Criterion = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Bounded = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:/+\-]{1,160}$")]
Endpoint = Annotated[str, StringConstraints(pattern=r"^https?://[A-Za-z0-9_.:/\-]{1,240}$")]
ScoreResult = Literal["pass", "fail", "unknown"]


class TraceExportConfig(Closed):
    """Trace route configuration. The default is OFF and exports nothing.

    ``destinations`` are names the ONE collector route fans out to; they never add a
    runtime exporter. Phoenix is always the first destination; SigNoz is optional.
    """

    enabled: bool = False
    endpoint: Endpoint | None = None
    destinations: tuple[Destination, ...] = ("phoenix",)

    @model_validator(mode="after")
    def _one_route(self) -> TraceExportConfig:
        if len(set(self.destinations)) != len(self.destinations):
            raise ValueError("trace_destination_repeated")
        if not self.destinations or self.destinations[0] != "phoenix":
            raise ValueError("trace_phoenix_not_primary")
        if self.enabled and self.endpoint is None:
            raise ValueError("trace_endpoint_missing")
        return self


class RunIds(Closed):
    task_id: Bounded
    revision_id: Bounded
    stage: Bounded
    run_id: Bounded


class RunScore(Closed):
    """One per-run score. ``value`` is optional (rank criteria); ``result`` is required."""

    criterion: Criterion
    result: ScoreResult
    rubric_version: Bounded
    value: float | None = Field(default=None, ge=0, le=1)

    @field_validator("criterion")
    @classmethod
    def _not_reserved(cls, criterion: str) -> str:
        if criterion in _RESERVED:
            raise ValueError("score_criterion_reserved")
        return criterion


ExporterFactory = Callable[[TraceExportConfig], SpanExporter]


class _Guarded(SpanExporter):
    """Wraps the one exporter so an export error never reaches the business job."""

    def __init__(self, inner: SpanExporter) -> None:
        self.inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            return self.inner.export(spans)
        except Exception:  # export must never block the job
            LOG.warning("trace export failed; job continues", exc_info=True)
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        try:
            self.inner.shutdown()
        except Exception:
            LOG.warning("trace exporter shutdown failed", exc_info=True)


class TraceRoute:
    """The runtime's single trace route. ``exporter`` is None when export is off."""

    def __init__(self, config: TraceExportConfig, exporter: SpanExporter | None) -> None:
        self.config = config
        self.exporter = exporter
        self.provider = TracerProvider()
        self.processor_count = 0
        if exporter is not None:
            self.provider.add_span_processor(SimpleSpanProcessor(_Guarded(exporter)))
            self.processor_count = 1

    @property
    def tracer(self) -> Tracer:
        return self.provider.get_tracer(TRACER_NAME)

    def shutdown(self) -> None:
        self.provider.shutdown()


def _otlp_factory(config: TraceExportConfig) -> SpanExporter:
    # Lazy import: the OTLP exporter is not a runtime dependency and is never used in tests.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-not-found]
        OTLPSpanExporter,
    )

    return OTLPSpanExporter(endpoint=config.endpoint)


def build_trace_route(
    config: TraceExportConfig | None = None, exporter_factory: ExporterFactory | None = None
) -> TraceRoute:
    """Build the one route. Off (the default) builds no exporter and calls no factory."""
    config = config or TraceExportConfig()
    if not config.enabled:
        return TraceRoute(config, None)
    factory = exporter_factory or _otlp_factory
    return TraceRoute(config, factory(config))


# ------------------------------------------------------------------ run spans and scores
@contextmanager
def run_span(tracer: Tracer, ids: RunIds) -> Iterator[Span]:
    """Start the run's stage span carrying the run's IDs as ``spe.run.*`` attributes."""
    attrs = {f"spe.run.{key}": getattr(ids, key) for key in RUN_ATTRS}
    with tracer.start_as_current_span(
        f"spe.run.{ids.stage}", attributes=attrs, record_exception=False, set_status_on_exception=False
    ) as span:
        yield span


def attach_run_scores(span: Span, scores: Sequence[RunScore]) -> None:
    """Attach per-run scores to the run's span (Phoenix stage a). Repeated criterion refused."""
    if (getattr(span, "attributes", None) or {}).get("spe.score.schema") == SCORE_SCHEMA:
        raise ValueError("run_scores_already_attached")
    names = [score.criterion for score in scores]
    if len(set(names)) != len(names):
        raise ValueError("score_criterion_repeated")
    versions = {score.rubric_version for score in scores}
    if len(versions) > 1:
        raise ValueError("score_rubric_mixed")
    span.set_attribute("spe.score.schema", SCORE_SCHEMA)
    if versions:
        span.set_attribute("spe.score.rubric_version", versions.pop())
    for score in scores:
        span.set_attribute(f"{SCORE_PREFIX}{score.criterion}", score.result)
        event: dict[str, Any] = {"criterion": score.criterion, "result": score.result}
        if score.value is not None:
            span.set_attribute(f"{SCORE_PREFIX}{score.criterion}.value", score.value)
            event["value"] = score.value
        span.add_event(SCORE_EVENT, attributes=event)


def link_fields(span: Span | ReadableSpan) -> dict[str, str | None]:
    """``trace_id`` / ``span_id`` for an observation: 32 / 16 lowercase hex, or None."""
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return {"trace_id": None, "span_id": None}
    return {"trace_id": format_trace_id(ctx.trace_id), "span_id": format_span_id(ctx.span_id)}


def link_observation(
    observation: MutableMapping[str, Any], span: Span | ReadableSpan
) -> MutableMapping[str, Any]:
    """Write the span's IDs into an observation mapping (ObservationV2 field names)."""
    observation.update(link_fields(span))
    return observation


def score_rows(spans: Sequence[ReadableSpan]) -> list[dict[str, Any]]:
    """Export shape S16 reads: one ``spe.run_score_row.v1`` row per scored run span."""
    rows: list[dict[str, Any]] = []
    for span in spans:
        attrs: Mapping[str, Any] = span.attributes or {}
        if attrs.get("spe.score.schema") != SCORE_SCHEMA:
            continue
        scores: dict[str, dict[str, Any]] = {}
        for key, val in attrs.items():
            if not key.startswith(SCORE_PREFIX):
                continue
            name = key[len(SCORE_PREFIX) :]
            if name in _RESERVED:
                continue
            criterion, _, sub = name.partition(".")
            entry = scores.setdefault(criterion, {})
            entry["value" if sub == "value" else "result"] = val
        rows.append(
            {
                "schema": ROW_SCHEMA,
                **link_fields(span),
                **{key: attrs.get(f"spe.run.{key}") for key in RUN_ATTRS},
                "rubric_version": attrs.get("spe.score.rubric_version"),
                **(
                    {"artifact_digest": attrs["spe.artifact_digest"]}
                    if "spe.artifact_digest" in attrs
                    else {}
                ),
                "scores": dict(sorted(scores.items())),
            }
        )
    return rows


# ------------------------------------------------------------------ offline stand-in
class OfflineCollector(SpanExporter):
    """In-memory stand-in for the one collector route (tests only; no network).

    The runtime sends each span ONCE to this collector. The collector fans out to every
    configured destination, as the real collector does. ``received`` counts runtime sends.
    """

    def __init__(self, config: TraceExportConfig) -> None:
        self.received: list[ReadableSpan] = []
        self.by_destination: dict[str, list[ReadableSpan]] = {d: [] for d in config.destinations}

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.received.extend(spans)
        for store in self.by_destination.values():
            store.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None
