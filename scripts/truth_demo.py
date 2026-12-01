"""Run two fixture-only Knowledge cycles on a loopback Temporal development server."""

import argparse
import asyncio
import base64
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.client import Client

from spe_runtime.contracts import digest
from spe_runtime.v2.contracts import Actor, Batch, Context, Pin, ReviewReceipt
from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
from spe_runtime.v2.knowledge_edition import CATALOGUE, CoverageTable, EditionDraft
from spe_runtime.v2.local_temporal import snapshot
from spe_runtime.v2.model_port import FixtureAdapter, FixtureEntry, FixtureSet, FixtureUsage
from spe_runtime.v2.native_state import decode
from spe_runtime.v2.native_worker import make_worker
from spe_runtime.v2.native_workflow import Response, SPEWorkflow
from spe_runtime.v2.operator_intake import Charter
from spe_runtime.v2.qualified_worker import (
    KnowledgeAdmission,
    Runtime,
    edition_content,
    private_dir,
    write_immutable,
)
from spe_runtime.v2.receipt_verifier import FINAL_REVIEWER_ROLE, OPERATOR_ROLE
from spe_runtime.v2.review_authority import InterruptBinding, SignedReviewReceipt, signed_message
from spe_runtime.v2.run_report import temporal_link
from spe_runtime.v2.runtime_config import ED25519

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples/truth-loop.fixture.json"
OWNER = "demo-owner"
AUDIENCE = "truth-demo"
OWNER_TRUTH = "The owner can review the pilot on Friday."
HUMAN_NOTE = "Give the date beside each source."
SIGN = ("import sys; from pathlib import Path; "
        "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; "
        "sys.stdout.buffer.write(Ed25519PrivateKey.from_private_bytes(Path(sys.argv[1]).read_bytes())"
        ".sign(sys.stdin.buffer.read()))")


def pin(name):
    return Pin(id=name, version="1", sha256=digest(name))


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class RecordedDesks:
    enabled = True

    def __init__(self, routing, replies):
        self.routing, self.replies = routing, replies
        self.requests = []

    def invoke(self, call, request):
        role = request["desk"] if call.role == "desk_analyst" else call.role
        output = self.replies[role]
        if role == "reviewer":
            subject, = [p for p in request["evidence_refs"] if p["sha256"] == request["artifact_digest"]]
            output = dict(output, findings=[dict(f, evidence_refs=[subject]) for f in output["findings"]])
        self.requests.append(request)
        entry = FixtureEntry(role=call.role, input_digest=call.input_digest, output=output,
                             usage=FixtureUsage(state="measured", input_tokens=12, output_tokens=4))
        return FixtureAdapter(FixtureSet(version="truth-demo", entries=(entry,))).invoke(call, request)


def demo_config(root, signing_dir, key, now, ui_port):
    key_path = signing_dir / "disposable-demo-signer"
    key_path.write_bytes(key.private_bytes_raw())
    key_path.chmod(0o600)
    issued = (now - timedelta(minutes=1)).isoformat()
    end = (now + timedelta(hours=1)).isoformat()
    registry = {"schema": "spe.review.issuers.v1", "version": "demo", "issued": issued, "issuers": [{
        "issuer": OWNER, "roles": [OPERATOR_ROLE, FINAL_REVIEWER_ROLE], "audiences": [AUDIENCE],
        "max_ttl_seconds": 3600, "keys": [{"key_id": "demo", "alg": ED25519,
            "public_key": b64(key.public_key().public_bytes_raw()), "not_before": issued, "not_after": end}],
    }]}
    (root / "issuers.json").write_text(json.dumps(registry))
    (root / "revocations.json").write_text(json.dumps({"schema": "spe.review.revocations.v1", "version": "demo",
                                                       "issued": issued, "next_update": end}))
    return {
        "state_dir": "state", "live_models": False, "temporal_ui_base": f"http://localhost:{ui_port}",
        "server": {"address": "127.0.0.1:7233", "namespace": "default", "task_queue": root.name,
                   "auth": "api_key", "api_key_ref": "UNUSED_DEMO_REFERENCE"},
        "models": {"providers": {"tape": {"transport": "compatible", "model": "recorded",
                                          "max_input_bytes": 64000, "max_input_tokens": 64000,
                                          "max_output_tokens": 128, "endpoint_ref": "UNUSED_DEMO_REFERENCE"}},
                   "roles": {r: {"primary": "tape"} for r in ("desk_analyst", "reviewer")}},
        "budget": {"stage_tokens": 100000, "monthly_tokens": 200000},
        "trust": {"audience": AUDIENCE, "registry": "issuers.json", "revocations": "revocations.json"},
        "truth": {"inbox": "inbox", "operator": OWNER, "key_id": "demo",
                  "sign_with": [sys.executable, "-c", SIGN, str(key_path)]},
    }


def demo_approval(gate, artifact, key):
    now = datetime.now(UTC)
    binding = InterruptBinding.model_validate(gate.payload["binding"])
    if artifact.pin.sha256 != binding.artifact_digest:
        raise ValueError("Fixture approval does not match this edition.")
    receipt = ReviewReceipt(
        schema="spe.review.receipt.v1", request=pin("request"), subject=artifact.pin, candidate=None,
        parent_edition=artifact.supersedes, actor=Actor(issuer=OWNER, audience=AUDIENCE, subject="demo-reviewer",
                                                       role=FINAL_REVIEWER_ROLE, delegation=None),
        decision="accept", approved_output=artifact.pin, issued=now, expires=now + timedelta(minutes=10),
        revocation_version="demo", auth_receipt="demo", continuation_id="demo",
    )
    unsigned = SignedReviewReceipt(schema="spe.review.envelope.v1", receipt=receipt, binding=binding,
                                   receipt_id=str(uuid4()), key_id="demo", alg=ED25519, signature="unsigned")
    return unsigned.model_copy(update={"signature": b64(key.sign(signed_message(unsigned)))})


async def run_demo(root, port, ui_port, signing_dir):
    tape = json.loads(FIXTURE.read_text())
    key = Ed25519PrivateKey.generate()
    config = demo_config(root, signing_dir, key, datetime.now(UTC), ui_port)
    config["server"]["address"] = f"127.0.0.1:{port}"
    config_path = root / "runtime.json"
    state = private_dir(root / "state")
    for path in ("content", "admissions", "inbox-snapshots"):
        private_dir(state / path)
    content = edition_content(state)
    parent = content.put("edition", EditionDraft(parent=None, catalogue=content.put("catalogue", CATALOGUE),
                         facts=(), accepted=(), questions=(), charter=Charter(),
                         coverage=content.put("coverage", CoverageTable(rows=())), update_record=None))
    inbox = OfflineKnowledgeInbox(state / "inbox-snapshots").admit({}, inbox=private_dir(root / "inbox"))
    client = await Client.connect(config["server"]["address"], connect_timeout=timedelta(seconds=5))

    def truth(*args):
        print("$ spe-truth", *args, flush=True)
        result = subprocess.check_output([str(Path(sys.executable).with_name("spe-truth")),
                                          "--config", str(config_path), *args], text=True).strip()
        print(result, flush=True)
        return result

    for number in (1, 2):
        now = datetime.now(UTC)
        operation = f"{root.name}-cycle-{number}"
        context = Context(task_id=root.name, revision_id="demo", coordination_id=root.name, release=pin("demo"),
                          operation_id=operation, run_id=operation, attempt_id="1", thread_id=operation,
                          cutoff=now, learned_cutoff=now)
        manifest = KnowledgeAdmission(kind="knowledge", context=context, rights=pin("rights"), policy=pin("policy"),
                                      rubric=pin("rubric"), cycle_id=operation, prior_edition=parent,
                                      operator_inbox_ref=inbox["operator_inbox_ref"], operators=(OWNER,),
                                      batches=(Batch.model_validate(tape["batch"], strict=False),))
        raw = manifest.model_dump_json(by_alias=True).encode()
        admitted = sha256(raw).hexdigest()
        write_immutable(state / "admissions" / f"{admitted}.json", raw)
        config_path.write_text(json.dumps({**config, "admissions": [admitted]}))
        runtime = Runtime(config_path)
        adapter = RecordedDesks(runtime.config.models, tape["replies"])
        runtime.ledger.adapter = adapter
        runtime.check()
        async with make_worker(client, root.name, runtime.handler()):
            handle = await runtime.start(client, admitted)
            async with asyncio.timeout(45):
                try:
                    values, gate = await snapshot(handle)
                    if not gate or gate.channel != "human_approval" or values["reviewer_result"].outcome != "pass":
                        raise RuntimeError("The recorded desks did not reach an edition ready for review.")
                    proof = demo_approval(gate, values["artifact"], key)
                    await handle.execute_update(SPEWorkflow.human_approval, Response(gate.token, {
                        "decision": "approve", "envelope": proof.model_dump_json(by_alias=True),
                    }))
                    final = decode(await handle.result())
                except BaseException:
                    await handle.cancel()
                    raise
        decision = final["edition_decision"]
        if decision.approved_digest != decision.artifact.pin.sha256 or len(adapter.requests) != 5:
            raise RuntimeError("The recorded cycle did not complete all desks, review and signed approval.")
        parent = decision.artifact.pin
        report = runtime.reports.path / digest(runtime.cycle_key(manifest)) / "report.md"
        print(f"Cycle {number} report: {report}", flush=True)
        print(temporal_link(config["temporal_ui_base"], "default", handle.id, handle.result_run_id), flush=True)
        if number == 1:
            proposal, = json.loads(truth("proposals"))
            truth("approve", proposal["id"])
            truth("add", OWNER_TRUTH, "--view", "spe", "--source", "Demo meeting note", "--expires", "7d")
            truth("eval", "set", handle.result_run_id, "--score", "75", "--note", HUMAN_NOTE)
        else:
            for request in adapter.requests:
                truths = [row["statement"] for row in request["operator_statements_as_data"]]
                if set(truths) != {proposal["statement"], OWNER_TRUTH}:
                    raise RuntimeError("The approved facts did not reach every desk and reviewer.")
                evaluation, = request["previous_evaluations_as_data"]
                if (evaluation["from"], evaluation["score"], evaluation["note"]) != ("human", 75, HUMAN_NOTE):
                    raise RuntimeError("The human score did not reach the agents.")
            lines = report.read_text().splitlines()
            print("Cycle 2 evidence", flush=True)
            for expected in ("Owner truth", "Approved proposal", "## Feedback applied", HUMAN_NOTE):
                line_no, line = next((i, line) for i, line in enumerate(lines, 1) if expected in line)
                print(f"{report}:{line_no}  {line}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=7233)
    parser.add_argument("--ui-port", type=int, default=8233)
    parser.add_argument("--output", type=Path, default=ROOT / ".runtime",
                        help="Parent directory for a new private demo run")
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="truth-demo-", dir=args.output)).resolve()
    print(f"Demo folder: {root}", flush=True)
    with TemporaryDirectory(dir=root) as signing_dir:
        asyncio.run(run_demo(root, args.port, args.ui_port, Path(signing_dir)))


if __name__ == "__main__":
    main()
