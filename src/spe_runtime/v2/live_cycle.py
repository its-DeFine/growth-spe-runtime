"""Run or resume one private, local SPE cycle. The qualified runtime owns every stage."""

import argparse
import asyncio
import fcntl
import json
import os
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.contrib.opentelemetry import OpenTelemetryPlugin, create_tracer_provider
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ..contracts import canonical, digest
from .contracts import Pin
from .live_inputs import collect, knowledge, opportunity, plan
from .native_state import decode
from .native_worker import make_worker
from .native_workflow import SPEWorkflow
from .qualified_worker import (
    Runtime,
    edition_content,
    load_admission,
    private_dir,
    worker_lease,
    write_immutable,
)
from .receipt_verifier import OPERATOR_ROLE
from .routes import FinalReviewOutcome
from .run_report import replace_file, temporal_link
from .runtime_config import Server, Trust


@contextmanager
def runner_lease(state):
    with (state / "runner.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A cycle runner already owns this state directory") from None
        yield


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    replace_file(path, canonical(data))


def load_cycle(state, *, new=False):
    path = state / "current.json"
    current = read(path) if path.exists() else {}
    if new and current and not current.get("finished"):
        raise ValueError("This cycle is still active. Resume it with the original command.")
    if not new and current.get("finished") and current["finished"] not in ("approved", "no new opportunities"):
        raise ValueError(
            f"The last cycle stopped at {current['finished']}. Inspect its report before starting another."
        )
    expired_intake = (
        current
        and not current.get("stages")
        and datetime.now(UTC) >= datetime.fromisoformat(current["started"]) + timedelta(days=1)
    )
    if new or not current or current.get("finished") in ("approved", "no new opportunities") or expired_intake:
        now = datetime.now(UTC)
        current = {
            "cycle": now.strftime("live-%Y%m%dT%H%M%SZ-") + uuid4().hex[:8],
            "started": now.isoformat(),
        }
        save(path, current)
    return current


def admit(root, config, current, manifest):
    state = root / config["state_dir"]
    body = manifest.model_dump_json(by_alias=True).encode()
    key = sha256(body).hexdigest()
    write_immutable(state / "admissions" / f"{key}.json", body)
    current.setdefault("stages", {})[manifest.kind] = key
    save(state / "current.json", current)
    return key


def trace_settings():
    endpoint = "http://127.0.0.1:4318/v1/traces"
    try:
        # An empty OTLP protobuf message is a valid export with zero spans.
        with httpx.Client(timeout=1, trust_env=False, follow_redirects=False) as client:
            response = client.post(endpoint, content=b"", headers={"Content-Type": "application/x-protobuf"})
            if response.status_code == 200 and response.headers.get("content-type", "").startswith(
                "application/x-protobuf"
            ):
                return {"enabled": True, "endpoint": endpoint}
    except httpx.HTTPError:
        pass
    return {"enabled": False}


async def wait_stage(runtime, handle, key, report):
    result = asyncio.create_task(handle.result())
    last = None
    try:
        while not result.done():
            done, _ = await asyncio.wait({result}, timeout=2)
            if done:
                break
            try:
                gate = await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=5))
            except RPCError as exc:
                if exc.status in (RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.FAILED_PRECONDITION):
                    continue
                raise
            if gate and gate.token != last:
                if gate.channel != "human_approval":
                    raise ValueError(f"Unexpected pending input: {gate.channel}")
                last = gate.token
                path = report.parent / "pending-review.json"
                values = decode(await handle.query(SPEWorkflow.state, rpc_timeout=timedelta(seconds=5)))
                subject = (
                    values["artifact"].pin
                    if values.get("artifact")
                    else Pin(
                        id="opportunities", version="1", sha256=gate.payload["binding"]["artifact_digest"]
                    )
                )
                save(
                    path,
                    dict(
                        workflow=handle.id,
                        run=handle.result_run_id,
                        admission=key,
                        subject=subject.model_dump(),
                        **gate.payload,
                    ),
                )
                item_command = ("Review individual items: scripts/review.sh items\n"
                                if runtime.admissions[key].kind != "plan" else "")
                print(
                    f"Signed review required. Read {report}\nReview binding: {path}\n{item_command}"
                    f"Submit: uv run --frozen spe-temporal --config {runtime.root / 'active.json'} "
                    f"review {key} {handle.result_run_id} approve /path/to/signed-review.json",
                    flush=True,
                )
        return decode(await result)
    finally:
        if not result.done():
            result.cancel()
            await asyncio.gather(result, return_exceptions=True)


def usage(runtime, workflow):
    with closing(runtime.ledger.connect()) as db:
        rows = db.execute("SELECT usage,refusal FROM provider_calls WHERE scope=?", (workflow,)).fetchall()
    measured = [
        json.loads(raw)["tokens"]
        for raw, _ in rows
        if raw and json.loads(raw)["tokens"]["state"] == "measured"
    ]
    return {
        "calls_reserved": len(rows),
        "measured": len(measured),
        "input_tokens": sum(t["input_tokens"] for t in measured),
        "output_tokens": sum(t["output_tokens"] for t in measured),
        "refused": sum(bool(r) for _, r in rows),
    }


async def run_cycle(template, *, collect_only=False, new=False):
    root = template.resolve().parent
    config = read(template)
    state = private_dir(root / config["state_dir"])
    server = Server.model_validate(config["server"])
    if server.auth != "local-dev":
        raise ValueError("The live runner requires the local Temporal development server")
    with runner_lease(state):
        current = load_cycle(state, new=new)
        cycle = current["cycle"]
        print(f"Cycle {cycle}", flush=True)
        client = None
        provider = None
        if not collect_only:
            provider = create_tracer_provider()
            trace.set_tracer_provider(provider)
            client = await server.connect(plugins=[OpenTelemetryPlugin()])
            await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=server.namespace), timeout=timedelta(seconds=5)
            )
            print(
                f"Temporal namespace {server.namespace} is up. Dashboard: {config['temporal_ui_base']}",
                flush=True,
            )
        if not current.get("stages"):
            snapshots = collect(state, cycle, datetime.fromisoformat(current["started"]))
            if collect_only:
                return
            trust = Trust.model_validate(config["trust"])
            operator_trust = trust.verifier(root, None, role=OPERATOR_ROLE)
            operators = [
                issuer.issuer
                for issuer in operator_trust.registry.issuers
                if OPERATOR_ROLE in issuer.roles and trust.audience in issuer.audiences
            ]
            trust.verifier(root, None)
            prior = state / "approved-edition.json"
            manifest = knowledge(
                state,
                cycle,
                snapshots,
                operators,
                Pin.model_validate(read(prior)) if prior.exists() else None,
            )
            admit(root, config, current, manifest)
        elif collect_only:
            print("Source inputs are already pinned for this cycle.")
            return

        config["trace"] = trace_settings()
        if config["trace"]["enabled"]:
            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=config["trace"]["endpoint"]))
            )
        print("Local OTLP export " + ("enabled" if config["trace"]["enabled"] else "off"), flush=True)
        try:
            result = previous = None
            for kind in ("knowledge", "opportunity", "plan"):
                key = current["stages"].get(kind)
                if key is None:
                    # The owner can cite facts in the new edition while reviewing Knowledge.
                    # Freeze these terms with Opportunity so Plan and retries use the same inputs.
                    if kind == "opportunity":
                        projections = state / "planning.json"
                        current["planning"] = read(projections) if projections.exists() else {}
                    build = opportunity if kind == "opportunity" else plan
                    manifest = build(edition_content(state), previous, result, current["planning"])
                    key = admit(root, config, current, manifest)
                previous = load_admission(state, key)
                active = root / "active.json"
                save(active, {**config, "admissions": list(current["stages"].values())})
                runtime = Runtime(active, tracer=provider.get_tracer("spe-runtime"))
                runtime.check()
                report = runtime.reports.path / digest(runtime.cycle_key(previous)) / "report.html"
                with worker_lease(state):
                    async with make_worker(client, server.task_queue, runtime.handler()):
                        try:
                            handle = await runtime.start(client, key)
                        except WorkflowAlreadyStartedError as exc:
                            handle = client.get_workflow_handle(
                                runtime.workflow_id(previous), run_id=exc.run_id
                            )
                        print(
                            f"{kind}: {handle.id} {handle.result_run_id}\n"
                            f"{temporal_link(config['temporal_ui_base'], server.namespace, handle.id, handle.result_run_id)}"
                            f"\nReport: {report}",
                            flush=True,
                        )
                        result = await wait_stage(runtime, handle, key, report)
                counts = usage(runtime, handle.id)
                print(f"{kind} model usage: {canonical(counts)}", flush=True)
                if kind == "knowledge":
                    decision = result.get("edition_decision")
                    approved = (
                        decision
                        and decision.decision in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE)
                        and decision.artifact.pin.sha256 == decision.approved_digest
                        and decision.artifact.review
                    )
                    if approved:
                        save(state / "approved-edition.json", decision.artifact.pin.model_dump())
                elif kind == "opportunity":
                    approved = result.get("decision") in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE) and result.get(
                        "committed_digest"
                    )
                    no_fresh_ideas = (result.get("decision") is None and not result.get("failures")
                                      and any(item.get("kind") == "proposed" for item in runtime.truth.feedback(handle.id)))
                    if not result.get("shortlist") and (approved or no_fresh_ideas):
                        current["finished"] = "no new opportunities"
                        save(state / "current.json", current)
                        print(f"No new opportunities to plan. Private report: {report}", flush=True)
                        return
                else:
                    approved = result.get("decision") == FinalReviewOutcome.APPROVE and result.get("draft")
                if not approved:
                    current["finished"] = f"{kind}: no signed output"
                    save(state / "current.json", current)
                    raise ValueError(
                        f"{current['finished']}. Inspect {report} for the decision, gaps or missing inputs."
                    )
            sections = read(report.parent / "stages.json")
            if not (
                report.is_file()
                and all(
                    sections.get(k, {}).get("phase") == "completed"
                    and sections[k].get("decision") in (("approve",) if k == "plan" else ("approve", "change"))
                    for k in ("knowledge", "opportunity", "plan")
                )
                and sections["plan"]["plans"]
            ):
                raise ValueError("The final report does not confirm three approvals and a private plan")
            current["finished"] = "approved"
            save(state / "current.json", current)
            print(f"Three stages approved. Private report: {report}", flush=True)
        finally:
            provider.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--collect-only", action="store_true", help="Fetch the seven inputs without Temporal or models"
    )
    parser.add_argument("--new", action="store_true", help="Start a fresh cycle after inspecting a closed run")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(run_cycle(args.config, collect_only=args.collect_only, new=args.new))
    except KeyboardInterrupt:
        sys.exit("Stopped local worker. Rerun the command to resume the same pending cycle.")
    except (ValueError, OSError, RuntimeError, RPCError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
