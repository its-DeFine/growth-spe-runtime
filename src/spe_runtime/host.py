"""Private one-shot export-to-review entrypoint for an existing native command job.

No scheduler, approval UI, model invocation, credential loading or outbound transport.
Trusted operator supplies grant/context separately from the untrusted source export.
SQLite + flock is explicitly SINGLE HOST, not a distributed production database.
"""

import argparse
import asyncio
import fcntl
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from .contracts import SourcePolicy, canonical, digest
from .graphs import Runtime, admit, local_context
from .render import report_html
from .sources import load_export
from .store import Store
from .v2.local_temporal import draft


def prepare_export(*, grant, context, export_path, state_dir, output_dir, clock):
    if set(context) != {"task_id", "revision_id", "operation_id"}:
        raise ValueError("exact native task/revision and stable operation required")
    policy = SourcePolicy(**grant)
    now = clock()
    records = load_export(export_path, policy, now)
    state_dir, output_dir = Path(state_dir), Path(output_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = Store(state_dir / "runtime.db")
        try:
            store.db.execute("CREATE TABLE IF NOT EXISTS host_inputs(operation TEXT PRIMARY KEY, hash TEXT)")
            fingerprint = digest({"context": context, "grant": grant, "records": records})
            prior = store.db.execute(
                "SELECT hash FROM host_inputs WHERE operation=?", (context["operation_id"],)
            ).fetchone()
            if prior and prior[0] != fingerprint:
                raise ValueError("operation input changed; new operation required")
            with store.db:
                store.db.execute(
                    "INSERT OR IGNORE INTO host_inputs VALUES(?,?)", (context["operation_id"], fingerprint)
                )
            runtime = Runtime(
                store,
                {policy.source_id: policy},
                None,
                lambda decision: False,
                clock,
            )
            thread_id = "export:" + digest(context)
            run_context = local_context(**context, thread_id=thread_id, cutoff=now)
            result, requests = asyncio.run(
                draft(state_dir / "activities.db", runtime.build("reporting"), admit({"records": records}), run_context)
            )
            artifact = result.get("artifact")
            failure = result.get("last_failure")
            manifest = {
                "schema_version": 1,
                **context,
                "thread_id": thread_id,
                "artifact_digest": digest(artifact) if artifact and not failure else None,
                "review_requests": requests,
                "status": result["status"],
                "failure": {"route": failure.route.value, "node": failure.node} if failure else None,
                "effects": "private_local_draft_only",
                "native_attempt_link": "unavailable_until_host_receipt_mapping",
                "external_dataset_delivery": "not_configured",
            }
            files = [("manifest.json", canonical(manifest))]
            if manifest["artifact_digest"]:  # a refused run writes no report
                files = [("report.json", canonical(artifact)), ("report.html", report_html(artifact)), *files]
            for name, data in files:
                target = output_dir / name
                temp = output_dir / (name + ".tmp")
                temp.write_text(data)
                temp.chmod(0o600)
                temp.replace(target)
            return manifest
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("grant", "context", "export", "state-dir", "output-dir"):
        parser.add_argument("--" + field, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    manifest = prepare_export(
        grant=json.loads(Path(args.grant).read_text()),
        context=json.loads(Path(args.context).read_text()),
        export_path=args.export,
        state_dir=args.state_dir,
        output_dir=args.output_dir,
        clock=lambda: datetime.now(UTC).isoformat(),
    )
    # No source text/credentials in native command logs.
    print(canonical({"status": manifest["status"], "artifact_digest": manifest["artifact_digest"]}))


if __name__ == "__main__":
    main()
