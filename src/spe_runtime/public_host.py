"""One-shot public-source private graphs; no model, public sends, money or scheduler mutation."""

import argparse
import asyncio
import fcntl
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from .combined import COMBINED_VERSION, CombinedRuntime
from .contracts import SourcePolicy, canonical, digest, instant
from .graphs import admit, local_context
from .public_sources import ENDPOINTS, PublicCollector
from .render import report_html
from .store import Store
from .v2.local_temporal import draft

TASK = "ef04d5a4-bab0-47ab-bbbe-1f31ea90ca4f"
REVISION = "596089d8-debb-439c-b56a-aa2e139d51b3"


def validate_upstream(upstream, now, max_age_hours=30):
    if upstream["task_id"] != TASK or upstream["revision_id"] != REVISION:
        raise ValueError("upstream task/revision mismatch")
    if upstream["mode"] != "intelligence" or upstream["status"] != "awaiting_review":
        raise ValueError("upstream is not private intelligence")
    if digest(upstream["report"]) != upstream["artifact_digests"]["report"]:
        raise ValueError("upstream report digest mismatch")
    age = (instant(now) - instant(upstream["as_of"])).total_seconds()
    if not 0 <= age <= max_age_hours * 3600:
        raise ValueError("stale upstream report")
    if {s["source"] for s in upstream["source_snapshots"]} != set(ENDPOINTS):
        raise ValueError("upstream source coverage mismatch")


def run(
    *,
    operation,
    state_dir,
    output_dir,
    clock,
    client=None,
    mode="both",
    upstream=None,
    policy_expiry=None,
    max_age_hours=30,
):
    if mode not in {"both", "intelligence", "combined"}:
        raise ValueError("unknown mode")
    if mode == "combined" and upstream is None:
        raise ValueError("combined requires exact upstream manifest")
    if policy_expiry and instant(clock()) >= instant(policy_expiry):
        raise PermissionError("private policy expired")
    state_dir, output_dir = Path(state_dir), Path(output_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Store(state_dir / "runtime.db")
        try:
            store.db.execute(
                "CREATE TABLE IF NOT EXISTS public_runs(operation TEXT PRIMARY KEY, context TEXT)"
            )
            row = store.db.execute(
                "SELECT context FROM public_runs WHERE operation=?", (operation,)
            ).fetchone()
            if row:
                context = json.loads(row[0])
            else:
                now = clock()
                expiry = policy_expiry or (datetime.fromisoformat(now) + timedelta(days=7)).isoformat()
                policies = {
                    s: asdict(
                        SourcePolicy(
                            s,
                            REVISION,
                            "Owner public-source private research correction; no publication/model/training grant",
                            True,
                            expires_at=expiry,
                        )
                    )
                    for s in ENDPOINTS
                }
                context = {
                    "now": now,
                    "policies": policies,
                    "revision_id": REVISION,
                    "task_id": TASK,
                    "operation_id": operation,
                    "schema_version": 1,
                    "token_limit": 0,
                    "mode": mode,
                    "upstream_digest": digest(upstream) if upstream else None,
                }
                with store.db:
                    store.db.execute("INSERT INTO public_runs VALUES(?,?)", (operation, canonical(context)))
            if context.get("mode", "both") != mode or context.get("upstream_digest") != (
                digest(upstream) if upstream else None
            ):
                raise ValueError("immutable operation input changed")
            if policy_expiry and any(p["expires_at"] != policy_expiry for p in context["policies"].values()):
                raise ValueError("immutable operation policy changed")
            policies = {s: SourcePolicy(**p) for s, p in context["policies"].items()}
            for policy in policies.values():
                policy.check(clock())
            if mode == "combined":
                validate_upstream(upstream, clock(), max_age_hours)
                snapshots = upstream["source_snapshots"]
            else:
                collector = PublicCollector(store, policies, client)
                snapshots, failures = [], {}
                for source in ENDPOINTS:
                    try:
                        snapshots.append(collector.collect(operation, source, clock()))
                    except (ValueError, KeyError, PermissionError, OSError) as error:
                        failures[source] = type(error).__name__
                    except httpx.HTTPError as error:  # No response text or secrets in logs.
                        failures[source] = type(error).__name__
                if failures:
                    # Fail closed: persist successful pulls but no apparently complete report.
                    result = {
                        "status": "source_incomplete",
                        "failures": failures,
                        "successful_sources": [s["source"] for s in snapshots],
                    }
                    (output_dir / "collection-status.json").write_text(canonical(result))
                    return result
            for snapshot in snapshots:
                age = (instant(clock()) - instant(snapshot["retrieved_at"])).total_seconds()
                if not 0 <= age <= max_age_hours * 3600:
                    raise ValueError("stale source snapshot; retain operation, do not silently refresh")
            if "analysis_now" not in context:
                context["analysis_now"] = clock()
                with store.db:
                    store.db.execute(
                        "UPDATE public_runs SET context=? WHERE operation=?", (canonical(context), operation)
                    )
            records = [r for s in snapshots for r in s["records"]]
            runtime = CombinedRuntime(store, policies, None, lambda _: False, clock)

            def run_context(thread):  # identity is context, not state; cutoff = persisted analysis time
                return local_context(
                    task_id=TASK,
                    revision_id=REVISION,
                    operation_id=operation,
                    thread_id=thread,
                    cutoff=context["analysis_now"],
                )

            requests, outputs, refused = {}, {}, {}
            if mode != "combined":
                thread = "public-report:" + digest([REVISION, operation])
                report_result, requests["report"] = asyncio.run(draft(
                    state_dir / "activities.db", runtime.build("reporting"),
                    admit({"records": records}), run_context(thread),
                ))
                if report_result.get("last_failure"):
                    refused["report"] = report_result["last_failure"]
                else:
                    outputs["report"] = report_result["artifact"]
            else:
                outputs["report"] = upstream["report"]
            docs = next(s for s in snapshots if s["source"] == "docs")
            doc_text = docs["records"][0]["text"].lower()
            capabilities = []
            # Documentation signal only: prices, deployment, throughput and demand stay unknown.
            for keyword, workload in (
                ("transcod", "video-transcoding"),
                ("text-to-image", "text-to-image"),
                ("image-to-video", "image-to-video"),
                ("audio-to-text", "audio-to-text"),
            ):
                if keyword in doc_text:
                    capabilities.append(
                        {"workload": workload, "unit": "unknown", "price_wei_per_unit": None}
                    )
            protocol = {
                "observed_at": docs["retrieved_at"],
                "citation": ENDPOINTS["docs"],
                "capabilities": capabilities,
                "evidence_level": "documentation_index_not_live_capacity",
                "fixture": False,
            }
            if mode != "intelligence" and not refused:
                thread = "public-combined-v2:" + digest([REVISION, operation])
                combined_state = {"report": outputs["report"], "protocol": protocol, "fund": {}}
                combined_result, requests["combined"] = asyncio.run(draft(
                    state_dir / "activities.db", runtime.build_combined(),
                    admit(combined_state), run_context(thread),
                ))
                if combined_result.get("last_failure"):
                    refused["combined"] = combined_result["last_failure"]
                else:
                    outputs["combined"] = combined_result["artifact"]
            if refused:
                # Fail closed: a refused unit is a route value; no apparently complete proposal.
                result = {
                    "status": "refused",
                    "failures": {k: {"route": f.route.value, "node": f.node} for k, f in refused.items()},
                }
                (output_dir / "run-status.json").write_text(canonical(result))
                return result
            manifest = {
                "task_id": TASK,
                "revision_id": REVISION,
                "operation_id": operation,
                "version": COMBINED_VERSION,
                "mode": mode,
                "upstream_digest": digest(upstream) if upstream else None,
                "as_of": context["analysis_now"],
                "status": "awaiting_review",
                "source_snapshots": snapshots,
                "protocol": protocol,
                "artifact_digests": {k: digest(v) for k, v in outputs.items()},
                "review_requests": requests,
                "acceptance": {
                    "actual_public_sources": True,
                    "private_graph_execution": True,
                    "editorial_accepted": False,
                    "scheduled_tick": False,
                    "published": False,
                    "live_capacity_or_demand_verified": False,
                    "financial_effects": False,
                    "external_dataset_delivery": False,
                },
                "cadence": {"report_hours": 24, "combined_hours": 72, "active_job_created": False},
            }
            files = {
                **{k + ".json": canonical(v) for k, v in outputs.items()},
                "report.html": report_html(outputs["report"]),
                "manifest.json": canonical(manifest),
            }
            for name, data in files.items():
                temp = output_dir / (name + ".tmp")
                temp.write_text(data)
                temp.chmod(0o600)
                temp.replace(output_dir / name)
            return {"status": manifest["status"], "artifact_digests": manifest["artifact_digests"]}
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("operation", "state-dir", "output-dir"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--mode", choices=["both", "intelligence", "combined"], default="both")
    parser.add_argument("--upstream")
    parser.add_argument("--policy-expiry")
    args = parser.parse_args()
    os.umask(0o077)
    result = run(
        operation=args.operation,
        mode=args.mode,
        upstream=json.loads(Path(args.upstream).read_text()) if args.upstream else None,
        policy_expiry=args.policy_expiry,
        state_dir=args.state_dir,
        output_dir=args.output_dir,
        clock=lambda: datetime.now(UTC).isoformat(),
    )
    print(canonical(result))
    if result["status"] in {"source_incomplete", "refused"}:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
