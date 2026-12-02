"""Prepare the qualified worker's inputs from bounded public observations."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx

from ..contracts import SourcePolicy, canonical, digest, instant
from ..public_sources import PublicCollector, unavailable_feed_message
from ..source_catalog import DEFAULT_CATALOG, ENDPOINTS, GPU_MARKET_CATALOG, GPU_MARKET_EDITORIAL_SOURCES, source_ids
from ..store import Store
from .contracts import (
    Batch,
    Bundle,
    Context,
    Coverage,
    IntakeError,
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
from .knowledge_admission import DiscoveryEvidence, OfflineKnowledgeInbox
from .knowledge_edition import CATALOGUE, CoverageTable, EditionDraft, coverage_for, initial_money_facts
from .operator_intake import Charter, Fact, is_truth, truth_is_current
from .opportunity_levers import LEVERS, DatedRule, DatedRules
from .opportunity_triage import EditionInputs, IdeaInputs
from .plan_writer import CompletedOpportunity, bind_reviewed_w2_recommendations
from .review_rubrics import EVIDENCE_RUBRIC as RUBRIC
from .qualified_worker import (
    KnowledgeAdmission,
    OpportunityAdmission,
    PlanAdmission,
    PlanSource,
    edition_content,
    private_dir,
    write_immutable,
)
from .research_notebook import WorkingContext
from .review_authority import SignedReviewReceipt
from .routes import FinalReviewOutcome
from .runtime_config import parse_private_document
from .source_duplicates import check_source_duplicates
from .source_selection import is_archived_preproposal


def pin(name, body):
    return Pin(id=name, version="1", sha256=digest(body))


RIGHTS = pin("public-research", "Private SPE research on the seven listed public endpoints.")
POLICY = pin("local-review", "Each stage requires a separate signed human decision.")
RELEASE = pin("local-live-v1", "spe.workload / temporal-next-v1 / local-live-v1")


def source_rights(catalog):
    if catalog == DEFAULT_CATALOG:
        return RIGHTS
    return pin("public-research", {"purpose": "Private SPE research on listed public endpoints.",
                                   "endpoints": [ENDPOINTS[name] for name in source_ids(catalog)]})


def collect(state: Path, cycle: str, started: datetime, source_catalog=DEFAULT_CATALOG):
    feeds = source_ids(source_catalog)
    rights = source_rights(source_catalog)
    store = Store(state / "public-sources.db")
    try:
        policies = {
            name: SourcePolicy(
                name,
                rights.sha256,
                "Owner-requested public source intake",
                True,
                expires_at=(started + timedelta(hours=24)).isoformat(),
            )
            for name in feeds
        }
        optional = GPU_MARKET_EDITORIAL_SOURCES if source_catalog == GPU_MARKET_CATALOG else ()
        collector = PublicCollector(store, policies, optional_sources=optional)
        snapshots, failures = [], []
        for source in feeds:
            try:
                snapshot = collector.collect(cycle, source, datetime.now(UTC).isoformat())
                snapshots.append(snapshot)
                if snapshot.get("coverage") == "unavailable":
                    print(unavailable_feed_message(snapshot), flush=True)
                else:
                    print(f"{source}: {len(snapshot['records'])} records, {snapshot['response_bytes']} bytes", flush=True)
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


def observation(state, snapshot, rights=RIGHTS):
    source = snapshot["source"]
    when = instant(snapshot["retrieved_at"])
    records = []
    for row, meta in zip(snapshot["records"], snapshot["provenance"], strict=True):
        if row["record_id"] != meta["id"]:
            raise ValueError("Source record and provenance identities differ")
        body = canonical(
            {"record": row, "provenance": meta, "response_sha256": snapshot["response_sha256"]}
        ).encode()
        content = Pin(id=f"{source}/{row['record_id']}", version="1", sha256=sha256(body).hexdigest())
        ref = Ref(pin=content, private_path=f"content/{content.sha256}", rights_ref=rights)
        write_immutable(state / ref.private_path, body)
        # This is the dated observation. The pinned provenance keeps the native date, including unknown.
        records.append(IntakeRecord(
            native_id=row["record_id"], revision=snapshot["response_sha256"], origin_group=source,
            url=row["url"], published_at=when, updated_at=None, fetched_at=when, learned_at=when,
            content=ref, deleted=row.get("deleted", False),
        ))
    unavailable = snapshot.get("coverage") == "unavailable"
    batch = Batch(
        schema="spe.intake.v1",
        pin=pin("snapshot", snapshot),
        source_id=source,
        connector=pin(source, ENDPOINTS[source]),
        policy=rights,
        mode="incremental",
        window=Window(start=when, end=when),
        cutoff=when,
        learned_cutoff=when,
        cursor_before=None,
        cursor_after=None,
        records=records,
        coverage=Coverage(status="unavailable", scope=source, missing=[unavailable_feed_message(snapshot)])
        if unavailable else Coverage(
            status="partial",
            scope=f"All {len(records)} saved records in bounded public snapshot",
            missing=["Older records and deletion history"],
        ),
        errors=[IntakeError(class_=f"HTTP {snapshot['http_status']}", retry_after=None)] if unavailable else [],
        commit_id=None,
    )
    # Keep proposals as background. A proposal alone cannot establish observed demand.
    slots = {
        "releases": "livepeer.network.protocol_version",
        "docs": "world.technology.video",
    }
    if source not in slots:
        return batch, None
    # Only these existing first-row claims enter the signed fact review.
    row, content = snapshot["records"][0], records[0].content.pin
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


def knowledge(state, cycle, snapshots, operators, parent=None, *, selection=None, source_catalog=DEFAULT_CATALOG,
              working_context=(), discovery_evidence=(), private_context=None):
    content = edition_content(state)
    for directory in ("content", "admissions", "inbox-snapshots", "inbox"):
        private_dir(state / directory)
    snapshots = tuple(snapshots)
    report = check_source_duplicates(snapshots)
    report_pin = pin("source-duplicates", report)
    content.write(report_pin, canonical(report).encode())
    rights = source_rights(source_catalog)
    observations = [observation(state, item, rights) for item in snapshots]
    selection_pin = None
    source_facts = tuple(f for _, f in observations if f is not None)
    if selection is not None:
        if selection["cycle"] != cycle:
            raise ValueError("Source selection belongs to a different cycle")
        records = [record for batch, _ in observations for record in batch.records]
        use = set()
        for row, record in zip(selection["rows"], records, strict=True):
            ref = record.content.pin
            if row["citation_id"] != f"{ref.id}@{ref.sha256[:12]}":
                raise ValueError("The selected sources differ from the pinned public records")
            if row["decision"] == "use" and not is_archived_preproposal(row["source"], row["url"]):
                use.add(ref.sha256)
        source_facts = tuple(f for f in source_facts if f.source_pin in use)
        selection_pin = pin("source-selection", selection)
        content.write(selection_pin, canonical(selection).encode())
    discovery_pin = None
    if discovery_evidence:
        packet = parse_private_document(canonical({"cycle": cycle, "rows": list(discovery_evidence)}).encode(),
                                        DiscoveryEvidence.model_validate_json, "discovery evidence")
        discovery_pin = content.put("discovery-evidence", packet)
        rights = pin("public-research", {"seed_policy": rights.sha256, "private_research_only": discovery_pin.sha256})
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
    context = knowledge_context(cycle, cutoff)
    return KnowledgeAdmission(
        kind="knowledge",
        private_context=private_context,
        context=context,
        rights=rights,
        policy=POLICY,
        rubric=RUBRIC,
        cycle_id=cycle,
        prior_edition=parent,
        operator_inbox_ref=inbox["operator_inbox_ref"],
        operators=tuple(operators),
        batches=tuple(b for b, _ in observations),
        source_duplicate_check=report_pin,
        source_selection=selection_pin,
        discovery_evidence=discovery_pin,
        source_facts=source_facts,
        working_context=(content.put("owner-working-context", WorkingContext(notes=tuple(working_context)))
                         if working_context else None),
    )


def knowledge_context(cycle, cutoff):
    return Context(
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


def stage_fields(previous, kind):
    operation = previous.cycle_id + "-" + kind
    return {
        "kind": kind,
        "rights": previous.rights,
        "policy": previous.policy,
        "rubric": previous.rubric,
        "cycle_id": previous.cycle_id,
        "working_context": previous.working_context,
        "private_context": previous.private_context,
        "context": previous.context.model_copy(
            update={
                "operation_id": operation,
                "run_id": operation,
            }
        ),
    }


def opportunity(content, admitted, result, projections, *, yt_funding=None):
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
    planning_time = datetime.now(UTC)
    funding = None
    if yt_funding is not None:
        from .yt_funding import WalletFunding
        funding = content.get(yt_funding, WalletFunding)
        # This stage learns its funding after Knowledge closed. Keep the signed world's original date.
        ctx = ctx.model_copy(update={"cutoff": planning_time, "learned_cutoff": planning_time})
        fields["context"] = ctx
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
    world = World(edition=artifact.pin, parent=draft.parent, review=artifact.review, as_of=admitted.context.cutoff)
    inputs = {"context": ctx, "world": world, "mandate": mandate, "registry": registry, "outcomes": outcomes}
    bundle = Bundle(
        schema="spe.bundle.v1",
        **inputs,
        bundle_digest=digest({k: v.model_dump(mode="json") for k, v in inputs.items()}),
    )
    if funding is not None:
        # Only observed, still-available proceeds from matured YTs set the cap.
        # An unrelated YT reaching maturity neither spends nor increases these proceeds.
        budget_ref = yt_funding
        budget = funding.planning_cap(planning_time)
        expiry = None
        currency = "USD" if budget is not None else None
    else:
        budgets = {p: f for p, f in facts.items() if f.slot == "spe.budget.approved"
                   and (not f.treasury or f.as_of <= planning_time < f.treasury.until)}
        budget_ref = projections.get("budget_fact_id")
        budget_pin = next(
            (p for p, f in budgets.items() if f.fact_id == budget_ref), None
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
        if not budget_ref:
            signed_budgets = [p for p, f in budgets.items() if f.treasury and f.provenance == "operator_stated"]
            budget_pin = max(signed_budgets, key=lambda p: (budgets[p].as_of, p.id), default=None)
        currency = projections.get("budget_currency")
        if budget_pin and (terms := budgets[budget_pin].treasury):
            if currency and currency != terms.unit:
                raise ValueError("The planning currency differs from the signed budget")
            currency = terms.unit
        budget_ref = budget_pin or pin("budget-unknown", None)
        budget = Decimal(facts[budget_pin].value) if budget_pin else None
        expiry = facts[budget_pin].treasury.until if budget_pin and facts[budget_pin].treasury else None
        currency = currency if budget_pin else None
    edition = EditionInputs(
        edition=artifact.pin,
        charter_ref=charter,
        goal_ids=tuple(g.id for g in draft.charter.goals),
        limit_ids=tuple(r.id for r in draft.charter.red_lines),
        budget_until=expiry,
        offer_evidence=None if "ideas" in projections or "actions" in projections else {
            p.id: f.value for p, f in facts.items() if f.provenance == "operator_stated"
            and is_truth(f) and truth_is_current(f, planning_time) and "total_usd" in f.value
        },
        supported_facts=tuple(facts),
        fact_text={p.id: str(f.value) for p, f in facts.items()},
        budget=budget,
        budget_currency=currency,
        budget_ref=budget_ref,
    )
    # Local research constraints. These are not claims about the current official incentive programs.
    rules = DatedRules(
        as_of=ctx.cutoff,
        rules=tuple(
            DatedRule(
                id="local-scope-" + lever,
                date=ctx.cutoff.date(),
                lever=lever,
                text=("Private research only. Matured YT proceeds can inform planning. A grant or payment "
                      "requires separate approval." if funding is not None else
                      "Private research only. No funding, eligibility or deployment is verified by this run."),
            )
            for lever in sorted(LEVERS)
        ),
    )
    ideas = {k: IdeaInputs.model_validate_json(canonical(v)) for k, v in projections.get("ideas", {}).items()}
    return OpportunityAdmission(**fields, bundle=bundle, edition=edition, ideas=ideas, rules=rules, yt_funding=yt_funding)


def plan(content, admitted, result, projections):
    if not result.get("committed_digest") or result.get("decision") not in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE):
        raise ValueError("Opportunity ended without a signed approval")
    bundle_input = admitted.bundle.model_dump(mode="json", by_alias=True)
    input_digest = digest({"bundle": bundle_input, "yt_funding": admitted.yt_funding.sha256}
                          if admitted.yt_funding is not None else bundle_input)
    source = CompletedOpportunity(
        cycle_id=admitted.cycle_id,
        input_digest=input_digest,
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
    from .item_review import check_proposed_selection
    check_proposed_selection(admitted, result["draft_body"], source.ideas)
    for key, terms in result["draft_body"].get("proposed_terms", {}).items():
        actions[key] = tuple(PlanAction.model_validate_json(canonical(row)) for row in terms["actions"])
    source = bind_reviewed_w2_recommendations(
        content,
        source,
        approved_digest=result["committed_digest"],
        reviewed_body=result["draft_body"],
        actions=actions,
    )
    return PlanAdmission(**stage_fields(admitted, "plan"), source=PlanSource(**vars(source)), yt_funding=admitted.yt_funding)
