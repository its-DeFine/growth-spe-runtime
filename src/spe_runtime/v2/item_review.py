"""A selection is pinned in the existing signed receipt. The worker rebuilds its exact output."""

from dataclasses import dataclass
from json import dumps

from ..contracts import canonical, digest
from .contracts import ID, Closed, Pin
from .execution import Replace
from .knowledge_edition import (
    CoverageTable,
    EditionDraft,
    UpdateRecord,
    fact_review_key,
    fact_source,
    narrow_edition,
    value_fingerprint,
)
from .truth_loop import checked_note


class Choice(Closed):
    selected: bool
    comment: str = ""


class ItemReview(Closed):
    subject: Pin
    choices: dict[ID, Choice]


REVIEW_PIN = "item-review"


@dataclass(frozen=True)
class ReviewItem:
    id: str
    slot: str
    source: str
    fingerprint: str
    key: str
    description: str


def show_value(value):
    return value if isinstance(value, str) else dumps(value, ensure_ascii=False, sort_keys=True)


def opportunity_item(admission, scout):
    ident = scout.idea.id
    terms = admission.ideas.get(ident)
    supported = set(admission.edition.supported_facts)
    evidence = sorted({(p.id, p.sha256) for p in scout.evidence if p in supported})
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
    fingerprint = digest(inputs)
    source = ", ".join(p[0] for p in evidence) or "No verified evidence"
    return ReviewItem(ident, ident, source, fingerprint, digest([ident, fingerprint]),
                      terms.proposal if terms else ident)


def review_items(content, admission, state):
    if admission.kind == "opportunity":
        return {s.idea.id: opportunity_item(admission, s) for s in state["shortlist"]}
    if admission.kind != "knowledge":
        raise ValueError("Item review is available for facts and opportunities.")
    draft = content.get(state["artifact"].pin, EditionDraft)
    delta = content.get(draft.update_record, UpdateRecord)
    items = {}
    for change in delta.changes:
        fact = change.after
        words = show_value(fact.value)
        if change.before:
            words = f"{show_value(change.before.value)} ({change.before.status}) → {words}"
        items[fact.fact_id] = ReviewItem(
            fact.fact_id, fact.slot, fact_source(content, fact), value_fingerprint(fact),
            fact_review_key(content, fact), f"{words} ({fact.status})",
        )
    return items


def review_subject(admission, state):
    if admission.kind == "knowledge":
        return state["artifact"].pin
    if admission.kind == "opportunity":
        return Pin(id="opportunities", version="1", sha256=digest(state["draft_body"]))
    raise ValueError("Use the whole-stage review for the plan.")


def selected_opportunities(body, keep):
    revised = dict(body)
    for key in ("routes", "revisit_triggers", "criteria", "bodies"):
        revised[key] = {k: v for k, v in body[key].items() if k in keep}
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
    keep = set()
    feedback = []
    for ident, choice in review.choices.items():
        if choice.selected:
            keep.add(ident)
        if choice.comment or not choice.selected:
            note = checked_note(choice.comment)
            item = items[ident]
            feedback.append({"kind": "item", "key": item.key, "item_id": ident, "slot": item.slot,
                             "source": item.source, "fingerprint": item.fingerprint,
                             "selected": choice.selected, "note": note})
    if len(keep) == len(items):
        return "approve", subject, {}, feedback
    if admission.kind == "knowledge":
        artifact = state["artifact"]
        revised = narrow_edition(content, content.get(subject, EditionDraft), keep, admission.context.cutoff)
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
