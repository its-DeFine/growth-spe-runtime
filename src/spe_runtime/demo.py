"""Synthetic local acceptance demo. Never fetches source data or creates jobs."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import SourcePolicy
from .graphs import Runtime, admit, local_context
from .render import report_html
from .schedule import SchedulePlan
from .sources import PermittedExport
from .store import Store
from .v2.built import WORKFLOW_VERSION
from .v2.local_temporal import local_worker, open_workload, respond, snapshot
from .v2.observation import ObserverV2, StoreOutbox
from .v2.run_scoring import RunScoring
from .v2.trace_export import OfflineCollector, TraceExportConfig, build_trace_route

NOW = "2026-11-15T22:00:00Z"


async def run_demo(output):
    os.umask(0o077)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="spe-fixture-") as temp:
        store = Store(Path(temp) / "store.db")
        route = build_trace_route(
            TraceExportConfig(enabled=True, endpoint="https://fixture.invalid"), OfflineCollector
        )
        observer = RunScoring(
            ObserverV2(StoreOutbox(store), workflow_version=WORKFLOW_VERSION), route.tracer, synthetic=True
        )
        policy = SourcePolicy(
            "fixture", "fixture-v1", "synthetic data", True, expires_at="2026-12-01T00:00:00Z"
        )
        decisions = []
        runtime = Runtime(store, {"fixture": policy}, observer, lambda d: d in decisions, lambda: NOW)
        records = PermittedExport().normalize(
            [
                {
                    "source_id": "fixture",
                    "record_id": "1",
                    "cursor": 1,
                    "observed_at": NOW,
                    "url": "https://example.test/fixture/1",
                    "text": "SYNTHETIC: a buyer asks about audio transcription.",
                }
            ],
            policy,
            NOW,
        )
        artifacts = {}
        for kind in ("reporting", "opportunities", "incentives"):
            state = {}
            if kind == "reporting":
                state["records"] = records
            elif kind == "opportunities":
                state.update(
                    report=artifacts["reporting"],
                    protocol={
                        "fixture": True,
                        "observed_at": NOW,
                        "citation": "https://example.test/protocol",
                        "capabilities": [{"workload": "audio-to-text", "unit": "audio-second"}],
                    },
                )
            else:
                state.update(opportunities=artifacts["opportunities"], fund={})
            context = local_context(
                task_id="SYNTHETIC-SPE-DEMO", revision_id="fixture-r1",
                operation_id=f"fixture-{kind}", thread_id=f"fixture-{kind}", cutoff=NOW,
            )
            path = Path(temp) / "activities.db"
            workload = runtime.build(kind)
            async with local_worker(path, {kind: workload}) as (client, queue):
                handle = await open_workload(
                    client, queue, f"{queue}/{context.thread_id}", kind, workload, admit(state), context,
                )
                _, pending = await snapshot(handle)
                binding = {k: v for k, v in pending.payload.items() if k not in {"request", "effect"}}
            decision = {
                "binding": binding, "decision": "approve", "reviewer": "SYNTHETIC-REVIEWER",
                "expires_at": "2026-11-16T00:00:00Z",
            }
            decisions.append(decision)
            async with local_worker(path, {kind: workload}):
                finished, _ = await respond(handle, pending, decision)
            artifacts[kind] = finished["artifact"]
            (output / f"{kind}.json").write_text(json.dumps(finished["artifact"], indent=2))
        (output / "reporting-private-draft.html").write_text(report_html(artifacts["reporting"]))
        route.shutdown()
        outbox = [json.loads(row[0]) for row in store.db.execute("SELECT payload FROM outbox ORDER BY key")]
        (output / "redacted-observations.json").write_text(json.dumps(outbox, indent=2))
        acceptance = {
            "fixture": True,
            "clock": NOW,
            "graphs_completed_locally": list(artifacts),
            "worker_reopens": 3,
            "local_otel_spans": len(route.exporter.received),
            "dataset_outbox_records": len(outbox),
            "phoenix_readback": "NOT_TESTED",
            "signoz_readback": "NOT_TESTED",
            "active_cron_jobs": 0,
            "publications": 0,
            "financial_actions": 0,
            "model_tokens": 0,
            "human_review": "SIMULATED_FIXTURE_ONLY",
            "schedule_example": SchedulePlan().slot("opportunities", NOW, "2026-11-18T22:00:00Z"),
        }
        (output / "acceptance.json").write_text(json.dumps(acceptance, indent=2))
        store.close()
        return acceptance


def run(output):
    return asyncio.run(run_demo(output))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=".runtime/demo")
    print(json.dumps(run(parser.parse_args().output), indent=2))
