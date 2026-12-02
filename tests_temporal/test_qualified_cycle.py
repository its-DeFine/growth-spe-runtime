"""Offline qualification: one real cycle and two replacement-worker boundaries."""

import asyncio
import json
import os
import signal
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from threading import Condition

import pytest
from conftest import CLONE, LAB, SHARED, TEMPORAL

if not LAB:
    pytest.skip("shared Temporal lab assets are not installed", allow_module_level=True)

from fixture_port import fetch, load
from opentelemetry.sdk.trace import TracerProvider
from temporalio import activity
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from test_b2_recovery import process
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401 - shared fixtures

from ab_fixture import NOW, FixtureRun, base64url, pin, source_fact
from spe_runtime.contracts import digest
from spe_runtime.v2.contracts import Actor, Batch, ReviewReceipt
from spe_runtime.v2.model_port import FixtureAdapter, FixtureEntry, FixtureSet
from spe_runtime.v2.native_state import decode, wire_json
from spe_runtime.v2.native_worker import make_worker
from spe_runtime.v2.native_workflow import Response, SPEWorkflow
from spe_runtime.v2.operator_intake import Fact, OperatorStatement, StatementMark, binding_of
from spe_runtime.v2.opportunity_levers import DatedRules
from spe_runtime.v2.qualified_worker import (
    KnowledgeAdmission,
    OpportunityAdmission,
    PlanAdmission,
    PlanSource,
    Runtime,
    worker_lease,
)
from spe_runtime.v2.receipt_verifier import (
    FINAL_REVIEWER_ROLE,
    HUMAN_TO_RECEIPT,
    OPERATOR_ROLE,
    OperatorBinding,
    OperatorReceipt,
    operator_signed_message,
)
from spe_runtime.v2.review_authority import InterruptBinding, SignedReviewReceipt, signed_message
from spe_runtime.v2.routes import FinalReviewOutcome
from spe_runtime.v2.runtime_config import ED25519

IDEA = "s13c-lp-01"
CYCLE = "recorded-qualified-cycle"

# Pin the exact B2 report-day reply for each expected call. This is not a
# fallback: an unexpected activity, role or slot fails the test.
TAPE = {
    ("knowledge.desk.livepeer", "desk_analyst"): "bc6a2a847847b70ed6444c11539ed4802fb9ffed6f0765f6bd4e20397ad8372b",
    ("knowledge.desk.world_technology", "desk_analyst"): "61dab732a56313588559cab065b5e472aa0aec3ff8fef86da3e9ed95a72c381d",
    ("knowledge.desk.market_competitor", "desk_analyst"): "8a4f5ea7535b07b926ec53a5b1e04b2e132029e67f1a8056d96913fdf768986c",
    ("knowledge.desk.spe", "desk_analyst"): "ec68a6a290ac19e798961f8623a0f6d4d6aff66f16127d3955a52d0981f3bec8",
    ("knowledge.reviewer", "reviewer"): "ebe5b1dcf5e182c1a10fffc2a476b4fa43fbed3778caa5c6c193f95b2b23c6c4",
    ("opportunity.buyer_scout", "buyer_scout"): "33a685ddfcc80f033911e82893e661eefefb0455b0614f6208f44b2e934b1eb4",
    ("opportunity.capability_scout", "capability_scout"): "ffefddaf06b8fba1d17457c586eea71b8ab1c9b07c8a55293912cd38e1fd4f15",
    ("opportunity.market_transfer_scout", "market_transfer_scout"): "a3f643583f12b9755c605b8bcce51b75dade6d9ddcd75b4f0999cd79d77c3150",
    ("opportunity.synthesis_editor", "synthesis_editor"): "cb0fadd7508d4d9209e914bbe0de187aa2374c5eaf1a5e70fb2850c4dab37238",
    ("opportunity.challenger", "challenger"): "f0b7f2379811cb3ebd7177594f05585bab260ee3951be11622285246e2b34b51",
    ("opportunity.triage", "synthesis_editor"): "a3007e89b3875e42bc7af660717c16ea9a9f479bd7e101c87202dece0e0487fc",
    ("opportunity.reviewer", "reviewer"): "851e1c4e98e7e91e1aa95111d9981cff83bed0f6208b77e8e0b71a9dc887b991",
    ("plan.plan_writer", "plan_writer"): "5e0e624db14fbfb66564d0a58eaac8bd8ef4d740e7d0be1520293fa45a940651",
    ("plan.reviewer", "reviewer"): "356322035be4b50feb568741d270a75dd182f68bd50d123d4c3d511fd95ba3c4",
}


class RecordedCycleAdapter:
    enabled = True  # Permits only this offline tape; runtime config keeps live_models disabled.

    def __init__(self, routing, path):
        self.routing = routing
        self.path = path
        self.tape = {
            (row["role"], row["input_digest"]): row for row in load("model-responses.json")["entries"]
        }

    def invoke(self, call, request):
        info = activity.info()
        tape_id = TAPE[(info.activity_type, call.role)]
        row = self.tape[(call.role, tape_id)]
        assert row["slot"] == call.slot
        entry = FixtureEntry.model_validate({k: v for k, v in row.items() if k != "slot"}, strict=False)
        # Rebind only the input fingerprint and run-specific evidence pins to
        # this qualified cycle's newly signed operator record and output pins.
        output = entry.output
        if call.role.endswith("_scout"):
            output = {"ideas": [dict(idea, world_digest=request["world_digest"]) for idea in output["ideas"]]}
        elif info.activity_type in ("knowledge.reviewer", "plan.reviewer"):
            subject, = [ref for ref in request["evidence_refs"] if ref["sha256"] == request["artifact_digest"]]
            output = dict(output, findings=[dict(row, evidence_refs=[subject]) for row in output["findings"]])
        entry = entry.model_copy(update={"input_digest": call.input_digest, "output": output})
        with self.path.open("a") as out:
            out.write(json.dumps([info.activity_type, info.attempt, call.call_id, tape_id]) + "\n")
            out.flush()
            os.fsync(out.fileno())
        return FixtureAdapter(FixtureSet(version="b2-recorded-qualified", entries=(entry,))).invoke(call, request)


def admit(settings, run, manifest):
    raw = manifest.model_dump_json(by_alias=True).encode()
    admitted = sha256(raw).hexdigest()
    (run.state / "admissions" / f"{admitted}.json").write_bytes(raw)
    config = json.loads(settings.read_text())
    config["admissions"] = [admitted]
    settings.write_text(json.dumps(config))
    return admitted


def recorded_knowledge(runtime, fixture, signer, cutoff):
    inputs = fixture.edition_input({}, None)["state"]
    statement_path = fixture.inbox / "statement.json"
    statement = OperatorStatement.model_validate_json(statement_path.read_bytes())
    # Qualify the same recorded statement text and claims under the test authority.
    statement = statement.model_copy(update={"operator": "test-issuer"})
    envelope = OperatorReceipt(
        schema="spe.operator.envelope.v1",
        binding=OperatorBinding(**binding_of(statement).model_dump(), policy_digest=pin("policy").sha256),
        receipt_id="qualified-statement-one", issuer=statement.operator, audience="test-audience",
        role=OPERATOR_ROLE, issued=cutoff, expires=cutoff + timedelta(minutes=45),
        key_id="test-public-key", alg=ED25519, signature="unsigned",
    )
    envelope = envelope.model_copy(update={"signature": base64url(signer.sign(operator_signed_message(envelope)))})
    mark = envelope.model_dump(exclude={"schema_", "binding", "audience", "role"})
    signed = statement.model_copy(update={
        "mark": StatementMark(kind="signed", statement_digest=envelope.binding.statement_digest, **mark),
    })
    statement_path.write_text(signed.model_dump_json(by_alias=True))
    inbox = runtime.inbox.admit(inputs, inbox=fixture.inbox)
    batches = tuple(Batch.model_validate_json(json.dumps(row)) for row in fetch("report"))
    linked_fact = Fact(
        fact_id="linked-source", model="world", slot="world.technology.video",
        value="Recorded video source is available.", as_of=NOW, provenance="sourced",
        source_pin=batches[0].records[0].content.pin.sha256,
    )
    return KnowledgeAdmission(
        kind="knowledge", context=fixture.context, cycle_id=CYCLE, rights=pin("rights"),
        policy=pin("policy"), rubric=pin("rubric"), prior_edition=inputs["prior_edition"],
        operator_inbox_ref=inbox["operator_inbox_ref"], operators=("test-issuer",),
        batches=batches, source_facts=(source_fact(), linked_fact),
    )


async def pending_review(handle):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 25
    while loop.time() < deadline:
        try:
            gate = await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=5))
        except RPCError as error:
            # The old worker's sticky queue can time out before the replacement
            # receives the query. A query is read-only and safe to try again.
            sticky_timeout = error.status == RPCStatusCode.CANCELLED and error.message == "Timeout expired"
            if not sticky_timeout and error.status not in (
                RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.FAILED_PRECONDITION,
            ):
                raise
            gate = None
        if gate:
            assert gate.channel == "human_approval"
            return gate
        if (await handle.describe()).status.name != "RUNNING":
            pytest.fail(f"{handle.id} ended before review: {decode(await handle.result())!r}")
        await asyncio.sleep(.05)
    pytest.fail("No human review gate")


def signed_approval(gate, subject, now, signer, stage):
    binding = InterruptBinding.model_validate(gate.payload["binding"])
    assert subject.sha256 == binding.artifact_digest
    receipt = ReviewReceipt(
        schema="spe.review.receipt.v1", request=pin("request"), subject=subject,
        candidate=None, parent_edition=pin("parent"),
        actor=Actor(issuer="test-issuer", audience="test-audience", subject="reviewer",
                    role=FINAL_REVIEWER_ROLE, delegation=None),
        decision=HUMAN_TO_RECEIPT[FinalReviewOutcome.APPROVE], approved_output=subject,
        issued=now - timedelta(seconds=1), expires=now + timedelta(minutes=30),
        revocation_version="test-revocations", auth_receipt="auth-1", continuation_id="cont-1",
    )
    unsigned = SignedReviewReceipt(
        schema="spe.review.envelope.v1", receipt=receipt, binding=binding,
        receipt_id=f"qualified-{stage}", key_id="test-public-key", alg=ED25519, signature="unsigned",
    )
    envelope = unsigned.model_copy(update={"signature": base64url(signer.sign(signed_message(unsigned)))})
    raw = envelope.model_dump_json(by_alias=True)
    return Response(gate.token, {"decision": "approve", "envelope": raw}), digest([gate.token, raw])


class ShortDeskTimeout(Runtime):
    # Keep the actual retry protocol; set a small test deadline when starting.
    def workload(self, admission, workflow_id):
        return replace(super().workload(admission, workflow_id), desk_timeout=timedelta(seconds=6))


async def serve(settings, address, fault):
    tracer = TracerProvider().get_tracer("test-qualified-worker")
    runtime = Runtime(settings, tracer=tracer)
    runtime.ledger.adapter = RecordedCycleAdapter(runtime.config.models, settings.parent / "invocations.ndjson")
    runtime.check()
    handler = runtime.handler()

    if fault == "reply":
        execute = handler.execute
        peers_done = Condition()
        finished = set()

        def kill_after_reply(request, context):
            if request.step == "desk/livepeer":
                # Keep the crash between the target reply and its journal commit,
                # not inside another desk's outstanding provider reservation.
                with peers_done:
                    assert peers_done.wait_for(lambda: len(finished) == 3, timeout=4)
                result = execute(request, context)
                assert result.get("desk_results"), result
                os.kill(os.getpid(), signal.SIGKILL)
            result = execute(request, context)
            if request.step.startswith("desk/"):
                with peers_done:
                    finished.add(request.step)
                    peers_done.notify_all()
            return result

        handler.execute = kill_after_reply
    elif fault == "commit":
        journal_run = runtime.journal.run

        def kill_after_commit(key, request, compute, effect):
            result = journal_run(key, request, compute, effect)
            if request.step == "commit_edition":
                os.kill(os.getpid(), signal.SIGKILL)
            return result

        runtime.journal.run = kill_after_commit

    assert address.startswith("127.0.0.1:")
    client = await Client.connect(address)
    with worker_lease(runtime.state):
        await make_worker(client, runtime.config.server.task_queue, handler).run()


def journal_key(handle, activity_id):
    return sha256(wire_json(("default", handle.id, handle.result_run_id, activity_id)).encode()).hexdigest()


def invocations(path):
    return [json.loads(row) for row in (path / "invocations.ndjson").read_text().splitlines()]


def read_result(handle):
    return asyncio.wait_for(handle.result(), timeout=50)


def test_qualified_cycle_recovers_persisted_reply_and_approval_then_writes_combined_report(
    tmp_path, authority, private_knowledge_config,  # noqa: F811
):
    from support import local_server

    settings, _ = private_knowledge_config
    now, signer, registry_path = authority
    registry = json.loads(registry_path.read_text())
    # Recorded intake is historic. The operator key was valid then; human approvals use current time.
    registry["issuers"][0]["keys"][0]["not_before"] = (NOW - timedelta(days=1)).isoformat()
    registry_path.write_text(json.dumps(registry))
    config = json.loads(settings.read_text())
    config.update(
        phoenix_trace_base="https://phoenix.example/projects/fixture",
        trace={"enabled": True, "endpoint": "http://127.0.0.1:9/v1/traces"},
        budget={"stage_tokens": 150_000, "monthly_tokens": 150_000},
    )
    config["models"]["providers"]["local"].update(max_input_bytes=50_000, max_input_tokens=50_000)
    config["models"]["roles"] = {role: {"primary": "local"} for _, role in TAPE}
    settings.write_text(json.dumps(config))
    runtime = Runtime(settings)
    assert not runtime.adapter.enabled
    fixture = FixtureRun(tmp_path, runtime.journal, runtime.scorer,
                         {"operation_id": CYCLE, "fixture_id": IDEA, "stage": "edition",
                          "day": "report", "fault": "none"})
    fixture.content = runtime.content
    knowledge = recorded_knowledge(runtime, fixture, signer, NOW)
    edition_pin = admit(settings, runtime, knowledge)
    starter = ShortDeskTimeout(settings)
    starter.check()
    report_dir = runtime.reports.path / digest(runtime.cycle_key(knowledge))

    async def scenario():
        async with local_server(tmp_path) as env:
            address = env.client.service_client.config.target_host
            child_env = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
                         "SPE_AB_SHARED": str(SHARED), "SPE_AB_TEMPORAL": str(TEMPORAL),
                         "PYTHONPATH": os.pathsep.join(map(str, (CLONE / "src", CLONE, SHARED)))}

            def worker(name, fault="none"):
                return process(sys.executable, __file__, str(settings), address, fault,
                               log=tmp_path / f"{name}.log", env=child_env)

            async with worker("first", "reply") as first:
                handle = await starter.start(env.client, edition_pin)
                assert await asyncio.wait_for(first.wait(), timeout=20) == -signal.SIGKILL
            assert not list(runtime.reports.path.iterdir())
            livepeer_row, = [row for row in invocations(tmp_path) if row[0] == "knowledge.desk.livepeer"]
            assert livepeer_row[1] == 1
            call_id = livepeer_row[2]
            desk_key = journal_key(handle, "desk:livepeer")
            with closing(runtime.ledger.connect()) as db:
                persisted = db.execute(
                    "SELECT unit,usage,reply,refusal FROM provider_calls WHERE scope=? AND id=?",
                    (handle.id, call_id),
                ).fetchone()
            assert persisted[0] == "tokens" and persisted[1] and persisted[2] and persisted[3] is None
            with closing(runtime.journal.connect()) as db:
                assert db.execute("SELECT id FROM steps WHERE id=?", (desk_key,)).fetchone() is None

            async with worker("replacement", "commit") as second:
                gate = await pending_review(handle)
                assert "approve, reject or request a change" in (report_dir / "report.md").read_text()
                state = decode(await handle.query(SPEWorkflow.state))
                assert not state["failures"]
                answer, update_id = signed_approval(gate, state["artifact"].pin, now, signer, "knowledge")
                await handle.execute_update(SPEWorkflow.human_approval, answer, id=update_id)
                assert await asyncio.wait_for(second.wait(), timeout=20) == -signal.SIGKILL
            with closing(runtime.journal.connect()) as db:
                assert db.execute("SELECT count(*) FROM edition_decisions WHERE workflow=?", (handle.id,)).fetchone() == (1,)
                assert db.execute("SELECT count(*) FROM receipts WHERE scope=?", (handle.id + "/review",)).fetchone() == (1,)

            async with worker("final-replacement"):
                # Resend the same update ID while the worker retries the committed activity.
                await handle.execute_update(SPEWorkflow.human_approval, answer, id=update_id)
                edition = decode(await read_result(handle))
            assert edition["edition_decision"].decision is FinalReviewOutcome.APPROVE
            history = await handle.fetch_history()
            assert history.run_id == handle.result_run_id
            completed = {}
            for event in history.events:
                if event.HasField("activity_task_started_event_attributes"):
                    started = event.activity_task_started_event_attributes
                    scheduled = history.events[started.scheduled_event_id - 1].activity_task_scheduled_event_attributes
                    completed[scheduled.activity_id] = started.attempt
            assert completed["desk:livepeer"] == 2
            commit_id, = [key for key, attempt in completed.items()
                          if key.startswith("knowledge/commit_edition/") and attempt == 2]
            with closing(runtime.journal.connect()) as db:
                for key in (desk_key, journal_key(handle, commit_id)):
                    assert db.execute("SELECT count(*) FROM steps WHERE id=?", (key,)).fetchone() == (1,)
                decision, = db.execute(
                    "SELECT body FROM edition_decisions WHERE workflow=? AND receipt=?",
                    (handle.id, "qualified-knowledge"),
                ).fetchone()
                assert json.loads(decision)["approved_digest"] == edition["edition_decision"].approved_digest
                count, = db.execute("SELECT count(*) FROM edition_decisions WHERE workflow=?", (handle.id,)).fetchone()
                assert count == len(runtime.journal.receipt_ledger(handle.id + "/review").records()) == 1
            with closing(runtime.ledger.connect()) as db:
                assert db.execute(
                    "SELECT unit,usage,reply,refusal FROM provider_calls WHERE scope=? AND id=?",
                    (handle.id, call_id),
                ).fetchall() == [persisted]
            assert [row for row in invocations(tmp_path) if row[0] == "knowledge.desk.livepeer"] == [livepeer_row]
            print("Qualified recovery: same Temporal run; desk and edition commit each retried at attempt 2.")
            print("Qualified recovery: 1 adapter invocation, 1 unchanged token reply, 1 desk row, "
                  "1 edition commit row, 1 approval receipt and 1 edition decision.")

            collision_context = knowledge.context.model_copy(update={"operation_id": "different-operation"})
            collision = knowledge.model_copy(update={"context": collision_context})
            collision_pin = admit(settings, runtime, collision)
            with pytest.raises(ValueError, match="different operation"):
                await Runtime(settings).start(env.client, collision_pin)

            prepared = fixture.triage_input(edition, None)
            inputs = fixture.restore("triage-inputs")
            opportunity = OpportunityAdmission(
                kind="opportunity", context=prepared["context"], cycle_id=CYCLE,
                rights=pin("rights"), policy=pin("policy"), rubric=pin("rubric"),
                bundle=prepared["state"]["bundle"], edition=inputs["edition"], ideas={IDEA: inputs["idea"]},
                rules=DatedRules.model_validate_json(json.dumps(load("s13b/rules-2026-11-27.json"))),
            )
            assert opportunity.bundle.world.edition == edition["edition_decision"].artifact.pin
            assert opportunity.bundle.world.review == edition["edition_decision"].artifact.review
            opportunity_handle, triage = await start_and_approve(opportunity, env.client, worker)
            assert triage["committed_digest"]

            fixture.plan_input(triage, None)
            source = fixture.restore("plan-inputs")["source"]
            plan = PlanAdmission(
                kind="plan", context=fixture.context, cycle_id=CYCLE, rights=pin("rights"),
                policy=pin("policy"), rubric=inputs["fact"], source=PlanSource(**vars(source)),
            )
            plan_handle, planned = await start_and_approve(plan, env.client, worker)
            assert planned["decision"] is FinalReviewOutcome.APPROVE
            assert planned["draft"].ideas[0].owner == "operator"
            assert len(invocations(tmp_path)) == len(TAPE)

            stages = json.loads((report_dir / "stages.json").read_text())
            assert set(stages) == {"knowledge", "opportunity", "plan"}
            for stage, stage_handle in zip(("knowledge", "opportunity", "plan"),
                                           (handle, opportunity_handle, plan_handle), strict=True):
                section = stages[stage]
                assert section["decision"] == "approve" and section["phase"] == "completed"
                assert section["reviewer"]["outcome"] == "pass" and section["scores"]
                assert stage_handle.result_run_id in section["temporal"]
                assert section["phoenix"].startswith("https://phoenix.example/projects/fixture/traces/")
            assert list(runtime.reports.path.glob("*/report.md")) == [report_dir / "report.md"]
            assert list(runtime.reports.path.glob("*/report.html")) == [report_dir / "report.html"]
            fields = (
                CYCLE, "Compared with parent edition", "New: Recorded video source is available.",
                "https://example.test/record", "2026-11-27", "Open gaps", "Please state the SPE",
                "Reviewer verdict", "Fixture coverage finding.", "Check cohort size.", "Cost: 4 USD",
                "Owner: operator", "Count trials", "Scores", "Phoenix trace", "Temporal timeline",
                "Owner’s decision", "Plan: approve recorded.",
            )
            for name in ("report.md", "report.html"):
                report = (report_dir / name).read_text()
                assert all(field in report for field in fields), [field for field in fields if field not in report]
                assert "qualified-knowledge" not in report
            print(f"Qualified combined cycle: one HTML and one Markdown report with 3 stages at {report_dir}")

    async def start_and_approve(manifest, client, worker):
        admitted = admit(settings, runtime, manifest)
        stage = Runtime(settings)
        stage.check()
        async with worker(manifest.kind):
            handle = await stage.start(client, admitted)
            gate = await pending_review(handle)
            state = decode(await handle.query(SPEWorkflow.state))
            binding = InterruptBinding.model_validate(gate.payload["binding"])
            subject = state["artifact"].pin if state.get("artifact") else pin("opportunities").model_copy(
                update={"sha256": binding.artifact_digest},
            )
            answer, update_id = signed_approval(gate, subject, now, signer, manifest.kind)
            await handle.execute_update(SPEWorkflow.human_approval, answer, id=update_id)
            return handle, decode(await read_result(handle))

    asyncio.run(asyncio.wait_for(scenario(), timeout=130))


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
