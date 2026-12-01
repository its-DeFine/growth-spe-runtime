"""Prepare the qualified worker's inputs from bounded public observations."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx

from ..contracts import SourcePolicy, canonical, digest, instant
from ..public_sources import ENDPOINTS, PublicCollector
from ..store import Store
from .contracts import (
    Batch,
    Bundle,
    Context,
    Coverage,
    IntakeRecord,
    Mandate,
    Outcomes,
    Pin,
    Ref,
    Registry,
    Window,
    World,
)
from .interfaces import PlanAction
from .knowledge_admission import OfflineKnowledgeInbox
from .knowledge_edition import CATALOGUE, CoverageTable, EditionDraft, coverage_for, initial_money_facts
from .operator_intake import Charter, Fact
from .opportunity_levers import LEVERS, DatedRule, DatedRules
from .opportunity_triage import EditionInputs, IdeaInputs
from .plan_writer import CompletedOpportunity, bind_reviewed_w2_recommendations
from .qualified_worker import (
    KnowledgeAdmission,
    OpportunityAdmission,
    PlanAdmission,
    PlanSource,
    edition_content,
    private_dir,
    write_immutable,
)
from .review_authority import SignedReviewReceipt
from .routes import FinalReviewOutcome


def pin(name, body):
    return Pin(id=name, version="1", sha256=digest(body))


RIGHTS = pin("public-research", "Private SPE research on the seven listed public endpoints.")
POLICY = pin("local-review", "Each stage requires a separate signed human decision.")
RUBRIC = pin("evidence-review", "Check source support, missing evidence, provenance and contradictions.")
RELEASE = pin("local-live-v1", "spe.workload / temporal-next-v1 / local-live-v1")


def collect(state: Path, cycle: str, started: datetime):
    store = Store(state / "public-sources.db")
    try:
        policies = {
            name: SourcePolicy(
                name,
                RIGHTS.sha256,
                "Owner-requested public source intake",
                True,
                expires_at=(started + timedelta(hours=24)).isoformat(),
            )
            for name in ENDPOINTS
        }
        collector = PublicCollector(store, policies)
        snapshots, failures = [], []
        for source in ENDPOINTS:
            try:
                snapshot = collector.collect(cycle, source, datetime.now(UTC).isoformat())
                snapshots.append(snapshot)
                print(
                    f"{source}: {len(snapshot['records'])} records, {snapshot['response_bytes']} bytes",
                    flush=True,
                )
            except (httpx.HTTPError, KeyError, ValueError, OSError) as exc:
                status = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                )
                failures.append(f"{source} ({status})")
        if failures:
            raise ValueError("Incomplete public intake. Resume the same cycle for " + ", ".join(failures))
        return snapshots
    finally:
        store.db.close()


def observation(state, snapshot):
    # Each feed contributes its first returned item. The collector keeps the whole bounded response projection.
    row = snapshot["records"][0]
    meta = snapshot["provenance"][0]
    source = snapshot["source"]
    when = instant(snapshot["retrieved_at"])
    body = canonical(
        {"record": row, "provenance": meta, "response_sha256": snapshot["response_sha256"]}
    ).encode()
    content = Pin(id=f"{source}/{row['record_id']}", version="1", sha256=sha256(body).hexdigest())
    ref = Ref(pin=content, private_path=f"content/{content.sha256}", rights_ref=RIGHTS)
    write_immutable(state / ref.private_path, body)
    # The admitted record is our dated observation. Source-native dates, including unknown, are in its bytes.
    record = IntakeRecord(
        native_id=row["record_id"],
        revision=snapshot["response_sha256"],
        origin_group=source,
        url=row["url"],
        published_at=when,
        updated_at=None,
        fetched_at=when,
        learned_at=when,
        content=ref,
        deleted=False,
    )
    batch = Batch(
        schema="spe.intake.v1",
        pin=pin("snapshot", snapshot),
        source_id=source,
        connector=pin(source, ENDPOINTS[source]),
        policy=RIGHTS,
        mode="incremental",
        window=Window(start=when, end=when),
        cutoff=when,
        learned_cutoff=when,
        cursor_before=None,
        cursor_after=None,
        records=[record],
        coverage=Coverage(
            status="partial",
            scope="First returned item in bounded public snapshot",
            missing=["Older records and deletion history"],
        ),
        errors=[],
        commit_id=None,
    )
    # Record what the source actually said. A forum statement is evidence of a report, not proof of demand.
    slots = {
        "releases": "livepeer.network.protocol_version",
        "docs": "world.technology.video",
        "forum-demand": "livepeer.network.demand",
    }
    if source not in slots:
        return batch, None
    slot = slots[source]
    excerpt = row["text"].partition(". ")[2] or row["text"]
    fact = Fact(
        fact_id=f"observation:{source}:{content.sha256[:16]}",
        model=slot.split(".")[0],
        slot=slot,
        value=f"{source} reported: {excerpt[:400]}",
        as_of=when,
        provenance="sourced",
        source_pin=content.sha256,
    )
    return batch, fact


def knowledge(state, cycle, snapshots, operators, parent=None):
    content = edition_content(state)
    for directory in ("content", "admissions", "inbox-snapshots", "inbox"):
        private_dir(state / directory)
    observations = [observation(state, item) for item in snapshots]
    cutoff = datetime.now(UTC)  # The signed inbox can arrive after the last public fetch.
    if parent is None:
        facts = initial_money_facts(cutoff)
        parent = content.put(
            "knowledge-edition",
            EditionDraft(
                parent=None,
                catalogue=content.put(CATALOGUE.version, CATALOGUE),
                facts=tuple(content.put("fact", fact) for fact in facts),
                accepted=(),
                questions=(),
                charter=Charter(),
                coverage=content.put("coverage", CoverageTable(rows=coverage_for(facts, now=cutoff))),
                update_record=None,
            ),
        )
    inbox = OfflineKnowledgeInbox(state / "inbox-snapshots").admit({}, inbox=state / "inbox")
    context = Context(
        task_id="livepeer-growth",
        revision_id="local-live-v1",
        coordination_id="local-live",
        release=RELEASE,
        operation_id=cycle + "-knowledge",
        run_id=cycle + "-knowledge",
        attempt_id="1",
        thread_id=cycle,
        cutoff=cutoff,
        learned_cutoff=cutoff,
    )
    return KnowledgeAdmission(
        kind="knowledge",
        context=context,
        rights=RIGHTS,
        policy=POLICY,
        rubric=RUBRIC,
        cycle_id=cycle,
        prior_edition=parent,
        operator_inbox_ref=inbox["operator_inbox_ref"],
        operators=tuple(operators),
        batches=tuple(b for b, _ in observations),
        source_facts=tuple(f for _, f in observations if f is not None),
    )


def stage_fields(previous, kind):
    operation = previous.cycle_id + "-" + kind
    return {
        "kind": kind,
        "rights": previous.rights,
        "policy": previous.policy,
        "rubric": previous.rubric,
        "cycle_id": previous.cycle_id,
        "context": previous.context.model_copy(
            update={
                "operation_id": operation,
                "run_id": operation,
            }
        ),
    }


def opportunity(content, admitted, result, projections):
    decision = result.get("edition_decision")
    if (
        not decision
        or decision.decision not in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE)
        or not decision.artifact.review
        or decision.approved_digest != decision.artifact.pin.sha256
    ):
        raise ValueError("Knowledge ended without a signed edition approval")
    artifact = decision.artifact
    draft = content.get(artifact.pin, EditionDraft)
    facts = {
        ref.model_copy(update={"id": fact.fact_id}): fact
        for ref in draft.facts
        if (fact := content.get(ref, Fact)).status == "supported"
    }
    charter = content.put("charter", draft.charter)
    fields = stage_fields(admitted, "opportunity")
    ctx = fields["context"]
    until = ctx.cutoff + timedelta(days=1)
    goals = [g.words for g in draft.charter.goals]
    mandate = Mandate(
        pin=charter,
        goal="; ".join(goals)[:256] or "Identify evidence gaps for human review",
        questions=[q.text[:256] for q in draft.questions if q.status == "open"],
        as_of=ctx.cutoff,
        expires=until,
    )
    registry = Registry(pin=pin("admitted-programs", []), programs=[], as_of=ctx.cutoff, expires=until)
    outcomes = Outcomes(pin=pin("admitted-outcomes", []), items=[], as_of=ctx.cutoff)
    world = World(edition=artifact.pin, parent=draft.parent, review=artifact.review, as_of=ctx.cutoff)
    inputs = {"context": ctx, "world": world, "mandate": mandate, "registry": registry, "outcomes": outcomes}
    bundle = Bundle(
        schema="spe.bundle.v1",
        **inputs,
        bundle_digest=digest({k: v.model_dump(mode="json") for k, v in inputs.items()}),
    )
    budget_ref = projections.get("budget_fact_id")
    budget_pin = next(
        (p for p, f in facts.items() if f.fact_id == budget_ref and f.slot == "spe.budget.approved"), None
    )
    if budget_ref and not budget_pin:
        omitted = False
        if decision.decision == FinalReviewOutcome.CHANGE:
            envelope = content.get(artifact.review, SignedReviewReceipt)
            original = content.get(envelope.receipt.subject, EditionDraft)
            omitted = any(f.fact_id == budget_ref and f.slot == "spe.budget.approved"
                          for p in original.facts if (f := content.get(p, Fact)).status == "supported")
        if not omitted:
            raise ValueError("The supplied budget fact is absent from the signed edition")
    edition = EditionInputs(
        edition=artifact.pin,
        charter_ref=charter,
        goal_ids=tuple(g.id for g in draft.charter.goals),
        limit_ids=tuple(r.id for r in draft.charter.red_lines),
        supported_facts=tuple(facts),
        fact_text={p.id: str(f.value) for p, f in facts.items()},
        budget=Decimal(facts[budget_pin].value) if budget_pin else None,
        budget_currency=projections.get("budget_currency") if budget_pin else None,
        budget_ref=budget_pin or pin("budget-unknown", None),
    )
    # Local research constraints. These are not claims about the current official incentive programs.
    rules = DatedRules(
        as_of=ctx.cutoff,
        rules=tuple(
            DatedRule(
                id="local-scope-" + lever,
                date=ctx.cutoff.date(),
                lever=lever,
                text="Private research only. No funding, eligibility or deployment is verified by this run.",
            )
            for lever in sorted(LEVERS)
        ),
    )
    ideas = {k: IdeaInputs.model_validate_json(canonical(v)) for k, v in projections.get("ideas", {}).items()}
    return OpportunityAdmission(**fields, bundle=bundle, edition=edition, ideas=ideas, rules=rules)


def plan(content, admitted, result, projections):
    if not result.get("committed_digest") or result.get("decision") not in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE):
        raise ValueError("Opportunity ended without a signed approval")
    source = CompletedOpportunity(
        cycle_id=admitted.cycle_id,
        input_digest=digest(admitted.bundle.model_dump(mode="json", by_alias=True)),
        edition=admitted.bundle.world.edition,
        charter_ref=admitted.edition.charter_ref,
        ideas={item.idea.id: item.idea for item in result["shortlist"]},
        criteria=result["criteria"],
        cases=result["cases"],
        case_bodies=result["case_bodies"],
        gaps=result["gaps"],
    )
    actions = {
        k: tuple(PlanAction.model_validate_json(canonical(a)) for a in rows)
        for k, rows in projections.get("actions", {}).items() if k in source.ideas
    }
    source = bind_reviewed_w2_recommendations(
        content,
        source,
        approved_digest=result["committed_digest"],
        reviewed_body=result["draft_body"],
        actions=actions,
    )
    return PlanAdmission(**stage_fields(admitted, "plan"), source=PlanSource(**vars(source)))
