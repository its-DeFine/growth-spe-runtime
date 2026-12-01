"""Worker-side binding for the sealed S16 recording. All setup and reads run in Activities."""

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from opentelemetry.trace import get_current_span
from temporalio import activity

from ab_model import StageModelPort
from fixture_port import RecordedModel, fetch, load
from spe_runtime.contracts import digest
from spe_runtime.v2.contracts import Batch, Bundle, Context, Gap, Pin, World
from spe_runtime.v2.evaluation import CostCeiling
from spe_runtime.v2.execution import Workload
from spe_runtime.v2.interfaces import PlanAction, PlanDraft, PlanSettings
from spe_runtime.v2.knowledge import build_knowledge_graph
from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
from spe_runtime.v2.knowledge_edition import (
    CATALOGUE, Charter, CoverageTable, EditionContent, EditionDraft, EditionSealNode,
    coverage_for, initial_money_facts,
)
from spe_runtime.v2.knowledge_intake import OperatorIntakeNode, StatementReceiptAdapter
from spe_runtime.v2.model_port import CostPolicy
from spe_runtime.v2.native_state import decode, encode
from spe_runtime.v2.observation import MemoryOutbox, ObserverV2
from spe_runtime.v2.operator_intake import (
    Fact, OperatorRegistry, StatementInbox, StatementMark, make_statement,
)
from spe_runtime.v2.opportunity import build_opportunity
from spe_runtime.v2.opportunity_levers import DatedRules
from spe_runtime.v2.opportunity_triage import Assessment, EditionInputs, GapQuestion, IdeaInputs
from spe_runtime.v2.plan_graph import build_plan_graph
from spe_runtime.v2.plan_writer import CompletedOpportunity, PlanWriter, bind_reviewed_w2_recommendations
from spe_runtime.v2.receipt_verifier import (
    FINAL_REVIEWER_ROLE, OPERATOR_ROLE, OperatorBinding, OperatorReceipt, ReceiptVerifier, operator_signed_message,
)
from spe_runtime.v2.review_authority import IssuerEntry, IssuerKey, IssuerRegistry, RevocationSnapshot
from spe_runtime.v2.routes import FinalReviewOutcome
from spe_runtime.v2.run_report import RunReports, phoenix_link, stage_snapshot, temporal_link
from spe_runtime.v2.run_scoring import RunScoring

NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)
ALG = "test-hmac-sha256"
AUDIENCE = "spe-runtime-w1"
OPERATOR = "test-issuer-operator"
REVIEWER = "test-issuer-reviewer"
# Public synthetic fixture material, identical to the accepted S16 fixture.
FIXTURE_KEY = bytes(range(32))
ROOT = Path(__file__).resolve().parent


def pin(name: str) -> Pin:
    return Pin(id=name, version="1", sha256=hashlib.sha256(name.encode()).hexdigest())


def base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


class FixtureTrust:
    alg = ALG

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        return hmac.compare_digest(hmac.digest(public_key, message, "sha256"), signature)

    def sign(self, binding, *, now) -> StatementMark:
        envelope = OperatorReceipt(
            schema="spe.operator.envelope.v1",
            binding=OperatorBinding(**binding.model_dump(), policy_digest=pin("policy").sha256),
            receipt_id="rcpt-1", issuer=OPERATOR, audience=AUDIENCE, role=OPERATOR_ROLE,
            issued=now, expires=now + timedelta(hours=1), key_id="k1", alg=ALG, signature="unsigned",
        )
        envelope = envelope.model_copy(update={
            "signature": base64url(hmac.digest(FIXTURE_KEY, operator_signed_message(envelope), "sha256"))
        })
        mark = envelope.model_dump(exclude={"schema_", "binding", "audience", "role"})
        return StatementMark(kind="signed", statement_digest=binding.statement_digest, **mark)


def verifier(ledger, *, operator=False) -> ReceiptVerifier:
    role = OPERATOR_ROLE if operator else FINAL_REVIEWER_ROLE
    key = IssuerKey(
        key_id="k1", alg=ALG, public_key=base64url(FIXTURE_KEY),
        not_before=NOW - timedelta(days=30), not_after=NOW + timedelta(days=30),
    )
    entry = IssuerEntry(
        issuer=OPERATOR if operator else REVIEWER, roles=(role,), audiences=(AUDIENCE,),
        keys=(key,), max_ttl_seconds=86_400,
    )
    return ReceiptVerifier(
        audience=AUDIENCE,
        registry=IssuerRegistry(
            schema="spe.review.issuers.v1", version="reg-1", issued=NOW - timedelta(days=1), issuers=(entry,),
        ),
        revocations=RevocationSnapshot(
            schema="spe.review.revocations.v1", version="rev-snap-1",
            issued=NOW - timedelta(minutes=10), next_update=NOW + timedelta(minutes=50),
        ),
        ledger=ledger, verifiers={ALG: FixtureTrust()}, clock=lambda: NOW, mode="offline",
    )


def write_once(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent) as staging:
        staging.write(data)
        staging.flush()
        try:
            path.hardlink_to(staging.name)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError("Immutable fixture content already exists with a different body") from None


def context_for(fixture_id: str) -> Context:
    # Preserve the approved baseline's logical context inside business artifacts.
    # The unique Temporal workflow and operation IDs scope execution and effects.
    return Context(
        task_id="s16-whole-runtime-fixture", revision_id="revision", coordination_id="coordination",
        release=pin("release"), operation_id=fixture_id, run_id=fixture_id, attempt_id="attempt",
        thread_id=fixture_id, cutoff=NOW, learned_cutoff=NOW,
    )


def source_fact() -> Fact:
    return Fact(
        fact_id="fact", model="spe", slot="spe.tools.runtime", value="A limited pilot tool is available.",
        as_of=NOW, provenance="sourced", source_pin=digest("s16 synthetic source"),
    )


class PartialModel(RecordedModel):
    def invoke(self, call, request):
        route = partial_replies()
        if (call.role, call.input_digest) in route.slots:
            return route.invoke(call, request)
        return super().invoke(call, request)


@cache
def partial_replies() -> RecordedModel:
    return RecordedModel(ROOT / "ab_partial_replies.json")


@cache
def recorded_model(day: str) -> RecordedModel:
    return PartialModel() if day == "partial" else RecordedModel()


def exhaust_spe(run_dir: Path, metadata: dict) -> bool:
    return metadata["fault"] == "retry_once" and (run_dir / "exhaust-spe").is_file()


class FixtureRun:
    def __init__(
        self, run_dir, journal, scorer, metadata, *,
        model_policy: CostPolicy | None = None, max_call_cost: CostCeiling | None = None, model_for=None,
    ):
        self.metadata = metadata
        self.exhaust_spe = exhaust_spe(run_dir, metadata)
        self.context = context_for(metadata["fixture_id"])
        self.path = run_dir / "state" / digest(metadata["operation_id"])
        self.path.mkdir(parents=True, exist_ok=True)
        self.content_path = self.path / "content"
        self.content_path.mkdir(exist_ok=True)
        self.content = EditionContent(
            lambda ref: (self.content_path / ref.sha256).read_bytes(),
            lambda ref, data: write_once(self.content_path / ref.sha256, data),
        )
        self.admission = OfflineKnowledgeInbox(self.path / "admission")
        self.inbox = self.path / "inbox"
        self.model_port = StageModelPort(
            self.path / f"model-{metadata['stage']}.db",
            (model_for or recorded_model)(metadata["day"]),
            policy=model_policy, max_call_cost=max_call_cost,
        )
        self.scorer = scorer
        stem = f"fixture/{metadata['operation_id']}"
        self.review = verifier(journal.receipt_ledger(f"{stem}/reviews"))
        self.operator = verifier(journal.receipt_ledger(f"{stem}/operator"), operator=True)

    def store(self, stage, value):
        write_once(self.path / f"{stage}.json",
                   json.dumps(encode(value), separators=(",", ":"), sort_keys=True).encode())

    def restore(self, stage):
        return decode(json.loads((self.path / f"{stage}.json").read_text()))

    def idea(self) -> dict:
        return next(row for row in load("s13c/ideas.json") if row["id"] == self.context.run_id)

    def edition_input(self, _: dict, runtime) -> dict:
        facts = initial_money_facts(NOW)
        prior = self.content.put(
            "knowledge-edition", EditionDraft(
                parent=None, catalogue=self.content.put(CATALOGUE.version, CATALOGUE),
                facts=tuple(self.content.put("fact", fact) for fact in facts),
                accepted=(), questions=(), charter=Charter(),
                coverage=self.content.put("coverage", CoverageTable(rows=coverage_for(facts, now=NOW))),
                update_record=None,
            ),
        )
        self.inbox.mkdir(exist_ok=True)
        if self.metadata["day"] in ("report", "partial"):
            statement = make_statement(
                {
                    "statement_id": "st-1", "operator": OPERATOR, "kind": "goal_or_limit",
                    "text": "The SPE budget for this period is 1200 LPT.",
                    "claims": [{
                        "model": "spe", "slot": "spe.charter.goal", "as_of": NOW.isoformat(),
                        "value": {"id": "goal", "words": "Test small pilots", "success_measure": "pilot count"},
                    }],
                },
                channel="inbox", said_at=NOW, signer=FixtureTrust(),
            )
            write_once(self.inbox / "statement.json", statement.model_dump_json(by_alias=True).encode())
        state = {"prior_edition": prior, "operator_inbox_ref": pin("inbox"), "gaps": (), "intake": ()}
        if self.exhaust_spe:
            state["gaps"] = (Gap(
                schema="spe.gap.v1", pin=pin("b2-gap"), candidate=pin("b2-candidate"), edition=prior,
                affected_claim=pin("b2-claim"), discriminator="b2", requested_scope="fixture",
                knowledge_request="Confirm the missing fact", assigned_desks=["spe"], answer=None,
                review=None, status="open", resume_condition="verified", revisit_trigger="new evidence",
                expires=NOW + timedelta(days=1),
            ),)
        return {"state": self.admission.admit(state, inbox=self.inbox), "context": self.context}

    def edition_workload(self) -> Workload:
        intake = OperatorIntakeNode(
            inbox_for=lambda _: StatementInbox(self.inbox), write_accepted=self.content.accept,
            registry=OperatorRegistry(operators=(OPERATOR,)),
            verifier=StatementReceiptAdapter(self.operator, pin("policy")), catalogue=CATALOGUE.slots,
        )

        def record(decision):
            write_once(self.path / f"review-{digest(decision.receipt_id)}.json",
                       decision.model_dump_json(by_alias=True).encode())

        return build_knowledge_graph(
            intake=intake, seal=EditionSealNode(self.content, pin("rights"), lambda _: (source_fact(),)),
            fetch=lambda _: tuple(Batch.model_validate_json(json.dumps(row)) for row in fetch(self.metadata["day"])),
            model_port=self.model_port, verifier=self.review, rubric=pin("rubric"), policy=pin("policy"),
            record_decision=record, tracer=self.scorer, offline_inbox=self.admission,
        )

    def triage_input(self, w1: dict, runtime) -> dict:
        artifact = w1["edition_decision"].artifact
        draft = self.content.get(artifact.pin, EditionDraft)
        fact = next(ref for ref in draft.facts if self.content.get(ref, Fact).fact_id == source_fact().fact_id)
        fact = fact.model_copy(update={"id": source_fact().fact_id})
        charter = self.content.put("charter", draft.charter)
        templates = json.loads((ROOT / "tests/fixtures/v2/contracts.json").read_text())["examples"]
        bundle = Bundle.model_validate_json(
            json.dumps(next(row["value"] for row in templates if row["model"] == "Bundle"))
        )
        bundle = bundle.model_copy(update={
            "context": self.context,
            "world": World(edition=artifact.pin, review=artifact.review, parent=draft.parent, as_of=NOW),
        })
        edition = EditionInputs(
            edition=artifact.pin, charter_ref=charter,
            goal_ids=tuple(row.id for row in draft.charter.goals),
            limit_ids=tuple(row.id for row in draft.charter.red_lines),
            supported_facts=(fact,), fact_text={fact.id: self.content.get(fact, Fact).value},
            budget=Decimal(5), budget_currency="USD",
            budget_ref=Pin(id="spe.budget", version="1", sha256=digest("spe.budget")),
        )
        prior_fact = Pin(id="fact", version="1", sha256=digest("fact"))
        question = GapQuestion(
            claim=prior_fact, question="Confirm the blocking input", desk="spe",
            resume_condition="verified", expires=templates_cutoff(templates) + timedelta(days=2),
        )
        passed = Assessment(verdict="pass", evidence=(fact,))
        row = self.idea()
        idea = IdeaInputs(
            proposal=row["proposal"], goal_id="goal", goal_fit=passed, cost=Decimal(4), currency="USD",
            resources=passed, measure="paid trials", due_at=NOW + timedelta(days=1), stop_rule="stop at cap",
            owner="operator", limit_checks={}, revisit_trigger="new evidence",
            questions={key: question for key in ("G3", "G5", "G6")},
        )
        self.store("triage-inputs", {"edition": edition, "idea": idea, "fact": fact})
        return {"state": {"bundle": bundle, "world_digest": artifact.pin.sha256}, "context": self.context}

    def triage_workload(self) -> Workload:
        bound = self.restore("triage-inputs")
        rules = DatedRules.model_validate_json(json.dumps(load("s13b/rules-2026-11-27.json")))
        return build_opportunity(
            model_port=self.model_port, verifier=self.review, rules=rules, edition=bound["edition"],
            ideas={self.context.run_id: bound["idea"]}, workflow_version="s16-fixture-w2",
            policy_digest=pin("s16-policy").sha256, tracer=self.scorer,
        )

    def plan_input(self, w2: dict, runtime) -> dict:
        bundle = w2["bundle"]
        bound = self.restore("triage-inputs")
        fact = bound["fact"]
        source = CompletedOpportunity(
            cycle_id=self.context.run_id, input_digest=digest(bundle.model_dump(mode="json", by_alias=True)),
            edition=bundle.world.edition, charter_ref=bound["edition"].charter_ref,
            ideas={item.idea.id: item.idea for item in w2["shortlist"]}, criteria=w2["criteria"],
            cases=w2["cases"], case_bodies=w2["case_bodies"], gaps=w2["gaps"],
        )
        action = PlanAction(
            order=1, action="Count trials", evidence_refs=(fact,), measure="trials",
            target=Decimal(2), due_at=NOW + timedelta(days=1),
        )
        source = bind_reviewed_w2_recommendations(
            self.content, source, approved_digest=w2["committed_digest"], reviewed_body=w2["draft_body"],
            actions={self.context.run_id: (action,)},
        )
        self.store("plan-inputs", {"source": source, "fact": fact})
        state = {
            "world_digest": source.edition.sha256, "charter_ref": source.charter_ref, "cases": source.cases,
            "settings": PlanSettings(sink="off"), "w2_cycle_id": source.cycle_id,
            "w2_input_digest": source.input_digest, "last_completed_plan_input_digest": None,
        }
        return {"state": state, "context": self.context}

    def plan_workload(self) -> Workload:
        bound = self.restore("plan-inputs")
        return build_plan_graph(
            writer=PlanWriter(self.content, pin("rights"), lambda *_: bound["source"]),
            model_port=self.model_port, verifier=self.review, rubric_ref=bound["fact"],
            workflow_version="w2-v2", policy_digest=pin("policy").sha256, tracer=self.scorer,
        )

    def report(self, values: dict, phase: str):
        if not (report_dir := os.environ.get("SPE_AB_REPORT_DIR")):
            return
        stage = {"edition": "knowledge", "triage": "opportunity", "plan": "plan"}[self.metadata["stage"]]
        info = activity.info()
        span = get_current_span().get_span_context()
        parent = self.metadata["operation_id"]
        snapshot = stage_snapshot(
            stage, values, self.content,
            temporal=temporal_link(os.environ.get("SPE_AB_TEMPORAL_UI"), info.namespace,
                                   info.workflow_id, info.workflow_run_id),
            phoenix=phoenix_link(os.environ.get("SPE_AB_PHOENIX_UI"), span.trace_id if span.is_valid else None),
        )
        RunReports(Path(report_dir)).write(parent, parent, stage, phase, snapshot)

    def report_pending(self, workload):
        if not os.environ.get("SPE_AB_REPORT_DIR") or "prepare_review" not in workload.steps:
            return workload
        from dataclasses import replace
        from spe_runtime.v2.native_state import WorkflowState

        def prepare(values, runtime):
            update = workload.steps["prepare_review"](values, runtime)
            staged = WorkflowState(workload.kind, values)
            staged.apply(update)
            self.report(staged.values, "awaiting_review")
            return update

        return replace(workload, steps={**workload.steps, "prepare_review": prepare})

    def artifact(self, values: dict) -> dict:
        self.report(values, "completed")
        stage = self.metadata["stage"]
        if stage == "triage":
            if not (body := values.get("draft_body")):
                return {}
            return {"kind": "opportunities", "body": body, "sha256": digest(body)}
        artifact = values.get("artifact")
        if artifact is None:
            return {}
        if stage == "plan":
            draft = self.content.get(artifact.pin, PlanDraft)
            body, kind = draft.model_dump(mode="json", by_alias=True), "plan"
        else:
            body, kind = self.content.get(artifact.pin, EditionDraft).wire(), "report"
        if digest(body) != artifact.pin.sha256:
            raise ValueError("Content readback did not match the artifact pin")
        return {"kind": kind, "body": body, "sha256": artifact.pin.sha256}


def templates_cutoff(examples) -> datetime:
    return Bundle.model_validate_json(
        json.dumps(next(row["value"] for row in examples if row["model"] == "Bundle"))
    ).context.cutoff


def effect(request, result):
    if request.step != "commit_edition" or request.metadata is None:
        return None
    stage = request.metadata["stage"]
    if stage == "edition":
        decision = result["edition_decision"]
        if decision.decision is not FinalReviewOutcome.APPROVE or decision.artifact.review is None:
            raise ValueError("Edition receipt did not approve the committed artifact")
        approved = decision.approved_digest
    elif stage == "triage":
        approved = result["committed_digest"]
    else:
        row = result["owner_plan"]
        if row is None or row.state != "pending":
            raise ValueError("Plan approval did not create a pending owner row")
        approved = row.payload_sha256
    return request.metadata["operation_id"], stage, approved


def resolve(
    run_dir, journal, tracer, request, runtime, *,
    model_policy: CostPolicy | None = None, max_call_cost: CostCeiling | None = None, model_for=None,
):
    scorer = RunScoring(
        ObserverV2(MemoryOutbox(), workflow_version="s16-whole-fixture-v1"), tracer, synthetic=True,
    )
    fixture = FixtureRun(
        run_dir, journal, scorer, request.metadata, model_policy=model_policy, max_call_cost=max_call_cost, model_for=model_for,
    )
    stage = request.metadata["stage"]
    if request.kind == "cycle":
        prepare = {"edition": fixture.edition_input, "triage": fixture.triage_input, "plan": fixture.plan_input}
        return Workload("cycle", dict, {f"prepare/{stage}": prepare[stage], f"artifact/{stage}": fixture.artifact})
    builder = {"edition": fixture.edition_workload, "triage": fixture.triage_workload, "plan": fixture.plan_workload}
    return fixture.report_pending(builder[stage]())
