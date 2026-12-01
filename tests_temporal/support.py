"""Shared helpers for the focused B2 tests: a local server, a worker and a priced test adapter."""

import asyncio
import dataclasses
import hmac
import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path

from conftest import SHARED, TEMPORAL
from opentelemetry.sdk.trace import TracerProvider
from temporalio.client import Client, WorkflowHandle
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment


def cycle_input(operation_id: str, *, fixture: str = "s13c-lp-01", day: str = "report",
                fault: str = "none") -> dict:
    return {"schema": "spe.ab.input.v1", "fixture_id": fixture, "operation_id": operation_id,
            "day": day, "fault": fault}


def set_run_env(run_dir: Path) -> None:
    os.environ["SPE_AB_RUN_DIR"] = str(run_dir)
    os.environ["SPE_AB_FIXTURES"] = str(SHARED / "fixtures")
    os.environ["SPE_AB_SPANS"] = str(run_dir / "phoenix-spans.ndjson")


@asynccontextmanager
async def local_server(run_dir: Path, *, port=None):
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=str(TEMPORAL), ip="127.0.0.1", port=port,
        dev_server_database_filename=str(run_dir / "temporal.sqlite"),
    )
    try:
        yield env
    finally:
        await env.shutdown()


def cycle_worker(client: Client, run_dir: Path, task_queue: str, *, model_for=None,
                 tracer=None, version: int = 2, wrap_step=None):
    """The ab_worker wiring, with optional test-only metadata and Activity step wrapping."""
    from ab_fixture import effect, resolve
    from ab_worker import WORKFLOWS_V1, WORKFLOWS_V2, after, before, span_attributes
    from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker, make_worker

    journal = ActivityJournal(run_dir / "activity-journal.db")
    tracer = tracer or TracerProvider().get_tracer("b2-test")
    bound = partial(resolve, run_dir, journal, tracer, model_for=model_for)

    def resolver(request, runtime):
        workload = bound(request, runtime)
        if wrap_step is not None:
            step = wrap_step(request, workload.steps[request.step])
            workload = dataclasses.replace(workload, steps={**workload.steps, request.step: step})
        return workload

    handler = ActivityWorker(journal, {}, resolve=resolver, tracer=tracer, before=before,
                             effect=effect, after=after, span_attributes=span_attributes)
    worker = make_worker(client, task_queue, handler, workflows=WORKFLOWS_V1 if version == 1 else WORKFLOWS_V2)
    return worker, journal


async def start_cycle(client: Client, task_queue: str, **kwargs) -> WorkflowHandle:
    workflow_id = f"b2-{uuid.uuid4().hex[:10]}"
    return await client.start_workflow(
        "spe.ab.cycle", cycle_input(workflow_id, **kwargs), id=workflow_id, task_queue=task_queue,
    )


def approval(review, index):
    from ab_fixture import ALG, AUDIENCE, FIXTURE_KEY, NOW, REVIEWER, base64url, pin
    from spe_runtime.v2.contracts import Actor, ReviewReceipt
    from spe_runtime.v2.receipt_verifier import FINAL_REVIEWER_ROLE, HUMAN_TO_RECEIPT
    from spe_runtime.v2.review_authority import InterruptBinding, SignedReviewReceipt, signed_message
    from spe_runtime.v2.routes import FinalReviewOutcome

    binding = InterruptBinding.model_validate(review["binding"])
    receipt = ReviewReceipt(
        schema="spe.review.receipt.v1", request=pin("request"),
        subject=pin("subject").model_copy(update={"sha256": binding.artifact_digest}),
        candidate=None, parent_edition=pin("parent"),
        actor=Actor(issuer=REVIEWER, audience=AUDIENCE, subject="reviewer",
                    role=FINAL_REVIEWER_ROLE, delegation=None),
        decision=HUMAN_TO_RECEIPT[FinalReviewOutcome.APPROVE],
        approved_output=pin("output").model_copy(update={"sha256": binding.artifact_digest}),
        issued=NOW - timedelta(minutes=5), expires=NOW + timedelta(minutes=55),
        revocation_version="rv-1", auth_receipt="auth-1", continuation_id="cont-1",
    )
    unsigned = SignedReviewReceipt(
        schema="spe.review.envelope.v1", receipt=receipt, binding=binding,
        receipt_id=f"rcpt-{index + 2}", key_id="k1", alg=ALG, signature="unsigned",
    )
    signature = base64url(hmac.digest(FIXTURE_KEY, signed_message(unsigned), "sha256"))
    envelope = unsigned.model_copy(update={"signature": signature})
    return {"delivery_id": f"approve-{index}", "stage": review["stage"], "decision": "approve",
            "envelope_json": envelope.model_dump_json(by_alias=True)}


async def review_at(handle, stage, *, rpc_timeout=timedelta(seconds=2)):
    while True:
        try:
            state = await handle.query("state", rpc_timeout=rpc_timeout)
        except RPCError as error:
            if error.status not in (RPCStatusCode.FAILED_PRECONDITION, RPCStatusCode.DEADLINE_EXCEEDED):
                raise
            await asyncio.sleep(.05)
            continue
        if state["phase"] == "waiting_review" and state["review"]["stage"] == stage:
            return state["review"]
        await asyncio.sleep(0.05)
