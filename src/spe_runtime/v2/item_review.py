"""A selection is pinned in the existing signed receipt. The worker rebuilds its exact output."""

from dataclasses import dataclass, replace
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads

from pydantic import Field, field_validator, model_validator

from ..contracts import canonical, digest
from .contracts import ID, ID_MAX, Closed, Hash, Pin, is_none
from .execution import Replace
from .interfaces import PlanDraft, PlanIdea, ProposedFact
from .knowledge_edition import (
    CoverageTable,
    EditionDraft,
    UpdateRecord,
    fact_review_key,
    fact_source,
    narrow_edition,
    value_fingerprint,
)
from .knowledge_intake import PinnedInputUnavailable
from .operator_intake import Fact
from .run_report import plan_design_lines, safe_url, validation_plan_lines
from .truth_loop import checked_note


class Choice(Closed):
    selected: bool | None
    comment: str = ""


class ResearchRow(ProposedFact):
    id: Hash
    selected: bool | None
    source_check: tuple[str, ...] = ()
    comment: str = ""
    headline: str | None = None

    @field_validator("comment")
    @classmethod
    def validate_comment(cls, value):
        return checked_note(value) if value else ""


class ResearchPacket(Closed):
    cycle: ID
    run: ID
    draft_digest: Hash
    rows: tuple[ResearchRow, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_rows(self):
        if len({row.id for row in self.rows}) != len(self.rows):
            raise ValueError("A research proposal occurs twice in this ballot.")
        return self


class ItemReview(Closed):
    subject: Pin
    choices: dict[ID, Choice]
    research: ResearchPacket | None = Field(default=None, exclude_if=is_none)


REVIEW_PIN = "item-review"


@dataclass(frozen=True)
class ReviewItem:
    id: str
    slot: str
    source: str
    fingerprint: str
    key: str
    description: str
    source_links: tuple[tuple[str, str], ...] = ()


def show_value(value):
    return value if isinstance(value, str) else dumps(value, ensure_ascii=False, sort_keys=True)


def observation_links(content, fact):
    if fact.provenance != "sourced" or not fact.fact_id.startswith("observation:"):
        return ()
    raw = content.read(Pin(id="observation", version="1", sha256=fact.source_pin))
    if sha256(raw).hexdigest() != fact.source_pin:
        raise PinnedInputUnavailable("Public source record differs from its pin")
    record = loads(raw)["record"]
    url = record.get("url")
    url = safe_url(url) if isinstance(url, str) else None
    if not url:
        return ()
    feed = fact.fact_id.split(":", 2)[1]
    return ((f"{feed}/{record['record_id']}", url),)


def opportunity_links(content, supported, scout, body):
    ident = scout.idea.id
    refs = set(scout.evidence)
    terms = body.get("proposed_terms", {}).get(ident, {})
    for action in terms.get("actions", ()):
        refs.update(Pin.model_validate(p) for p in action["evidence_refs"])
    for criterion in body.get("criteria", {}).get(ident, ()):
        refs.update(Pin.model_validate(p) for p in criterion["evidence"])
    reasons = body.get("bodies", {}).get(ident, {})
    cited_ids = {fid for rows in reasons.values() for reason in rows for fid in reason["facts"]}
    links = set()
    for p in supported:
        if not p.id.startswith("observation:") or (p not in refs and p.id not in cited_ids):
            continue
        try:
            fact = content.get(p, Fact)
            if fact.fact_id == p.id:
                links.update(observation_links(content, fact))
        except (PinnedInputUnavailable, FileNotFoundError):
            # Older admissions can carry only the fact references visible in the row.
            continue
    return tuple(sorted(links))


def describe_design(design):
    labels = (("beneficiary", "Who benefits"), ("constraint", "What stops participation"),
              ("exchange", "Proposed exchange and responsibilities"), ("demand_path", "Route to recurring demand"),
              ("integration", "Integration status"), ("basis", "Source support"), ("owner_premise", "Owner premise"),
              ("conjecture", "New hypothesis"), ("continuity", "Why participation could continue"),
              ("cost_and_risk", "Costs, downside and unconfirmed support"), ("test_owner", "Proposed test owner"),
              ("test_resources", "Test inputs and prerequisites"), ("checkpoint", "Checkpoint"))
    lines = [f"{label}: {design[key].replace('_', ' ') if key == 'integration' else design[key]}"
             for key, label in labels if design.get(key)]
    if mission := design.get("mission_proposal"):
        if isinstance(mission, dict):
            lines.append("Proposed mission: " + " · ".join(f"{k.replace('_', ' ')}: {v}" for k, v in mission.items()
                                                          if v is not None))
        else:
            lines.append("Proposed mission: " + mission)
    return "\n".join(lines)


def describe_decision(row):
    title = f"{row['candidate_id']} · {row['disposition']}"
    if original := row.get("submitted_id"):
        title += f" (submitted as {original})"
    if row.get("merge_into"):
        title += f" into {row['merge_into']}"
    return f"{title} — {row['reason']}"


def opportunity_item(admission, scout):
    ident = scout.idea.id
    terms = admission.ideas.get(ident)
    supported = set(admission.edition.supported_facts)
    evidence = sorted({(p.id, p.sha256) for p in scout.evidence if p in supported})
    if test := scout.research_test:
        # A new wallet observation alone cannot change this private, no-spend research question.
        inputs = [test.lead_id, evidence, test.hypothesis.casefold(), test.free_test.casefold(),
                  test.missing_evidence.casefold(), test.stop_rule.casefold()]
        if test.supporting_lead_ids or scout.design:
            inputs.extend([sorted(test.supporting_lead_ids), scout.design.model_dump(mode="json") if scout.design else None])
        fingerprint = digest(inputs)
        description = (f"Conditional research: {test.hypothesis}\nMissing evidence: {test.missing_evidence}"
                       f"\nPrivate test (no spend): {test.free_test}\nStop: {test.stop_rule}")
        return ReviewItem(ident, ident, f"Selected research lead {test.lead_id}", fingerprint,
                          digest(["conditional_research", fingerprint]), description)
    # The workflow, survey date, world digest and model-generated idea pin can
    # all rotate on a reread. Compare the inputs that can change this proposal.
    inputs = {
        "evidence": evidence,
        "terms": terms.model_dump(mode="json") if terms else None,
        "charter": admission.edition.charter_ref.sha256,
        "budget": admission.edition.budget_ref.sha256,
        "currency": admission.edition.budget_currency,
        "rules": sorted((r.id, r.lever, r.text) for r in admission.rules.rules),
    }
    if admission.edition.offer_evidence is not None:
        inputs["signed_offers"] = admission.edition.offer_evidence
    if scout.design:
        inputs["design"] = scout.design.model_dump(mode="json")
    fingerprint = digest(inputs)
    source = ", ".join(p[0] for p in evidence) or "No verified evidence"
    return ReviewItem(ident, ident, source, fingerprint, digest([ident, fingerprint]),
                      terms.proposal if terms else ident)


def describe_proposal(terms, route, facts):
    lines = [f"{terms['proposal']} · {route}",
             f"Goal {terms['goal_id']} · proposed cost {terms['cost']} {terms['currency']} · owner {terms['owner']}",
             f"Stop: {terms['stop_rule']}"]
    offer = terms.get("offer_ref")
    lines.append(f"Signed offer: {facts.get(offer['id'], 'Unverified')} [{offer['id']}]"
                 if offer else "Signed offer: unknown")
    for action in terms["actions"]:
        refs = ", ".join(p["id"] for p in action["evidence_refs"])
        lines.append(f"{action['order']}. {action['action']} · {action['measure']} {action['target']} "
                     f"· due {action['due_at']} · evidence {refs}")
    return "\n".join(lines)


def plan_item_id(row):
    kind, candidate = ("idea", row.idea) if isinstance(row, PlanIdea) else ("research", row.candidate)
    fingerprint = digest(row.model_dump(mode="json", by_alias=True))
    name = candidate.id[:ID_MAX - len(kind) - len(fingerprint) - 2]
    return f"{kind}:{name}:{fingerprint}"


def plan_items(draft):
    items = {}
    for row in (*draft.ideas, *draft.research):
        ident = plan_item_id(row)
        if ident in items:
            raise ValueError("The Plan contains duplicate review items.")
        if isinstance(row, PlanIdea):
            candidate = row.idea
            lines = [f"Goal: {row.goal_id} · Cost: {row.cost} {row.currency} · Planning ceiling: {row.budget} {row.currency}",
                     f"Owner: {row.owner} · Stop: {row.stop_rule}"]
            for action in row.actions:
                refs = ", ".join(p.id for p in action.evidence_refs)
                lines.append(f"{action.order}. {action.action} · {action.measure}: {action.target} · due {action.due_at.isoformat()} · Evidence: {refs}")
            if row.design:
                lines.extend(plan_design_lines(row.design.model_dump(mode="json")))
            source = ", ".join(p.id for p in row.reasons)
        else:
            candidate = row.candidate
            if row.discriminator == "conditional_research":
                lines = validation_plan_lines(row.model_dump(mode="json"))
            else:
                lines = [f"Research question — {row.requested_scope}", f"Requested check — {row.knowledge_request}",
                         f"Evidence needed — {row.resume_condition}", f"Revisit when — {row.revisit_trigger}",
                         f"Research desk — {', '.join(row.assigned_desks)}", f"Review by — {row.expires.date()}"]
            source = row.affected_claim.id
        fingerprint = ident.rsplit(":", 1)[1]
        items[ident] = ReviewItem(ident, candidate.id, source, fingerprint, digest(["plan", ident]), "\n".join(lines))
    return items


def selected_plan(draft, subject, keep):
    ideas = tuple(row for row in draft.ideas if plan_item_id(row) in keep)
    research = tuple(row for row in draft.research if plan_item_id(row) in keep)
    chosen = {row.idea.id for row in ideas}
    return PlanDraft.model_validate({
        **dict(draft), "decision_line": tuple(row for row in draft.decision_line if row.idea_id in chosen),
        "ideas": ideas, "research": research, "goal_id": ideas[0].goal_id if ideas else None,
        "selected_from": subject,
    })


def review_items(content, admission, state):
    if admission.kind == "plan":
        return plan_items(content.get(state["artifact"].pin, PlanDraft))
    if admission.kind == "opportunity":
        rows = {}
        body = state["draft_body"]
        for scout in state["shortlist"]:
            row = opportunity_item(admission, scout)
            links = opportunity_links(content, admission.edition.supported_facts, scout, body)
            if scout.research_test:
                from .run_report import reviewed_source
                gap = next((g for g in state["gaps"] if g.candidate == scout.idea
                            and g.discriminator == "conditional_research"), None)
                if gap and (source := reviewed_source(content, gap)):
                    row = replace(row, source=f"{row.source} · {source}")
            if terms := body.get("proposed_terms", {}).get(row.id):
                row = replace(row, description=describe_proposal(terms, body["routes"][row.id], body["supported_facts"]))
            if scout.design:
                assessment = {"needs_research": "Research or feasibility work", "good": "Ready for planning",
                              "reject": "Fails the current evidence or feasibility checks"}.get(
                                  body.get("routes", {}).get(row.id), "Awaiting assessment")
                row = replace(row, description="Assessment: " + assessment + "\n" + describe_design(scout.design.model_dump(mode="json")) + "\n" + row.description)
            if source_urls := {url for token in row.source.split() if (url := safe_url(token))}:
                links = tuple(sorted(set(links) | {("Read selected source", url) for url in source_urls}))
            rows[row.id] = replace(row, source_links=links)
        return rows
    if admission.kind != "knowledge":
        raise ValueError("Item review is available for facts and opportunities.")
    draft = content.get(state["artifact"].pin, EditionDraft)
    delta = content.get(draft.update_record, UpdateRecord)
    items = {}
    for change in delta.changes:
        fact = change.after
        words = show_value(fact.value)
        if fact.treasury:
            words += f" {fact.treasury.unit} through {fact.treasury.until.isoformat()}"
        if change.before:
            words = f"{show_value(change.before.value)} ({change.before.status}) → {words}"
        items[fact.fact_id] = ReviewItem(
            fact.fact_id, fact.slot, fact_source(content, fact), value_fingerprint(fact),
            fact_review_key(content, fact), f"{words} ({fact.status})",
            observation_links(content, fact),
        )
    return items


def review_subject(admission, state):
    if admission.kind in ("knowledge", "plan"):
        return state["artifact"].pin
    if admission.kind == "opportunity":
        return Pin(id="opportunities", version="1", sha256=digest(state["draft_body"]))
    raise ValueError("Unknown review stage.")


def check_proposed_selection(admission, body, keep):
    proposed = body.get("proposed_terms", {})
    chosen = [proposed[k] for k in keep if k in proposed and body["routes"][k] == "good"]
    priced = ([case for case in body["cases"] if case["idea_id"] in keep]
              if getattr(admission, "yt_funding", None) else chosen)
    if priced and (admission.edition.budget is None or sum(Decimal(row["cost"]) for row in priced) > admission.edition.budget):
        raise ValueError("Selected proposals exceed the planning budget. Keep a smaller selection.")
    if chosen:
        offers = [row["offer_ref"]["sha256"] for row in chosen]
        if len(offers) != len(set(offers)):
            raise ValueError("Two selected proposals use the same signed offer. Choose one.")


def selected_opportunities(body, keep):
    revised = dict(body)
    for key in ("routes", "revisit_triggers", "criteria", "bodies"):
        revised[key] = {k: v for k, v in body[key].items() if k in keep}
    if "proposed_terms" in body:
        revised["proposed_terms"] = {k: v for k, v in body["proposed_terms"].items() if k in keep}
    revised["candidates"] = [r for r in body["candidates"] if r["idea"]["id"] in keep]
    for key in ("comparisons", "challenges", "cases"):
        revised[key] = [r for r in body[key] if r["idea_id"] in keep]
    revised["gaps"] = [r for r in body["gaps"] if r["candidate"]["id"] in keep]
    cited = {p["id"] for rows in revised["criteria"].values() for r in rows for p in r["evidence"]}
    for reasons in revised["bodies"].values():
        cited.update(f for rows in reasons.values() for reason in rows for f in reason["facts"])
    revised["supported_facts"] = {k: v for k, v in body["supported_facts"].items() if k in cited}
    return revised


def selection(content, admission, state, review):
    """Derive the signed output and downstream typed state from the same checked choices."""
    items = review_items(content, admission, state)
    subject = review_subject(admission, state)
    if review.subject != subject or items.keys() != review.choices.keys():
        raise ValueError("The selection differs from the pending draft.")
    if review.research and (admission.kind != "knowledge" or review.research.cycle != admission.cycle_id):
        raise ValueError("The research belongs to a different Knowledge cycle.")
    research_decided = review.research and any(row.selected is not None for row in review.research.rows)
    if items and all(c.selected is None for c in review.choices.values()) and not research_decided:
        raise ValueError("Choose Yes or No for at least one item before signing.")
    keep = set()
    feedback = []
    for ident, choice in review.choices.items():
        if choice.selected:
            keep.add(ident)
        if choice.comment or not choice.selected:
            note = checked_note(choice.comment) if choice.comment else ""
            item = items[ident]
            feedback.append({"kind": "item", "key": item.key, "item_id": ident, "slot": item.slot,
                             "source": item.source, "fingerprint": item.fingerprint,
                             "selected": choice.selected, "note": note})
    if admission.kind == "opportunity":
        check_proposed_selection(admission, state["draft_body"], keep)
    if admission.kind == "plan" and not keep:
        if not items:
            raise ValueError("The Plan contains no items to select.")
        return "reject", None, {"draft": None, "artifact": None, "research": ()}, feedback
    if len(keep) == len(items):
        return "approve", subject, {}, feedback
    if admission.kind == "knowledge":
        artifact = state["artifact"]
        pending = frozenset(k for k, choice in review.choices.items() if choice.selected is None)
        revised = narrow_edition(content, content.get(subject, EditionDraft), keep, admission.context.cutoff,
                                 pending=pending)
        pin = content.put("knowledge-edition", revised)
        coverage = content.get(revised.coverage, CoverageTable).rows
        view = state["edition_view"].model_copy(update={
            "edition": pin, "coverage": coverage, "fact_refs": revised.facts, "update_record": revised.update_record,
        })
        updates = {
            "artifact": artifact.model_copy(update={
                "pin": pin, "output": artifact.output.model_copy(update={"pin": pin, "private_path": pin.sha256}),
                "coverage": revised.coverage,
            }),
            "edition_view": view,
            "operator_question_ids": tuple(q.question_id for q in revised.questions if q.status == "open"),
        }
    elif admission.kind == "plan":
        draft = selected_plan(content.get(subject, PlanDraft), subject, keep)
        pin = content.put("plan", draft)
        artifact = state["artifact"]
        updates = {"draft": draft, "research": draft.research, "artifact": artifact.model_copy(update={
            "pin": pin, "supersedes": subject,
            "output": artifact.output.model_copy(update={"pin": pin, "private_path": pin.sha256}),
        })}
    else:
        body = selected_opportunities(state["draft_body"], keep)
        pin = subject.model_copy(update={"sha256": digest(body)})
        content.write(pin, canonical(body).encode())
        updates = {
            "draft_body": body,
            "shortlist": tuple(s for s in state["shortlist"] if s.idea.id in keep),
            "cases": tuple(c for c in state["cases"] if c.idea_id in keep),
            "gaps": Replace(tuple(g for g in state["gaps"] if g.candidate.id in keep)),
            "gap_requests": tuple(r for r in state["gap_requests"] if r["candidate"] in keep),
        }
        for key in ("criteria", "case_bodies", "triage_routes", "revisit_triggers"):
            updates[key] = {k: v for k, v in state[key].items() if k in keep}
        for key in ("comparisons", "challenges"):
            updates[key] = Replace(tuple(r for r in state[key] if r.idea_id in keep))
    return "change", pin, updates, feedback
