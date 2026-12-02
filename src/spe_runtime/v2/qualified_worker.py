"""Package entry point for admitted SPE inputs on an authenticated Temporal namespace."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import Field, TypeAdapter
from temporalio import activity
from temporalio.contrib.opentelemetry import OpenTelemetryPlugin, create_tracer_provider
from temporalio.exceptions import ApplicationError

from ..contracts import digest
from .contracts import ID, Batch, Bundle, Closed, Context, Gap, Hash, Pin
from .execution import ActivityContext
from .interfaces import CaseForSuccess, PlanSettings
from .item_review import REVIEW_PIN, ItemReview, opportunity_item, review_items, selection
from .knowledge import build_knowledge_graph
from .knowledge_admission import OfflineKnowledgeInbox
from .knowledge_edition import TRUTH_CATALOGUE, EditionContent, EditionDraft, EditionSealNode
from .knowledge_intake import OperatorIntakeNode, StatementReceiptAdapter
from .knowledge_spe import operator_data
from .live_prompts import LivePrompts
from .native_state import decode
from .native_worker import ActivityJournal, ActivityWorker, make_worker, start_workload
from .native_workflow import SUPERVISED_RESUME, Response, SPEWorkflow
from .observation import MemoryOutbox, ObserverV2
from .operator_intake import Fact, OperatorRegistry
from .opportunity import build_opportunity
from .opportunity_levers import DatedRules
from .opportunity_triage import CaseDraft, CriterionResult, EditionInputs, IdeaInputs
from .plan_graph import build_plan_graph
from .plan_writer import CompletedOpportunity, PlanWriter
from .private_context import binding_path, bound_pin, external_location, frozen_coaching, pinned_packet
from .provider_ledger import ProviderLedger
from .provider_routing import RoutedAdapter
from .receipt_verifier import OPERATOR_ROLE
from .research_notebook import WorkingContext
from .review_authority import SignedReviewReceipt
from .routes import DayRoute
from .run_report import RunReports, phoenix_link, safe_url, stage_snapshot, temporal_link, wire
from .run_scoring import RunScoring
from .runtime_config import RuntimeConfig, parse_private_document
from .truth_loop import FeedbackPort, TruthLoop, scope_of

WORKFLOW_VERSION = "temporal-next-v1"


class Admission(Closed):
    context: Context
    rights: Pin
    policy: Pin
    rubric: Pin
    cycle_id: ID | None = None
    working_context: Pin | None = Field(default=None, exclude_if=lambda pin: pin is None)
    private_context: Pin | None = Field(default=None, exclude_if=lambda pin: pin is None)


class KnowledgeAdmission(Admission):
    kind: Literal["knowledge"]
    prior_edition: Pin
    operator_inbox_ref: Pin
    operators: tuple[str, ...]
    batches: tuple[Batch, ...]
    source_facts: tuple[Fact, ...] = ()
    source_selection: Pin | None = Field(default=None, exclude_if=lambda value: value is None)
    source_duplicate_check: Pin | None = Field(default=None, exclude_if=lambda value: value is None)
    discovery_evidence: Pin | None = Field(default=None, exclude_if=lambda value: value is None)
    gaps: tuple[Gap, ...] = ()

    def state(self):
        return {"prior_edition": self.prior_edition, "operator_inbox_ref": self.operator_inbox_ref,
                "gaps": self.gaps, "intake": ()}


class OpportunityAdmission(Admission):
    kind: Literal["opportunity"]
    yt_funding: Pin | None = Field(default=None, exclude_if=lambda pin: pin is None)
    bundle: Bundle
    rules: DatedRules
    edition: EditionInputs
    ideas: dict[str, IdeaInputs]

    def state(self):
        return {"bundle": self.bundle, "world_digest": self.edition.edition.sha256}


class PlanSource(Closed):
    cycle_id: str
    input_digest: Hash
    edition: Pin
    charter_ref: Pin
    ideas: dict[str, Pin]
    criteria: dict[str, tuple[CriterionResult, ...]]
    cases: tuple[CaseForSuccess, ...]
    case_bodies: dict[str, CaseDraft]
    gaps: tuple[Gap, ...]
    recommendation_evidence: dict[str, Pin]

    def completed(self):
        # Keep the validated nested objects rather than converting them back to dicts.
        return CompletedOpportunity(**dict(self))


class PlanAdmission(Admission):
    kind: Literal["plan"]
    yt_funding: Pin | None = Field(default=None, exclude_if=lambda pin: pin is None)
    source: PlanSource
    previous_input: Hash | None = None

    def state(self):
        return {
            "world_digest": self.source.edition.sha256, "charter_ref": self.source.charter_ref,
            "cases": self.source.cases, "settings": PlanSettings(sink="off"),
            "w2_cycle_id": self.source.cycle_id, "w2_input_digest": self.source.input_digest,
            "last_completed_plan_input_digest": self.previous_input,
        }


ADMISSION = TypeAdapter(Annotated[
    KnowledgeAdmission | OpportunityAdmission | PlanAdmission, Field(discriminator="kind"),
])


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise PermissionError("SPE state must be owned by the worker user and inaccessible to group/others")
    return path


def write_immutable(path: Path, data: bytes):
    """Fsync content before exposing the name; an approval retry must match the bytes."""
    with NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        try:
            path.hardlink_to(staged.name)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError("different bytes already exist under this pin") from None
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def worker_lease(state_dir):
    with (state_dir / "worker.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another worker already writes this state directory") from None
        yield


def load_admission(state: Path, pin: str):
    raw = (state / "admissions" / f"{pin}.json").read_bytes()
    if sha256(raw).hexdigest() != pin:
        raise ValueError("admission bytes do not match the configured digest")
    return parse_private_document(raw, ADMISSION.validate_json, "admission manifest")


def edition_content(state: Path) -> EditionContent:
    return EditionContent(
        lambda pin: (state / "content" / pin.sha256).read_bytes(),
        lambda pin, body: write_immutable(state / "content" / pin.sha256, body),
    )


def has_runs(journal: Path) -> bool:
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        effects = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='effects'").fetchone()
        if effects and db.execute("SELECT 1 FROM effects WHERE stage IN "
                                  "('source-selection-inputs','source-discovery-inputs') LIMIT 1").fetchone():
            return True
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qualified_runs'").fetchone() is None:
            return False
        return db.execute("SELECT 1 FROM qualified_runs LIMIT 1").fetchone() is not None


def workflow_identity(namespace, kind, context):
    return "spe/" + digest([namespace, kind, context.task_id, context.revision_id, context.operation_id])


EDITION_STAGES = ("knowledge", "opportunity", "plan")


def edition_workflows(namespace, context, cycle):
    return {stage: workflow_identity(namespace, stage, context.model_copy(
        update={"operation_id": f"{cycle}-{stage}"}
    )) for stage in EDITION_STAGES}


def edition_budget_port(ledger, namespace, kind, context, cycle, *, config=None):
    scope = workflow_identity(namespace, kind, context)
    if ledger.budget.edition_tokens is not None:
        if not cycle or context.operation_id != f"{cycle}-{kind}" or kind not in EDITION_STAGES:
            raise ValueError("The shared token budget requires a live edition and its matching stage operation.")
        ledger = ledger.for_edition(tuple(edition_workflows(namespace, context, cycle).values()))
    port = ledger.scoped(scope)
    coaching = frozen_coaching(ledger.path.parent, cycle, scope_of(namespace, context))
    if coaching:
        port.role_coaching = coaching["stages"].get(kind, {})
        grading = config.phoenix_grading if config is not None else None
        if grading and grading.enabled and digest(grading.model_dump(mode="json")) == coaching["settings"]:
            from .role_evaluator import grade_completed_work

            port.after_role = partial(
                grade_completed_work, port, state=ledger.path.parent, config=config.model_dump(mode="json"),
                scope=coaching["scope"], cycle=cycle, stage=kind,
            )
    return port


def model_configuration(config):
    return digest({
        "model_routing": wire(config.models), "budget": wire(config.budget),
        "live_models": config.live_models,
        **({"truth_inbox": config.truth.inbox} if config.truth else {}),
    })


def edition_policy(config):
    return digest([model_configuration(config), wire(config.server), wire(config.trust),
                   wire(config.truth) if config.truth else None,
                   wire(config.review_signer) if config.review_signer else None, config.private_context_file])


def verify_edition_budget(db, config, context, cycle, *, enroll=False):
    if not cycle:
        if config.budget.edition_tokens is not None:
            raise ValueError("A shared edition budget needs a cycle.")
        return
    scopes = edition_workflows(config.server.namespace, context, cycle)
    present = db.execute("SELECT 1 FROM sqlite_master WHERE name='qualified_edition_budgets'").fetchone()
    if not present and config.budget.edition_tokens is None:
        return
    if not present and not enroll:
        raise ValueError("This edition has no enrolled token policy.")
    if not present:
        db.execute("CREATE TABLE IF NOT EXISTS qualified_edition_budgets(edition TEXT PRIMARY KEY, policy TEXT NOT NULL)")
    edition = scopes["knowledge"]
    row = db.execute("SELECT policy FROM qualified_edition_budgets WHERE edition=?", (edition,)).fetchone()
    if row is None and config.budget.edition_tokens is None:
        return
    wanted = edition_policy(config)
    if row is None and enroll:
        qualified = db.execute("SELECT 1 FROM sqlite_master WHERE name='qualified_runs'").fetchone()
        if qualified and db.execute("SELECT 1 FROM qualified_runs WHERE workflow IN (?,?,?)",
                                    tuple(scopes.values())).fetchone():
            raise ValueError("Use the explicit budget transition for this retained edition.")
        db.execute("INSERT OR IGNORE INTO qualified_edition_budgets VALUES(?,?)", (edition, wanted))
        row = db.execute("SELECT policy FROM qualified_edition_budgets WHERE edition=?", (edition,)).fetchone()
    if row != (wanted,):
        raise ValueError("The edition token policy and original model and authority settings must match.")


def effective_configuration(db, workflow):
    return db.execute("""
        SELECT CASE WHEN t.workflow IS NULL THEN q.configuration
                    WHEN q.configuration=t.original THEN t.target END
          FROM qualified_runs q LEFT JOIN qualified_budget_transitions t ON q.workflow=t.workflow
         WHERE q.workflow=?
    """, (workflow,)).fetchone()


def open_worker_ledgers(state, adapter, budget):
    """Share recovery checks and budget accounting with the pre-admission source review."""
    journal = state / "activity-journal.db"
    ledger = state / "provider-ledger.db"
    # Concurrent check/start/serve commands must see either a fresh or a complete pair.
    directory_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        databases = ((journal, "steps"), (ledger, "provider_calls"))
        if journal.is_file() and not ledger.exists() and not has_runs(journal):
            # Owner intake (truths, decisions) may create the journal before the first run.
            # No run has been recorded, so a fresh ledger cannot hide lost provider calls.
            databases = ((journal, "steps"),)
        if journal.exists() or ledger.exists() or (state / "activity-journal.db.locks").exists():
            for path, table in databases:
                if not path.is_file():
                    raise ValueError(f"incomplete worker state: missing {path.name}")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    found = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                       (table,)).fetchone()
                if found is None:
                    raise ValueError(f"incomplete worker state: missing {table} in {path.name}")
        activity_journal = ActivityJournal(journal)
        provider_ledger = ProviderLedger(ledger, adapter, budget)
    finally:
        os.close(directory_fd)
    return activity_journal, provider_ledger


class Runtime:
    def __init__(self, path: Path, *, tracer=None, adapter=None):
        self.config = parse_private_document(
            path.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration",
        )
        self.root = path.resolve().parent
        self.state = private_dir(self.root / self.config.state_dir)
        for directory in ("content", "admissions", "reports", "inbox-snapshots"):
            private_dir(self.state / directory)
        self.adapter = adapter or RoutedAdapter(self.config.models, enabled=self.config.live_models)
        self.journal, self.ledger = open_worker_ledgers(self.state, self.adapter, self.config.budget)
        with closing(self.journal.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS edition_decisions(
                    workflow TEXT NOT NULL, receipt TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(workflow, receipt));
                CREATE TABLE IF NOT EXISTS qualified_runs(
                    workflow TEXT PRIMARY KEY, configuration TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS qualified_budget_transitions(
                    workflow TEXT PRIMARY KEY, original TEXT NOT NULL, target TEXT NOT NULL,
                    prior_budget TEXT NOT NULL, new_budget TEXT NOT NULL, historical_holds TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS qualified_cycle_stages(
                    cycle TEXT NOT NULL, stage TEXT NOT NULL, workflow TEXT NOT NULL,
                    PRIMARY KEY(cycle, stage));
            """)
        self.truth = TruthLoop(self.journal)
        self.model_config_pin = model_configuration(self.config)
        self.inbox = OfflineKnowledgeInbox(self.state / "inbox-snapshots")
        self.content = edition_content(self.state)
        self.reports = RunReports(self.state / "reports")
        self.tracer = tracer
        self.scorer = RunScoring(ObserverV2(MemoryOutbox(), workflow_version=WORKFLOW_VERSION), tracer)
        self.admissions = {pin: load_admission(self.state, pin) for pin in self.config.admissions}

        self.config.trust.verifier(self.root, self.journal.receipt_ledger("qualification"))
        if any(isinstance(item, KnowledgeAdmission) for item in self.admissions.values()):
            self.config.trust.verifier(self.root, self.journal.receipt_ledger("qualification"), role=OPERATOR_ROLE)

    def workflow_id(self, admission: Admission):
        return workflow_identity(self.config.server.namespace, admission.kind, admission.context)

    def cycle_key(self, admission: Admission) -> str | None:
        if admission.cycle_id is None:
            return None
        context = admission.context
        return "spe/cycle/" + digest([
            self.config.server.namespace, context.task_id, context.revision_id,
            context.coordination_id, wire(context.release), admission.cycle_id,
        ])

    def bound_admission(self, request, runtime):
        admission = self.admissions.get(request.binding)
        if (admission is None or request.kind != admission.kind or runtime.context != admission.context
                or runtime.workflow_id != self.workflow_id(admission)):
            raise ApplicationError("No matching admitted workload", non_retryable=True)
        options = digest([request.binding, self.model_config_pin])
        def binding(db):
            row = effective_configuration(db, runtime.workflow_id)
            if row == (options,):
                try:
                    verify_edition_budget(db, self.config, admission.context, admission.cycle_id)
                except ValueError as error:
                    raise ApplicationError("The edition model and authority settings changed", non_retryable=True) from error
            return row

        transaction = self.journal.current.get()
        if transaction is None:
            with closing(self.journal.connect()) as db:
                row = binding(db)
        else:
            row = binding(transaction)
        if row != (options,):
            raise ApplicationError("Admitted inputs or model settings changed since start", non_retryable=True)
        return admission

    def resolve(self, request, runtime):
        admission = self.bound_admission(request, runtime)
        return self.workload(admission, runtime.workflow_id)

    def edition_truths(self, admission):
        if not self.config.truth or isinstance(admission, KnowledgeAdmission):
            return []
        edition = admission.edition.edition if isinstance(admission, OpportunityAdmission) else admission.source.edition
        return [row for row in operator_data(self.content, {"prior_edition": edition}, admission.context.cutoff)
                if row.get("status") == "true"]

    def budget_port(self, admission, workflow_id=None):
        transaction = self.journal.current.get()
        if transaction is None:
            with closing(self.journal.connect()) as db, db:
                verify_edition_budget(db, self.config, admission.context, admission.cycle_id, enroll=True)
        else:
            verify_edition_budget(transaction, self.config, admission.context, admission.cycle_id, enroll=True)
        if workflow_id is not None and workflow_id != self.workflow_id(admission):
            if self.config.budget.edition_tokens is None:
                return self.ledger.scoped(workflow_id)
            raise ValueError("The scoped workflow does not match the shared edition admission.")
        return edition_budget_port(self.ledger, self.config.server.namespace, admission.kind,
                                   admission.context, admission.cycle_id, config=self.config)

    def workload(self, admission: Admission, workflow_id):
        if admission.private_context:
            external_location(self.root)
            external_location(self.state)
            bound_pin(binding_path(self.state, admission.cycle_id), admission.cycle_id,
                      self.config.models, admission.private_context)
            pinned_packet(self.content, admission.private_context)
        if isinstance(admission, (OpportunityAdmission, PlanAdmission)) and admission.yt_funding is not None:
            from .yt_funding import WalletFunding
            funding = self.content.get(admission.yt_funding, WalletFunding)
            cap = funding.planning_cap(admission.context.cutoff)
            saved = ((admission.edition.budget,) if isinstance(admission, OpportunityAdmission)
                     else (case.budget for case in admission.source.cases))
            if any(budget != cap for budget in saved):
                raise ValueError("The admitted budget is not supported by the saved matured YT proceeds.")
        review = self.config.trust.verifier(self.root, self.journal.receipt_ledger(workflow_id + "/review"))
        model = self.budget_port(admission, workflow_id)
        if self.config.live_models and (self.config.server.auth == "local-dev" or admission.private_context):
            model = LivePrompts(model, admission, self.content)
        feedback = self.truth.feedback(workflow_id)
        # A worker from before partial signing may have recorded every proposal at display time.
        deferred = {(r["run"], r["key"]) for r in feedback if r.get("kind") == "item" and r["selected"] is None}
        feedback = [r for r in feedback if r.get("kind") != "proposed" or (r["run"], r["key"]) not in deferred]
        if feedback or self.config.truth:
            model = FeedbackPort(model, feedback, self.config.truth is not None, self.edition_truths(admission))
        if isinstance(admission, KnowledgeAdmission):
            operator = self.config.trust.verifier(
                self.root, self.journal.receipt_ledger(workflow_id + "/operator"), role=OPERATOR_ROLE,
            )
            intake = OperatorIntakeNode(
                inbox_for=self.inbox.resolve, write_accepted=self.content.accept,
                registry=OperatorRegistry(operators=admission.operators),
                verifier=StatementReceiptAdapter(operator, admission.policy, self.truth.submission_time),
                catalogue=TRUTH_CATALOGUE.slots,
            )
            rejected = frozenset(r["key"] for r in feedback if r.get("kind") == "item" and r["selected"] is False)
            seal = EditionSealNode(self.content, admission.rights, lambda _: admission.source_facts, rejected=rejected)

            def remember(decision):
                db = self.journal.current.get()
                if db is None:
                    raise RuntimeError("edition decisions require the activity transaction")
                data = json.dumps(wire(decision), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                db.execute("INSERT INTO edition_decisions VALUES (?,?,?)", (workflow_id, decision.receipt_id, data))

            workload = build_knowledge_graph(
                intake=intake, seal=seal, fetch=lambda _: admission.batches, model_port=model, verifier=review,
                rubric=admission.rubric, policy=admission.policy, record_decision=remember,
                offline_inbox=self.inbox, workflow_version=WORKFLOW_VERSION, tracer=self.scorer,
            )
            original_route = workload.steps["route_day"]

            def route_day(state, runtime):
                update = original_route(state, runtime)
                pending_routes = {DayRoute.QUIET_DAY: DayRoute.REPORT, DayRoute.UNAVAILABLE: DayRoute.PARTIAL}
                if (update["day_route"] in pending_routes
                        and self.content.get(state["prior_edition"], EditionDraft).pending_update):
                    return {"day_route": pending_routes[update["day_route"]]}
                return update

            workload = replace(workload, steps={**workload.steps, "route_day": route_day})
        elif isinstance(admission, OpportunityAdmission):
            seen = {r["key"] for r in feedback if r.get("kind") == "proposed"}
            workload = build_opportunity(
                model_port=model, verifier=review, rules=admission.rules, edition=admission.edition,
                creative=admission.private_context is not None,
                ideas=admission.ideas, workflow_version=WORKFLOW_VERSION,
                policy_digest=admission.policy.sha256, tracer=self.scorer,
                reviewed_leads=lambda: {row["id"] for row in
                                        LivePrompts(None, admission, self.content).owner_reviewed_research()},
                already_proposed=lambda scout: opportunity_item(admission, scout).key in seen,
            )
        else:
            workload = build_plan_graph(
                writer=PlanWriter(self.content, admission.rights, lambda *_: admission.source.completed()),
                model_port=model, verifier=review, rubric_ref=admission.rubric,
                workflow_version=WORKFLOW_VERSION, policy_digest=admission.policy.sha256, tracer=self.scorer,
            )

        original_review = workload.steps["final_review"]

        def item_decision(state, runtime):
            response = runtime.response
            try:
                envelope = SignedReviewReceipt.model_validate_json(response["envelope"])
            except (TypeError, ValueError, KeyError):
                return original_review(state, runtime)
            receipt = envelope.receipt
            if admission.kind == "plan" and (not receipt.candidate or receipt.candidate.id != REVIEW_PIN):
                return original_review(state, runtime)
            feedback_rows, updates = [], {}
            ballot = None
            if receipt.candidate and receipt.candidate.id == REVIEW_PIN:
                binding = state["interrupt_payload"].binding
                if codes := review.verify(envelope, binding):
                    return {"decision": None, "refusals": (*state.get("refusals", ()), tuple(codes))}
                try:
                    ballot = self.content.get(receipt.candidate, ItemReview)
                    if ballot.research and ballot.research.run != runtime.workflow_run_id:
                        raise ValueError("The research ballot belongs to a different Knowledge run.")
                    decision, output, updates, feedback_rows = selection(self.content, admission, state, ballot)
                    if admission.kind == "plan":
                        parent = admission.source.edition
                    else:
                        parent = admission.prior_edition if admission.kind == "knowledge" else admission.edition.edition
                    if (decision != response["decision"] or receipt.subject != ballot.subject
                            or receipt.parent_edition != parent or receipt.approved_output != output
                            or receipt.continuation_id != runtime.workflow_run_id):
                        raise ValueError("Item selection does not match the signed receipt")
                except (KeyError, ValueError, OSError):
                    return {"decision": None, "refusals": (*state.get("refusals", ()), ("selection_mismatch",))}
            result = original_review(state, runtime)
            if result.get("decision") is None:
                return result
            last_choices = {r["key"]: r["selected"] for r in feedback
                            if r.get("kind") == "item" and r["stage"] == admission.kind}
            pending_keys = {key for key, selected in last_choices.items() if selected is None}
            rows = review_items(self.content, admission, state).values() if (
                admission.kind == "opportunity" or response["decision"] == "reject" or pending_keys
            ) else ()
            if response["decision"] == "reject" and ballot is None:
                feedback_rows = [
                    {"kind": "item", "key": item.key, "item_id": item.id, "slot": item.slot,
                     "source": item.source, "fingerprint": item.fingerprint, "selected": False,
                     "note": "The owner rejected the whole stage."}
                    for item in rows
                ]
            elif pending_keys:
                recorded = {r["key"] for r in feedback_rows}
                for item in rows:
                    approved = ballot.choices[item.id].selected is True if ballot else response["decision"] == "approve"
                    if approved and item.key in pending_keys - recorded:
                        feedback_rows.append({"kind": "item", "key": item.key, "item_id": item.id, "slot": item.slot,
                                              "source": item.source, "fingerprint": item.fingerprint,
                                              "selected": True, "note": ""})
            if admission.kind == "opportunity":
                feedback_rows.extend(
                    {"kind": "proposed", "item_id": item.id, "key": item.key}
                    for item in rows
                    if ballot is None or ballot.choices[item.id].selected is not None
                )
            if feedback_rows:
                self.truth.remember_items(self.journal.current.get(),
                                          scope_of(self.config.server.namespace, admission.context),
                                          runtime.workflow_run_id, admission.kind, feedback_rows)
            return {**result, **updates}

        return replace(workload, steps={**workload.steps, "final_review": item_decision})

    def report(self, request, runtime):
        admission = self.bound_admission(request, runtime)
        span = trace.get_current_span().get_span_context()
        link = temporal_link(self.config.temporal_ui_base, activity.info().namespace,
                             runtime.workflow_id, runtime.workflow_run_id)
        state = decode(request.state)
        snapshot = stage_snapshot(
            request.kind, state, self.content, temporal=link,
            phoenix=phoenix_link(self.config.phoenix_trace_base, span.trace_id if span.is_valid else None),
        )
        if funding := getattr(admission, "yt_funding", None):
            from .run_report import yt_budget_lines

            snapshot["yt_funding"] = yt_budget_lines(self.content, funding, admission.context.cutoff)
        if request.kind == "knowledge" and state.get("prior_edition"):
            source = {"prior_edition": state["artifact"].pin} if state.get("artifact") else state
            snapshot["truths"] = [row for row in operator_data(self.content, source, admission.context.cutoff)
                                  if row.get("status") == "true"]
        else:
            snapshot["truths"] = self.edition_truths(admission)
        for truth in snapshot["truths"]:
            source = truth.get("source", "")
            if source.lower().startswith(("http:", "https:")):
                truth["source"] = safe_url(source) or "Source URL withheld"
        snapshot["feedback"] = self.truth.feedback(runtime.workflow_id)
        snapshot["used_feedback"] = bool(state.get("usage"))
        cycle = self.cycle_key(admission)
        run_key = cycle or f"{runtime.workflow_id}/{runtime.workflow_run_id}"
        title = f"Cycle {admission.cycle_id}" if cycle else runtime.workflow_id
        report = self.reports.write(run_key, title, request.kind, request.phase, snapshot)
        if request.phase in {"completed", "failed", "cancelled"}:
            self.truth.record(scope_of(self.config.server.namespace, admission.context), runtime.workflow_run_id,
                              request.kind, state.get("desk_results", ()), snapshot["scores"],
                              f"{span.trace_id:032x}" if self.config.trace.enabled and span.is_valid else None)
        return report

    def capture_model(self, request, runtime):
        from .provider_ledger import capture_supervision

        admission = self.admissions[request.binding]
        if not admission.cycle_id:
            return nullcontext([])
        info = activity.info()
        original = info.activity_id.removesuffix(SUPERVISED_RESUME)
        proposal = None
        if original != info.activity_id:
            proposal = self.journal.supervisor_proposal(info, original)
            if not proposal:
                raise ApplicationError("The resumed model step has no original receipt", non_retryable=True)
        return capture_supervision(
            scope=runtime.workflow_id, admission=request.binding, run_id=runtime.workflow_run_id,
            activity_id=original, stage=request.kind, step=request.step, cycle=admission.cycle_id,
            policy=edition_policy(self.config), resume_proposal=proposal,
        )

    def decide_model(self, request, scope, run_id):
        from . import edition_progress
        from .edition_budget import decide_supervision

        admission = self.admissions.get(request.binding)
        if admission is None or not admission.cycle_id:
            raise ApplicationError("A supervisor requires a qualified edition", non_retryable=True)
        self.bound_admission(request, ActivityContext(admission.context, scope, run_id, request.original_activity_id))
        decision = decide_supervision(
            self, request.proposal_id, scope=scope, admission=request.binding, run_id=run_id,
            activity_id=request.original_activity_id, stage=request.kind, step=request.step,
        )
        edition_progress.supervisor(request.kind, request.step, decision)
        return decision

    def handler(self):
        return ActivityWorker(self.journal, {}, resolve=self.resolve, report=self.report, tracer=self.tracer,
                              capture_model=self.capture_model, decide_model=self.decide_model)

    async def start(self, client, pin):
        admission = self.admissions[pin]
        workflow_id = self.workflow_id(admission)
        state = admission.state()
        options = digest([pin, self.model_config_pin])
        with closing(self.journal.connect()) as db, db:
            verify_edition_budget(db, self.config, admission.context, admission.cycle_id, enroll=True)
            db.execute("INSERT OR IGNORE INTO qualified_runs VALUES (?,?)", (workflow_id, options))
            row = effective_configuration(db, workflow_id)
            if row != (options,):
                raise ValueError("use the original inputs and model settings to continue this operation")
            if cycle := self.cycle_key(admission):
                db.execute("INSERT OR IGNORE INTO qualified_cycle_stages VALUES (?,?,?)",
                           (cycle, admission.kind, workflow_id))
                owner = db.execute("SELECT workflow FROM qualified_cycle_stages WHERE cycle=? AND stage=?",
                                   (cycle, admission.kind)).fetchone()
                if owner != (workflow_id,):
                    raise ValueError("this cycle already has a different operation for this stage")
            scope = scope_of(self.config.server.namespace, admission.context)

            def admit_inbox(connection):
                config = self.config.truth
                if config.operator not in admission.operators:
                    raise ValueError("The truth operator is not named in this admission.")
                return self.inbox.admit(
                    state, inbox=private_dir(self.root / config.inbox), include=admission.operator_inbox_ref,
                    approved=self.truth.approved(connection, scope),
                )["operator_inbox_ref"]

            freeze_inbox = isinstance(admission, KnowledgeAdmission) and self.config.truth
            frozen = self.truth.freeze(db, workflow_id, scope, admit_inbox if freeze_inbox else None)
            if frozen:
                state["operator_inbox_ref"] = Pin.model_validate_json(frozen)
        workload = self.workload(admission, workflow_id)
        workload = replace(workload, metadata={**(workload.metadata or {}), "qualified_report": True})
        return await start_workload(
            client, self.config.server.task_queue, workflow_id, pin, workload, state,
            context=admission.context,
        )

    def check(self):
        cycle_stages = set()
        for manifest in self.admissions.values():
            if manifest.working_context is not None:
                self.content.get(manifest.working_context, WorkingContext)
            if cycle := self.cycle_key(manifest):
                stage = (cycle, manifest.kind)
                if stage in cycle_stages:
                    raise ValueError("admit only one operation per cycle stage")
                cycle_stages.add(stage)
            if isinstance(manifest, KnowledgeAdmission):
                self.inbox.resolve(manifest.operator_inbox_ref)
                self.content.get(manifest.prior_edition, EditionDraft)
                if any(batch.cutoff > manifest.context.cutoff
                       or batch.learned_cutoff > manifest.context.learned_cutoff for batch in manifest.batches):
                    raise ValueError("intake batch extends beyond the admitted cutoff")
                roles = ("desk_analyst", "reviewer")
            elif isinstance(manifest, OpportunityAdmission):
                if (manifest.context != manifest.bundle.context
                        or manifest.edition.edition != manifest.bundle.world.edition):
                    raise ValueError("opportunity admission has mismatched context or edition")
                roles = ("buyer_scout", "capability_scout", "market_transfer_scout",
                         "synthesis_editor", "challenger", "reviewer")
            else:
                self.content.get(manifest.source.edition, EditionDraft)
                roles = ("plan_writer", "reviewer")
            for role in roles:
                self.config.models.route(role, "primary")
            self.workload(manifest, self.workflow_id(manifest))


async def deliver_review(handle, pending, decision, envelope):
    if len(envelope.encode()) > 16384:
        raise ValueError("signed envelope is too large")
    await handle.execute_update(
        SPEWorkflow.human_approval, Response(pending.token, {"decision": decision, "envelope": envelope}),
        id=digest([pending.token, envelope]),
    )


async def run(args):
    provider = create_tracer_provider()
    trace.set_tracer_provider(provider)
    runtime = Runtime(args.config, tracer=provider.get_tracer("spe-runtime"))
    runtime.check()
    settings = runtime.config
    if args.command == "check":
        print(f"Qualified configuration: {len(runtime.admissions)} admitted runs; no connection made.")
        return
    if settings.trace.enabled:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.trace.endpoint)))
    client = await settings.server.connect(plugins=[OpenTelemetryPlugin()])
    try:
        if args.command == "serve":
            with worker_lease(runtime.state):
                await make_worker(client, settings.server.task_queue, runtime.handler()).run()
        elif args.command == "start":
            handle = await runtime.start(client, args.admission)
            print(f"{handle.id} {handle.result_run_id}")
            if cycle := runtime.cycle_key(runtime.admissions[args.admission]):
                print(f"Cycle report: {runtime.reports.path / digest(cycle)}", file=sys.stderr)
        else:
            admission = runtime.admissions[args.admission]
            handle = client.get_workflow_handle(runtime.workflow_id(admission), run_id=args.run_id)
            pending = await handle.query(SPEWorkflow.pending)
            if pending is None or pending.channel != "human_approval":
                raise ValueError("this run does not have a pending human approval")
            envelope = args.envelope.read_text()
            await deliver_review(handle, pending, args.decision, envelope)
            print("Signed envelope delivered; inspect the run report for its disposition.")
    finally:
        provider.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="Validate bindings without network or model calls")
    commands.add_parser("serve", help="Run the qualified Temporal worker")
    start = commands.add_parser("start", help="Start a pinned, admitted workload")
    start.add_argument("admission")
    review = commands.add_parser("review", help="Deliver an externally signed human decision")
    review.add_argument("admission")
    review.add_argument("run_id")
    review.add_argument("decision", choices=("approve", "reject", "change"))
    review.add_argument("envelope", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
