"""Temporal activity worker and an offline journal for duplicate deliveries."""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import json
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing, nullcontext
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path

from opentelemetry.trace import Tracer, get_tracer
from temporalio import activity
from temporalio.client import Client
from temporalio.common import RawValue, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from .contracts import Context
from .execution import ActivityContext, Workload
from .native_state import decode, encode, wire_json
from .native_workflow import (
    SUPERVISE_MODEL,
    SUPERVISED_RESUME,
    SUPERVISOR_RECEIPT,
    ReportInput,
    RunInput,
    SPEWorkflow,
    StepInput,
    SupervisorInput,
    activity_presentation,
    supervised_model_step,
)
from .review_authority import ConsumptionRecord


class ActivityJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.locks = path.parent / (path.name + ".locks")
        self.locks.mkdir(parents=True, exist_ok=True)
        self.current: ContextVar[sqlite3.Connection | None] = ContextVar("activity_journal", default=None)
        with closing(self.connect()) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS steps(
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS effects(
                    operation TEXT, stage TEXT, digest TEXT NOT NULL, PRIMARY KEY(operation,stage));
                CREATE TABLE IF NOT EXISTS receipts(
                    scope TEXT, receipt TEXT, binding TEXT, record TEXT NOT NULL,
                    PRIMARY KEY(scope, receipt), UNIQUE(scope, binding));
            """)

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=15)

    def run(self, key: str, request: StepInput, compute: Callable[[], dict],
            effect: Callable | None = None) -> tuple[dict, tuple[str, str] | None]:
        state = json.dumps(request.__dict__, sort_keys=True, separators=(",", ":"), allow_nan=False)
        fingerprint = sha256(state.encode()).hexdigest()
        # Hold only this step's lock. Unrelated desk work can run in parallel.
        with (self.locks / key).open("ab") as lock, closing(self.connect()) as db, db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cached = db.execute("SELECT fingerprint, result FROM steps WHERE id=?", (key,)).fetchone()
            if cached:
                if cached[0] != fingerprint:
                    raise ApplicationError("Activity id reused for different input", non_retryable=True)
                return json.loads(cached[1]), None

            token = self.current.set(db)
            try:
                result = compute()
                committed = None
                if effect is not None and (row := effect(request, result)) is not None:
                    operation, stage, digest = row
                    previous = db.execute(
                        "SELECT digest FROM effects WHERE operation=? AND stage=?", (operation, stage)
                    ).fetchone()
                    if previous is None:
                        db.execute("INSERT INTO effects VALUES(?,?,?)", row)
                        committed = (stage, digest)
                    elif previous[0] != digest:
                        raise ApplicationError("Operation already committed a different artifact", non_retryable=True)
                encoded = encode(result)
                db.execute(
                    "INSERT INTO steps VALUES(?,?,?)",
                    (key, fingerprint, json.dumps(encoded, separators=(",", ":"), allow_nan=False)),
                )
            finally:
                self.current.reset(token)
            return encoded, committed

    def supervisor_proposal(self, info, original):
        key = sha256(wire_json((info.namespace, info.workflow_id, info.workflow_run_id, original)).encode()).hexdigest()
        with closing(self.connect()) as db:
            row = db.execute("SELECT result FROM steps WHERE id=?", (key,)).fetchone()
        receipt = json.loads(row[0]).get(SUPERVISOR_RECEIPT) if row else None
        if not isinstance(receipt, list) or len(receipt) != 2 or receipt[0] != original:
            return None
        return receipt[1]

    def receipt_ledger(self, scope: str):
        return JournalReceipts(self, scope)


class JournalReceipts:
    """Receipt acceptance and its Activity result commit in the same SQLite transaction."""

    def __init__(self, journal: ActivityJournal, scope: str) -> None:
        self.journal = journal
        self.scope = scope

    def records(self) -> tuple[ConsumptionRecord, ...]:
        current = self.journal.current.get()
        query = "SELECT record FROM receipts WHERE scope=? ORDER BY rowid"
        if current is not None:
            rows = current.execute(query, (self.scope,)).fetchall()
        else:
            with closing(self.journal.connect()) as db:
                rows = db.execute(query, (self.scope,)).fetchall()
        return tuple(ConsumptionRecord.model_validate_json(row[0]) for row in rows)

    def snapshot(self) -> frozenset[str]:
        return frozenset(value for r in self.records() for value in (r.binding_digest, r.receipt_id))

    def consume(self, record: ConsumptionRecord) -> bool:
        query = "INSERT OR IGNORE INTO receipts VALUES(?,?,?,?)"
        values = self.scope, record.receipt_id, record.binding_digest, record.model_dump_json(by_alias=True)
        current = self.journal.current.get()
        if current is not None:
            return current.execute(query, values).rowcount == 1
        with closing(self.journal.connect()) as db, db:
            return db.execute(query, values).rowcount == 1


class ActivityWorker:
    def __init__(
        self,
        journal: ActivityJournal,
        bindings: Mapping[str, Workload],
        *,
        resolve: Callable[[StepInput, ActivityContext], Workload] | None = None,
        tracer: Tracer | None = None,
        before: Callable[[StepInput], Awaitable[None]] | None = None,
        effect: Callable[[StepInput, dict], tuple[str, str, str] | None] | None = None,
        span_attributes: Callable[[StepInput], dict] | None = None,
        after: Callable[[StepInput, str, str], Awaitable[None]] | None = None,
        report: Callable[[ReportInput, ActivityContext], None] | None = None,
        capture_model=None, decide_model=None,
    ) -> None:
        self.journal = journal
        self.bindings = bindings
        self.resolve = resolve
        self.tracer = tracer or get_tracer("spe-temporal")
        self.before = before
        self.effect = effect
        self.after = after
        self.report = report
        self.capture_model = capture_model
        self.decide_model = decide_model
        self.span_attributes = span_attributes
        for workload in bindings.values():
            for verifier in workload.verifiers:
                if verifier.ledger is not None and not isinstance(verifier.ledger, JournalReceipts):
                    target = self.journal.receipt_ledger("spe")
                    for record in verifier.ledger.records():
                        target.consume(record)
                    verifier.ledger = target

    def execute(self, request: StepInput, runtime: ActivityContext) -> dict:
        workload = self.bindings.get(request.binding)
        if workload is None and self.resolve is not None:
            workload = self.resolve(request, runtime)
        if workload is None or workload.kind != request.kind or request.step not in workload.steps:
            raise ApplicationError("Unknown SPE activity binding", non_retryable=True)
        node = workload.steps[request.step]
        values = decode(request.state)
        # The authorized recovery CLI also runs this node, outside a live Temporal Activity.
        eligible = self.capture_model is not None and activity.in_activity() and supervised_model_step(
            request.kind, request.step)
        with self.capture_model(request, runtime) if eligible else nullcontext([]) as proposals:
            result = node(values, runtime) if len(inspect.signature(node).parameters) > 1 else node(values)
        if SUPERVISOR_RECEIPT in result:
            raise ApplicationError("Reserved supervisor receipt field", non_retryable=True)
        if len(proposals) == 1 and not activity.info().activity_id.endswith(SUPERVISED_RESUME):
            result = {**result, SUPERVISOR_RECEIPT: [activity.info().activity_id, proposals[0]]}
        return result

    @activity.defn(name="spe.step")
    async def step(self, request: StepInput) -> dict:
        info = activity.info()
        key = sha256(wire_json((info.namespace, info.workflow_id, info.workflow_run_id,
                                info.activity_id)).encode()).hexdigest()
        runtime = ActivityContext(decode(request.context), info.workflow_id, info.workflow_run_id, key,
                                  decode(request.response))
        stage = request.kind
        name = request.step
        with self.tracer.start_as_current_span(
            f"spe.{name.replace('/', '.')}", attributes={
                "spe.stage": stage, "spe.step": name,
                "temporal.workflow_id": info.workflow_id,
                "temporal.run_id": info.workflow_run_id,
                "temporal.activity_id": info.activity_id, "temporal.attempt": info.attempt,
                **(self.span_attributes(request) if self.span_attributes else {}),
            },
        ):
            if self.before is not None:
                await self.before(request)
            result, committed = await asyncio.to_thread(
                self.journal.run, key, request, lambda: self.execute(request, runtime), self.effect
            )
            if committed is not None and self.after is not None:
                await self.after(request, *committed)
            return result

    @activity.defn(name=SUPERVISE_MODEL)
    async def supervise_model(self, request: SupervisorInput) -> dict:
        info = activity.info()
        original = request.original_activity_id
        if (self.decide_model is None or not supervised_model_step(request.kind, request.step)
                or info.activity_id != original + "/supervisor" or original.endswith(SUPERVISED_RESUME)):
            raise ApplicationError("Unbound model supervision request", non_retryable=True)
        def decide():
            if self.journal.supervisor_proposal(info, original) != request.proposal_id:
                raise ApplicationError("The original step has no matching proposal receipt", non_retryable=True)
            return self.decide_model(request, info.workflow_id, info.workflow_run_id)

        return await asyncio.to_thread(decide)

    @activity.defn(name="spe.publish_report")
    async def publish_report(self, request: ReportInput) -> None:
        if self.report is None:
            raise ApplicationError("No report publisher configured", non_retryable=True)
        info = activity.info()
        runtime = ActivityContext(decode(request.context), info.workflow_id, info.workflow_run_id, info.activity_id)
        with self.tracer.start_as_current_span("spe.publish_report"):
            await asyncio.to_thread(self.report, request, runtime)

    @activity.defn(dynamic=True)
    async def named_step(self, args: Sequence[RawValue]) -> dict:
        if len(args) != 1:
            raise ApplicationError("Expected one SPE step input", non_retryable=True)
        request = activity.payload_converter().from_payload(args[0].payload, StepInput)
        activity_type, _ = activity_presentation(request)
        if activity.info().activity_type != activity_type:
            raise ApplicationError("Unknown SPE activity type", non_retryable=True)
        return await self.step(request)


async def start_workload(
    client: Client, task_queue: str, workflow_id: str, binding: str,
    workload: Workload, state: dict, *, context: Context | None = None,
    retained: dict | None = None, external_reviewer: bool = False,
):
    request = RunInput(
        workload.kind, binding, encode(state), encode(context), workload.revisions,
        workload.desk_timeout.total_seconds(), external_reviewer, encode(retained), workload.metadata,
    )
    return await client.start_workflow(
        SPEWorkflow.run, request, id=workflow_id, task_queue=task_queue,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
    )


def make_worker(client: Client, task_queue: str, handler: ActivityWorker, *, workflows=None) -> Worker:
    activities = [handler.step, handler.named_step]
    if handler.report is not None:
        activities.append(handler.publish_report)
    if handler.decide_model is not None:
        activities.append(handler.supervise_model)
    return Worker(
        client, task_queue=task_queue, workflows=workflows or [SPEWorkflow], activities=activities,
    )
