"""S8: ObservationV2 writer, receipt-to-usage converter and the v2 Phoenix dataset sink.

Standalone (S31): no host-agent dependency, credential file, or network client import.
Phoenix is telemetry, dataset collection and evaluation only, never review: the sink reads
back exactly the observation it wrote and refuses any receiver row with other metadata, so
no review verdict is ever read from Phoenix.

- ``usage_from_receipt`` builds one ``UsageRecord`` from a ``contracts.ModelReceipt`` (or
  none). Unknown stays unknown; a measured 0/0 call becomes unknown (S6 D-7).
- ``ObserverV2`` writes one ``spe.observation.v2`` row per (version, task, revision,
  operation, stage) into an outbox. The usage record replaces the v1 hard-coded
  ``model_tokens = 0``. ``trace_id`` / ``span_id`` come from the stage span when a tracer
  is given, else null (S15 links spans into them).
- ``PhoenixConfig`` holds the endpoint and dataset explicitly; ``make_phoenix_sink`` returns
  ``None`` (off) unless a config is given and enabled. The HTTP transport is injected; tests
  use ``InMemoryPhoenix`` (offline stand-in, no network).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import MutableMapping
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Protocol
from urllib.parse import quote

from pydantic import StringConstraints

from .contracts import Closed, ModelReceipt, Pin
from .evaluation import (
    NO_MODEL,
    CostUsage,
    ObservationV2,
    RubricResultRef,
    TokenUsage,
    UsageRecord,
)

if TYPE_CHECKING:
    from opentelemetry.trace import Span

SCHEMA = "spe.observation.v2"
DESTINATION = "phoenix-dataset-v2"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


# ---------------------------------------------------------------- usage from a receipt
def usage_from_receipt(
    step_id: str, receipt: ModelReceipt | None, *, price_pin: Pin | None = None
) -> UsageRecord:
    """One ``UsageRecord`` for a step. No receipt, or a call that failed before send, is zero."""
    if receipt is None or receipt.outcome == "failed_before_send":
        return UsageRecord(
            step_id=step_id,
            invocation_id=None,
            model_call=False,
            tokens=TokenUsage(state="zero", input_tokens=0, output_tokens=0),
            cost=CostUsage(state="zero", amount=Decimal(0), currency=None, price_pin=None),
            reason=NO_MODEL,
        )
    usage, cost = receipt.usage, receipt.cost
    counts = (usage.input_tokens, usage.output_tokens)
    reason: str | None = None
    if usage.status == "measured" and counts != (0, 0):
        tokens = TokenUsage(state="measured", input_tokens=counts[0], output_tokens=counts[1])
    else:
        tokens = TokenUsage(state="unknown", input_tokens=None, output_tokens=None)
        reason = {
            "measured": "measured_zero_tokens_refused",
            "unknown": usage.reason or "usage_unknown",
            "not_applicable": "receipt_usage_not_applicable",
        }[usage.status]
    if tokens.state == "measured" and cost.amount is not None and price_pin is not None:
        cost_usage = CostUsage(
            state="measured", amount=cost.amount, currency=cost.currency, price_pin=price_pin
        )
    else:
        cost_usage = CostUsage(state="unknown", amount=None, currency=cost.currency, price_pin=price_pin)
        if reason is None:
            reason = "price_pin_missing" if price_pin is None else (cost.reason or "cost_unknown")
    return UsageRecord(
        step_id=step_id,
        invocation_id=receipt.invocation_id,
        model_call=True,
        tokens=tokens,
        cost=cost_usage,
        reason=reason,
    )


# ---------------------------------------------------------------- outbox and writer
class Outbox(Protocol):
    def enqueue(self, key: str, destination: str, payload: dict) -> None: ...

    def lookup(self, key: str, destination: str) -> dict | None: ...


class StoreOutbox:
    """Adapter over the as-built ``spe_runtime.store.Store`` outbox table (duck-typed)."""

    def __init__(self, store: Any):
        self.store = store

    def enqueue(self, key: str, destination: str, payload: dict) -> None:
        self.store.enqueue(key, destination, payload)

    def lookup(self, key: str, destination: str) -> dict | None:
        row = self.store.db.execute(
            "SELECT payload FROM outbox WHERE key=? AND destination=?", (key, destination)
        ).fetchone()
        return json.loads(row[0]) if row else None


class MemoryOutbox:
    """In-memory outbox for tests; same conflict rule as ``Store.enqueue``."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}

    def enqueue(self, key: str, destination: str, payload: dict) -> None:
        prior = self.rows.get((key, destination))
        if prior is not None and prior != payload:
            raise ValueError("outbox key conflict")
        self.rows[(key, destination)] = json.loads(_canonical(payload))

    def lookup(self, key: str, destination: str) -> dict | None:
        return self.rows.get((key, destination))


class ObserverV2:
    """Writes allowlisted ``spe.observation.v2`` rows. Source text never enters the payload."""

    def __init__(self, outbox: Outbox, *, workflow_version: str, tracer: Any = None):
        self.outbox, self.workflow_version, self.tracer = outbox, workflow_version, tracer

    def key(
        self, task_id: str, revision_id: str, operation_id: str, stage: str, *, run_id: str | None = None
    ) -> str:
        parts = [self.workflow_version, task_id, revision_id, operation_id, stage]
        return _digest(parts if run_id is None else [*parts, run_id])

    def find(
        self, task_id: str, revision_id: str, operation_id: str, stage: str, *, run_id: str | None = None
    ) -> dict | None:
        return self.outbox.lookup(
            self.key(task_id, revision_id, operation_id, stage, run_id=run_id), DESTINATION
        )

    def record(
        self,
        *,
        task_id: str,
        revision_id: str,
        operation_id: str,
        stage: str,
        observed_at: str,
        kind: str,
        artifact: Any,
        usage: UsageRecord,
        rubric_result: RubricResultRef | None = None,
        artifact_digest: str | None = None,
        run_id: str | None = None,
        span: Span | None = None,
    ) -> dict:
        key = self.key(task_id, revision_id, operation_id, stage, run_id=run_id)
        artifact_digest = artifact_digest if artifact_digest is not None else _digest(artifact)
        prior = self.outbox.lookup(key, DESTINATION)
        if prior is not None:
            if prior["observation"]["artifact_digest"] != artifact_digest:
                raise ValueError("changed output under same operation; new revision required")
            return prior
        payload = {
            "schema": SCHEMA,
            "workflow_version": self.workflow_version,
            "task_id": task_id,
            "revision_id": revision_id,
            "stage": stage,
            "observed_at": observed_at,
            "trace_id": None,
            "span_id": None,
            "input": {"operation_digest": _digest(operation_id)},
            "observation": {"artifact_digest": artifact_digest, "kind": kind, "generated": True},
            "usage": json.loads(usage.model_dump_json()),
            "rubric_result": None if rubric_result is None else rubric_result.model_dump(),
            "reference": None,
            "reference_origin": "unlabelled",
            "privacy": "allowlisted_metadata_only",
            "training_permitted": False,
        }
        if run_id is not None:
            payload["run_id"] = run_id
        ObservationV2.model_validate_json(_canonical(payload))  # refuse before any span or write
        if span is not None:
            from .trace_export import link_fields

            payload.update(link_fields(span))
            for name, value in self._attributes(payload, usage).items():
                span.set_attribute(name, value)
        elif self.tracer is not None:
            with self.tracer.start_as_current_span(
                f"spe.{stage}", record_exception=False, set_status_on_exception=False
            ) as observation_span:
                for name, value in self._attributes(payload, usage).items():
                    observation_span.set_attribute(name, value)
                context = observation_span.get_span_context()
                if context.is_valid:
                    payload["trace_id"] = f"{context.trace_id:032x}"
                    payload["span_id"] = f"{context.span_id:016x}"
        ObservationV2.model_validate_json(_canonical(payload))
        self.outbox.enqueue(key, DESTINATION, payload)
        # An overlapping insert may have won. Link scores to the stored row,
        # never to the payload this invocation attempted to write.
        stored = self.outbox.lookup(key, DESTINATION)
        if stored is None:
            raise ValueError("observation not persisted")
        if stored["observation"]["artifact_digest"] != artifact_digest:
            raise ValueError("changed output under same operation; new revision required")
        return stored

    def _attributes(self, payload: dict, usage: UsageRecord) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            "spe.version": payload["workflow_version"],
            "spe.stage": payload["stage"],
            "spe.task_id": payload["task_id"],
            "spe.revision_id": payload["revision_id"],
            "spe.operation_digest": payload["input"]["operation_digest"],
            "spe.artifact_digest": payload["observation"]["artifact_digest"],
            "spe.kind": payload["observation"]["kind"],
            "spe.usage.model_call": usage.model_call,
            "spe.usage.tokens_state": usage.tokens.state,
            "spe.usage.cost_state": usage.cost.state,
        }
        if usage.tokens.state == "measured":
            attributes["spe.usage.input_tokens"] = usage.tokens.input_tokens
            attributes["spe.usage.output_tokens"] = usage.tokens.output_tokens
        return attributes


# ---------------------------------------------------------------- Phoenix sink (v2)
Endpoint = Annotated[
    str, StringConstraints(pattern=r"^https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?(/[A-Za-z0-9._\-/]*)?$")
]
Dataset = Annotated[str, StringConstraints(pattern=r"^spe-runtime-[a-z0-9-]{1,80}$")]


class PhoenixConfig(Closed):
    """Explicit sink config. No credential field: auth, if any, belongs to the injected transport."""

    endpoint: Endpoint
    dataset: Dataset = "spe-runtime-observations-v2"
    enabled: bool = False


class Transport(Protocol):
    def request(
        self, method: str, path: str, params: dict | None = None, body: dict | None = None
    ) -> dict: ...


class PhoenixDatasetSinkV2:
    """``get``/``put`` for ``Store.deliver``: read-before-write, one write intent, exact readback.

    Never reads a review verdict: a receiver row whose metadata is anything other than the
    exact observation and ``is_reference_truth: False`` is refused.
    """

    def __init__(self, config: PhoenixConfig, transport: Transport, intents: MutableMapping[str, str]):
        if not config.enabled:
            raise ValueError("Phoenix sink is off unless configured and enabled")
        self.config, self.http, self.intents = config, transport, intents

    def _dataset(self) -> str | None:
        result = self.http.request("GET", "/v1/datasets", params={"name": self.config.dataset, "limit": 10})
        if result.get("next_cursor"):
            raise ValueError("ambiguous dataset lookup")
        matches = [d for d in result["data"] if d["name"] == self.config.dataset]
        if len(matches) > 1:
            raise ValueError("ambiguous dataset name")
        return matches[0]["id"] if matches else None

    def get(self, key: str) -> dict | None:
        dataset = self._dataset()
        if dataset is None:
            return None
        result = self.http.request("GET", "/v1/datasets/" + quote(dataset, safe="") + "/examples")
        data = result["data"]
        if data["dataset_id"] != dataset or result.get("next_cursor"):
            raise ValueError("unexpected dataset readback")
        found = [r for r in data["examples"] if r["id"] == key]
        if not found:
            return None
        if len(found) != 1:
            raise ValueError("duplicate example identity")
        row = found[0]
        payload = row["metadata"].get("spe_observation")
        ObservationV2.model_validate_json(_canonical(payload))
        if row["metadata"] != {"spe_observation": payload, "is_reference_truth": False}:
            raise ValueError("unexpected receiver metadata; Phoenix is never a review source")
        if row["input"] != payload["input"] or row["output"] != payload["observation"]:
            raise ValueError("receiver input/output mismatch")
        intent = self.intents.get(key)
        if intent is not None and intent != _digest(payload):
            raise ValueError("receiver payload conflicts with durable intent")
        return payload

    def put(self, key: str, payload: dict) -> None:
        ObservationV2.model_validate_json(_canonical(payload))
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("stable outbox digest key required")
        if key in self.intents:
            if self.intents[key] != _digest(payload):
                raise ValueError("write identity conflict")
            raise RuntimeError("existing write intent; read-only reconciliation required")
        dataset = self._dataset()
        self.intents[key] = _digest(payload)
        self.http.request(
            "POST",
            "/v1/datasets/upload",
            params={"sync": "true"},
            body={
                "name": self.config.dataset,
                "action": "append" if dataset else "create",
                "description": "SPE redacted generated observations (v2), not reference answers.",
                "inputs": [payload["input"]],
                "outputs": [payload["observation"]],
                "metadata": [{"spe_observation": payload, "is_reference_truth": False}],
                "example_ids": [key],
                "span_ids": [None],
            },
        )


def make_phoenix_sink(
    config: PhoenixConfig | None, transport: Transport | None, intents: MutableMapping[str, str]
) -> PhoenixDatasetSinkV2 | None:
    """Off (``None``) unless a config is given and enabled and a transport is injected."""
    if config is None or not config.enabled or transport is None:
        return None
    return PhoenixDatasetSinkV2(config, transport, intents)


class InMemoryPhoenix:
    """Offline Phoenix stand-in for tests: the three dataset endpoints the sink uses, no network."""

    def __init__(self) -> None:
        self.datasets: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        self.calls.append((method, path))
        if method == "GET" and path == "/v1/datasets":
            name = (params or {}).get("name")
            return {"data": [{"id": d["id"], "name": n} for n, d in self.datasets.items() if n == name]}
        if method == "GET" and path.startswith("/v1/datasets/") and path.endswith("/examples"):
            dataset_id = path[len("/v1/datasets/") : -len("/examples")]
            for d in self.datasets.values():
                if d["id"] == dataset_id:
                    return {
                        "data": {
                            "dataset_id": d["id"],
                            "version_id": f"v{d['version']}",
                            "examples": d["examples"],
                        }
                    }
            raise ValueError("unknown dataset")
        if method == "POST" and path == "/v1/datasets/upload" and body is not None:
            d = self.datasets.setdefault(
                body["name"], {"id": f"ds-{len(self.datasets) + 1}", "version": 0, "examples": []}
            )
            d["version"] += 1
            for i, example_id in enumerate(body["example_ids"]):
                d["examples"].append(
                    {
                        "id": example_id,
                        "node_id": f"node-{example_id[:8]}",
                        "input": body["inputs"][i],
                        "output": body["outputs"][i],
                        "metadata": body["metadata"][i],
                    }
                )
            return {"data": {"dataset_id": d["id"], "version_id": f"v{d['version']}"}}
        raise ValueError("unsupported stand-in request")
