"""Build private, static HTML and Markdown from typed run state and pinned artifacts."""

import fcntl
import json
import os
import re
import shlex
from collections import defaultdict
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit, urlunsplit

from ..contracts import digest
from .interfaces import PlanDraft
from .knowledge_edition import TRUTH_CATALOGUE, EditionContent, EditionDraft, UpdateRecord
from .operator_intake import is_truth
from .run_scoring import score_artifact

DESKS = {
    "livepeer": "Livepeer", "world_technology": "Technology",
    "market_competitor": "Market and competitors", "spe": "SPE",
}
CSS = """
:root {color-scheme:light dark; --paper:#f0f5f8; --ink:#142434; --muted:#465e72;
--rule:#a8bdcb; --focus:#874900; --panel:#fff2da; --link:#165681}
@media (prefers-color-scheme:dark) {:root {--paper:#121d29;--ink:#f2f6fa;--muted:#bacad5;
--rule:#496275;--focus:#ffcd86;--panel:#2b2926;--link:#9ad5ff}}
* {box-sizing:border-box}
body {margin:0;background:var(--paper);color:var(--ink);font:1rem/1.65 system-ui,sans-serif}
article {max-width:48rem;padding:clamp(1.25rem,5vw,4rem);margin:auto;overflow-wrap:anywhere}
h1,h2 {font-family:Georgia,serif;line-height:1.12}
h1 {font-size:clamp(2.5rem,7vw,4.2rem);font-weight:normal;margin:.1em 0 .28em}
h2 {font-size:clamp(1.6rem,4vw,2.1rem);margin:0 0 .65em}
section {padding:1.75rem 0;border-top:1px solid var(--rule)}
h3 {font-size:1.05rem;margin:1.2em 0 .35em}
p {margin:.3em 0 .65em}
ul {padding-inline-start:1.3em} li {margin-bottom:.55em}
a {color:var(--link);text-underline-offset:.2em}
a:focus-visible {outline:2px solid currentColor;outline-offset:3px}
header p,.evidence {color:var(--muted)}
.decision {background:var(--panel);border:0;border-left:.3rem solid var(--focus);padding:1.25rem}
.decision h2 {color:var(--focus)}
"""


def wire(value):
    return value.model_dump(mode="json", by_alias=True)


def safe_url(url):
    if not url:
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("https", "http") and parts.hostname and not parts.username
                and not parts.password and not re.search(r"""[\s<>"\\]""", url)):
            # Don't export source access parameters or fragments to a static document.
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        pass
    return None


def locate_sources(batches):
    index = defaultdict(set)
    for batch in batches:
        for record in batch.records:
            url = safe_url(record.url)
            if url:
                entry = (url, record.published_at.date().isoformat())
                index[record.content.pin.sha256].add(entry)
                index[batch.pin.sha256].add(entry)
    return index


def reviewed_source(content, gap):
    """Read the selected lead from the content-addressed Knowledge review behind this test."""
    from .item_review import REVIEW_PIN, ItemReview
    from .review_authority import SignedReviewReceipt

    from .knowledge_edition import fact_source
    from .operator_intake import Fact

    receipt = content.get(gap.affected_claim, SignedReviewReceipt).receipt
    if receipt.decision not in ("accept", "supersede") or receipt.approved_output != gap.edition:
        return None
    sources = {}
    if receipt.candidate and receipt.candidate.id == REVIEW_PIN:
        ballot = content.get(receipt.candidate, ItemReview)
        if ballot.research and ballot.subject == receipt.subject and ballot.research.run == receipt.continuation_id:
            sources = {row.id: row.source for row in ballot.research.rows if row.selected is True}
    ids = tuple(dict.fromkeys((gap.research_lead_id, *gap.supporting_lead_ids)))
    if missing := set(ids) - sources.keys():
        for pin in content.get(gap.edition, EditionDraft).facts:
            if pin.sha256 in missing and (fact := content.get(pin, Fact)).status == "supported":
                sources[pin.sha256] = fact_source(content, fact)
    if all(ident in sources for ident in ids):
        return " · ".join(" ".join((safe_url(token) or "[source withheld]") if "://" in token else token
                                    for token in sources[ident].split()) for ident in ids)
    return None


def stage_snapshot(stage, state, content: EditionContent, *, temporal=None, phoenix=None):
    """Project only business fields; never include prompts or signed envelopes."""
    artifact = state.get("artifact")
    draft = state.get("draft")
    edition = None
    if artifact is not None and stage == "knowledge":
        edition = content.get(artifact.pin, EditionDraft)
    if artifact is not None and stage == "plan" and draft is None:
        draft = content.get(artifact.pin, PlanDraft)
    body = state.get("draft_body") or {}
    reviewer = state.get("reviewer_result")
    review = state.get("interrupt_payload")
    decision = state.get("decision")
    result = {
        "temporal": temporal, "phoenix": phoenix,
        "reviewer": wire(reviewer) if reviewer else None,
        "decision": str(decision.value if hasattr(decision, "value") else decision) if decision else None,
        "binding_digest": getattr(review, "binding_digest", None),
        "route": str(state.get("day_route") or "").replace("_", " "),
        "failures": [f"{row.node}: {row.route.value}" for row in state.get("failures", ())],
        "gaps": [
            (gap.resume_condition if gap.discriminator == "conditional_research" else gap.knowledge_request)
            for gap in (*state.get("gaps", ()), *(draft.research if draft else ()))
            if gap.status != "resolved"
        ],
        "scores": [], "facts": {}, "opportunities": [], "plans": [],
        "parent": None,
        "has_edition": edition is not None,
    }
    if stage == "knowledge":
        result["gaps"].extend(gap for batch in state.get("intake", ()) if batch.coverage.status == "unavailable"
                              for gap in batch.coverage.missing)
    if edition:
        result["desk_suggestions"] = sum(len(desk.proposals) for desk in state.get("desk_results", ()))
        result["parent"] = edition.parent.sha256 if edition.parent else None
        index = locate_sources(state.get("intake", ()))
        if edition.update_record:
            desk_by_slot = {slot.slot: slot.desk for slot in TRUTH_CATALOGUE.slots}
            update = content.get(edition.update_record, UpdateRecord)
            changes = sorted(update.changes, key=lambda row: (row.after.slot, row.fact_id))
            desks = defaultdict(list)
            for change in changes:
                fact = change.after
                desk = desk_by_slot.get(fact.slot, "spe")
                sources = {link for ref in (fact.source_pin, *change.inputs) for link in index.get(ref, ())}
                before = change.before.value if change.before else None
                after = fact.value
                if is_truth(fact):
                    before = before.get("statement") if before else None
                    after = after.get("statement") or f"Withdrawal of {after['retract']}"
                desks[desk].append({
                    "slot": fact.slot, "before": before,
                    "after": after, "new": change.before is None, "status": fact.status,
                    "date": fact.as_of.date().isoformat(), "sources": sorted(sources),
                    "provenance": fact.provenance,
                })
            result["facts"] = dict(desks)
        result["gaps"].extend(f"{q.slot}: {q.text}" for q in edition.questions if q.status == "open")
        result["scores"] = [wire(row) for row in score_artifact("report", edition.wire())]
    if body:
        if body.get("candidate_decisions"):
            result["candidate_decisions"] = body["candidate_decisions"]
        if body.get("scout_notes"):
            result["scout_notes"] = body["scout_notes"]
        result["opportunities"] = [wire(row) for row in state.get("cases", ())]
        covered = {row["idea_id"] for row in result["opportunities"]}
        result["opportunities"].extend(
            {"idea_id": candidate["idea"]["id"], "route": body.get("routes", {}).get(candidate["idea"]["id"])}
            for candidate in body.get("candidates", ()) if candidate["idea"]["id"] not in covered
        )
        if body.get("proposed_terms"):
            from .item_review import describe_proposal
            for row in result["opportunities"]:
                key = row["idea_id"]
                if key in body["proposed_terms"]:
                    row["proposal"] = describe_proposal(body["proposed_terms"][key], body["routes"][key], body["supported_facts"])
        result["scores"] = [wire(row) for row in score_artifact("opportunities", body)]
        if not result["opportunities"]:
            result["opportunity_result"] = "no_candidates"
    if stage == "plan" and decision and state.get("receipt_envelope"):
        from .item_review import REVIEW_PIN, ItemReview, plan_items
        from .review_authority import SignedReviewReceipt

        receipt = SignedReviewReceipt.model_validate_json(state["receipt_envelope"]).receipt
        if receipt.candidate and receipt.candidate.id == REVIEW_PIN:
            ballot = content.get(receipt.candidate, ItemReview)
            items = plan_items(content.get(receipt.subject, PlanDraft))
            result["plan_choices"] = [
                {"item_id": ident, "item": items[ident].slot, "selected": choice.selected, "note": choice.comment,
                 "test": items[ident].description.splitlines()[0] if ident.startswith("research:") else ""}
                for ident, choice in ballot.choices.items()
            ]
    if draft:
        result["plans"] = [wire(row) for row in draft.ideas]
        result["scores"] = [wire(row) for row in score_artifact("plan", wire(draft))]
    if (stage == "plan" and draft) or (stage == "opportunity" and body):
        gaps = draft.research if stage == "plan" else state.get("gaps", ())
        tests = [gap for gap in gaps if gap.discriminator == "conditional_research"]
        if tests:
            result["research"] = [wire(gap) for gap in tests]
            result["research_sources"] = {gap.pin.sha256 if gap.supporting_lead_ids else gap.research_lead_id:
                                          reviewed_source(content, gap) for gap in tests}
            if stage == "plan":
                result["research_goal"] = draft.goal_id
    return result


def display(value):
    if value is None:
        return "Not recorded"
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def plan_design_lines(design):
    if not design:
        return []
    lines = [
        f"Proposed test owner — {design['test_owner']}",
        f"Inputs and prerequisites — {design['test_resources']}",
        f"Demand depends on — {design['demand_path']} ({design['integration'].replace('_', ' ')})",
        f"Costs, risks and unconfirmed support — {design['cost_and_risk']}",
        f"Checkpoint — {design['checkpoint']}",
    ]
    if mission := design.get("mission_proposal"):
        reward = mission["reward_kind"].replace("_", " ")
        if name := mission.get("instrument_name"):
            reward += f", {name}"
        lines.extend([
            f"Proposed human mission — {mission['contributor_role']}: {mission['contribution']}",
            f"Completion evidence — {mission['completion_evidence']}",
            f"Proposed reviewer — {mission['reviewer_role']}",
            f"Proposed reward ({reward}) — {mission['reward_proposal']}",
        ])
        if mission["reward_kind"] == "venture_participation":
            lines.append(f"Proposed venture and governing terms to verify — {mission['venture']}, {mission['governing_terms']}")
        lines.append("An authorized commitment, earned entitlement and actual issuance each require separate evidence.")
    return lines


def validation_plan_lines(test):
    lines = [
        f"Hypothesis — {test['requested_scope']}", f"Private no-spend test — {test['knowledge_request']}",
        f"Evidence needed — {test['resume_condition']}",
    ]
    lines.extend(plan_design_lines(test.get("design")))
    if not test.get("design"):
        lines.append("Research desk — " + ", ".join(test["assigned_desks"]))
    lines.extend([f"Review by — {test['expires'][:10]}", f"Stop rule — {test['revisit_trigger']}",
                  "This plan authorizes no outreach, spending, publication, assignment or execution."])
    return lines


def replace_file(path: Path, text: str):
    """Install complete bytes or leave the previous version intact."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        staging = Path(file.name)
        try:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class RunReports:
    def __init__(self, path: Path):
        self.path = path
        self.preview_config: Path | None = None

    def write(self, run_key: str, workflow_id: str, stage: str, phase: str, snapshot: dict):
        directory = self.path / digest(run_key)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        snapshots = directory / "stages.json"
        with (directory / ".lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            stages = json.loads(snapshots.read_text()) if snapshots.exists() else {}
            previous = stages.get(stage)
            if not (phase == "awaiting_review" and previous
                    and previous["phase"] in ("completed", "failed", "cancelled")):
                stages[stage] = {"phase": phase, **snapshot}
            sections = sections_for(stages, preview_config=self.preview_config)
            replace_file(directory / "report.html", render(workflow_id, sections, html=True))
            replace_file(directory / "report.md", render(workflow_id, sections, html=False))
            replace_file(snapshots, json.dumps(stages, ensure_ascii=False, sort_keys=True))
        return directory


def ordered_stages(stages):
    return [(stage, stages[stage]) for stage in ("knowledge", "opportunity", "plan") if stage in stages]


def yt_budget_lines(content, funding_pin, at=None):
    from .yt_funding import WalletFunding

    funding = content.get(funding_pin, WalletFunding)
    observed = funding.as_of.strftime("%Y-%m-%d %H:%M UTC")
    if funding.basis != "matured_net_interest":
        return [f"The observation from {observed} valued open YTs. It did not measure matured payouts."]
    if funding.budget_usd is None:
        lines = [f"The check at {observed} was incomplete. The total available from matured YTs is unknown."]
        if funding.verified_matured_usd is not None:
            lines.append(f"Verified portion of matured payouts: ${funding.verified_matured_usd:,.2f}.")
    elif funding.planning_cap(at or funding.as_of) is None:
        lines = [(f"The wallet had ${funding.budget_usd:,.2f} in claimable matured payouts at {observed}. "
                  "This observation expired before planning. A fresh check is needed to set the budget.")]
    else:
        lines = [f"Available to claim at {observed}: ${funding.budget_usd:,.2f} from matured YTs."]
    if scenario := funding.early_claim:
        if scenario.accrued_open_usd is not None:
            lines.append(f"Optional early claim on open YTs: ${scenario.accrued_open_usd:,.2f} "
                         "earned so far, before transaction costs. You retain the YTs.")
        if scenario.single_transaction_verified:
            lines.append("A read-only simulation verified one transaction for the open positions. "
                         "The claim pays tokens. Dollar figures show their estimated value.")
        elif scenario.status != "no_open_positions":
            lines.append("One transaction covering all open positions could not be verified.")
        if scenario.fee_usd is not None and scenario.accrued_open_usd is not None:
            net = scenario.accrued_open_usd - scenario.fee_usd
            lines.append(f"Estimated transaction cost: ${scenario.fee_usd:,.2f}. Estimated net: ${net:,.2f}.")
        if scenario.remaining_to_maturity_usd is not None:
            lines.append(f"Taking the early claim would leave an estimated ${scenario.remaining_to_maturity_usd:,.2f} "
                         "in additional earnings through the current maturities.")
        lines.append(scenario.basis)
    assumptions = []
    for position in sorted(funding.positions, key=lambda p: (p.maturity, p.chain, p.symbol)):
        maturity = position.maturity.strftime("%Y-%m-%d")
        row = f"{position.symbol} ({position.chain})"
        if position.maturity <= funding.as_of:
            due = position.matured_proceeds_usd
            row += f" · matured {maturity}."
            row += " Payout unknown." if due is None else f" Still claimable: ${due:,.2f}."
        else:
            expected = position.expected_maturity_usd
            row += f" · matures {maturity}."
            row += " Payout estimate unavailable." if expected is None else f" Estimated payout then: ${expected:,.2f}."
            if position.remaining_yield_usd is not None:
                row += f" After an early claim, estimated additional earnings by that date: ${position.remaining_yield_usd:,.2f}."
            if position.replacement_estimate_usd is not None:
                term = "listed next term" if position.replacement_kind == "listed" else "modeled next term"
                row += f" If the principal is reinvested, the {term} could pay ${position.replacement_estimate_usd:,.2f}"
                row += f" at its maturity on {position.replacement_maturity:%Y-%m-%d}." if position.replacement_maturity else "."
            else:
                row += " Next-term payout estimate unavailable."
            if position.replacement_basis not in assumptions:
                assumptions.append(position.replacement_basis)
        lines.append(row)
    lines.extend(assumptions)
    lines.extend(funding.issues)
    lines.append(funding.coverage)
    return lines


def sections_for(stages, *, preview_config=None):
    sections = []
    edition = stages.get("knowledge", {})
    delta = edition.get("facts", {})
    new = sum(row["new"] for rows in delta.values() for row in rows)
    changed = sum(not row["new"] for rows in delta.values() for row in rows)
    summary = []
    if edition.get("has_edition"):
        summary.append(f"{new} new and {changed} changed facts.")
        parent = edition.get("parent")
        summary.append(f"Compared with parent edition {parent}." if parent else "No parent edition was supplied.")
    elif edition:
        summary.append(f"No draft edition. Route: {edition['route'] or 'not recorded'}.")
    else:
        summary.append("This run did not produce an edition.")
    summary.extend(f"{label(stage)}: {row['phase'].replace('_', ' ')}." for stage, row in ordered_stages(stages))
    sections.append(("What changed", summary, []))

    funding = stages.get("opportunity", {}).get("yt_funding") or stages.get("plan", {}).get("yt_funding")
    if funding:
        sections.append(("YT planning budget", funding, []))

    decisions = []
    evidence = []
    for stage, row in ordered_stages(stages):
        name = label(stage)
        if row["binding_digest"] and row["phase"] == "awaiting_review":
            decisions.append(f"{name}: approve, reject or request a change. Use the signed review channel.")
            if stage in ("knowledge", "opportunity", "plan"):
                decisions.append("Run scripts/review.sh items. Choose Yes or No for each item you want to decide. "
                                 "Leave other items pending. Comments are optional.")
            if stage == "knowledge" and preview_config:
                command = shlex.join(["scripts/review.sh", "preview", "--config", str(preview_config)])
                count = row.get("desk_suggestions", 0)
                intro = (f"Review {count} desk suggestion{'s' if count != 1 else ''} separately. " if count else "")
                decisions.append(intro + "Open the private world notebook and source decisions. "
                                 f"From the runtime checkout, run {command} and open the local link it prints. "
                                 "You can edit your choices and comments there. After this Knowledge review closes, "
                                 "each suggestion you want to keep needs separate operator approval for a later edition.")
            decisions.append(f"Decision reference: {row['binding_digest']}")
        elif row["decision"]:
            decisions.append(f"{name}: {row['decision']} recorded.")
            for choice in row.get("plan_choices", []):
                status = {True: "Selected", False: "Declined", None: "Pending"}[choice["selected"]]
                title = " · ".join(filter(None, (choice["item"], choice["test"])))
                decisions.append(f"{status} · {title}" + (f" · {choice['note']}" if choice["note"] else ""))
        for target, link_label in (("phoenix", "Phoenix trace"), ("temporal", "Temporal timeline")):
            url = safe_url(row[target])
            evidence.append((f"{name}: {link_label}", url))
    sections.append(("Owner’s decision", decisions or ["No signed decision is requested at this point."], []))

    truth_stage = edition or next((row for _, row in reversed(ordered_stages(stages)) if "truths" in row), {})
    if truths := truth_stage.get("truths"):
        items = []
        for truth in truths:
            origin = f"Approved proposal {truth['proposal']}" if "proposal" in truth else "Owner truth"
            if truth.get("basis") == "owner_premise":
                origin = "Signed owner premise"
            items.append(f"{origin} · {truth['view']} · {truth['statement']} · Author: {truth['author']} "
                         f"· Date: {truth['as_of']} · Expires: {truth.get('expires_at', 'no expiry')}"
                         + (f" · Source: {truth['source']}" if truth.get("source") else ""))
        sections.append(("Current truths", items, []))
    earlier = {}
    applied, unused = [], []
    for stage, row in ordered_stages(stages):
        for item in row.get("feedback", ()):
            if item.get("kind") == "item":
                action = {True: "Approved", False: "Left out", None: "Pending"}[item["selected"]]
                earlier[item["run"], item["item_id"]] = (
                    f"{item['slot']} · {action} · {item['note']} · Source: {item['source']}"
                )
                continue
            if item.get("kind") == "proposed":
                continue
            if row.get("used_feedback"):
                applied.append(f"{label(stage)} used {item['from']} score {display(item['score'])} from "
                               f"{item['stage']} run {item['run']}. {item['note'] or ''}")
            else:
                unused.append(f"{label(stage)} received the evaluation for {item['run']} and made no agent call.")
    if earlier:
        sections.append(("Your earlier comments", list(earlier.values()), []))
    if applied:
        sections.append(("Feedback applied", applied, []))
    if unused:
        sections.append(("Feedback received", unused, []))

    if edition:
        for key, name in DESKS.items():
            items = []
            for row in delta.get(key, ()):
                description = f"{row['slot']} · {row['date']} · {row['status']}"
                if not row["new"]:
                    description += f" · Before: {display(row['before'])}"
                description += f" · {'New' if row['new'] else 'Now'}: {display(row['after'])}"
                if not row["sources"]:
                    description += f" · {row['provenance'].replace('_', ' ')}; no source link recorded"
                items.append((description, [(f"Source · {date}", url) for url, date in row["sources"]]))
            sections.append((name, items or ["No new or changed facts recorded."], []))

    gaps, verdict, opportunities, plans, scores = [], [], [], [], []
    test_sections = []
    plan_tests = {test["pin"]["sha256"] for test in stages.get("plan", {}).get("research", ())}
    for stage, row in ordered_stages(stages):
        name = label(stage)
        gaps.extend(f"{name}: {item}" for item in {*row["gaps"], *row["failures"]})
        if reviewer := row["reviewer"]:
            verdict.append(f"{name}: {reviewer['outcome']}")
            verdict.extend(f"{finding['severity']}: {finding['detail']}" for finding in reviewer["findings"])
        tests = row.get("research", ())
        test_candidates = {test["candidate"]["id"] for test in tests}
        for test in tests:
            if stage == "opportunity" and test["pin"]["sha256"] in plan_tests:
                continue
            source = row.get("research_sources", {}).get(test["pin"]["sha256"] if test.get("supporting_lead_ids")
                                                      else test["research_lead_id"]) or ""
            links = [(f"Read source at {urlsplit(url).hostname}", url)
                     for token in source.split() if (url := safe_url(token))]
            citation = " ".join(token for token in source.split() if "://" not in token)
            details = [f"Hypothesis — {test['requested_scope']}",
                       f"Evidence needed — {test['resume_condition']}", f"No-spend test — {test['knowledge_request']}",
                       f"Stop rule — {test['revisit_trigger']}"]
            if stage == "plan":
                details = validation_plan_lines(test)
            if citation or not links:
                details.append(f"Source — {citation or 'Unavailable in the selected Knowledge record.'}")
            test_sections.append((f"{stage.title()} research test", details, links))
        if stage == "opportunity":
            from .item_review import describe_decision, describe_design
            for decision in row.get("candidate_decisions", ()):
                entry = [describe_decision(decision)]
                candidate = decision.get("candidate") or {}
                if design := candidate.get("design"):
                    entry.extend(describe_design(design).splitlines())
                if test := candidate.get("research_test"):
                    entry.append("Smallest test — " + test["free_test"])
                    entry.append("Stop or revise — " + test["stop_rule"])
                test_sections.append(("Candidate review", entry, []))
            opportunities.extend(f"{note['role']} — {note['reason']}" for note in row.get("scout_notes", ()))
        for case in row["opportunities"]:
            if case["idea_id"] in test_candidates:
                continue
            if case.get("proposal"):
                opportunities.append(case["proposal"])
                continue
            cost = money(case.get("cost"), case.get("currency"))
            opportunities.append(
                f"{case['idea_id']} · {case.get('route') or 'not decided'} · Cost: {cost}"
                f" · Owner: {display(case.get('owner'))}"
            )
        if stage == "opportunity" and tests:
            count = len(tests)
            opportunities.append(f"This draft proposes {count} research {'test' if count == 1 else 'tests'}.")
            opportunities.append("Spending authorized by these tests — None.")
        if stage == "plan" and tests:
            if not row["plans"]:
                plans.append("Research-only plan. Spending authorized — None.")
            if goal := row.get("research_goal"):
                plans.append(f"Recorded growth goal — {goal}")
        if row["plans"]:
            plans.append("Approval records this private plan. Outreach, spending, publication and execution require separate authority.")
        for idea in row["plans"]:
            plans.append(f"{idea['idea']['id']} · Cost: {money(idea['cost'], idea['currency'])}"
                         f" · Planning ceiling: {money(idea['budget'], idea['currency'])}"
                         f" · Owner: {idea['owner']} · Stop: {idea['stop_rule']}")
            plans.extend(f"{action['action']} · {action['measure']} {action['target']} · due {action['due_at'][:10]}"
                         for action in idea["actions"])
            plans.extend(plan_design_lines(idea.get("design")))
        scores.extend(f"{name} · {score['criterion'].replace('_', ' ')}: {score['result']}"
                      for score in row["scores"])
    sections.insert(0, ("At a glance", at_a_glance(stages, delta, new, changed), []))
    sections.extend([
        ("Open gaps", sorted(gaps) or ["No open gaps recorded."], []),
        ("Reviewer verdict", verdict or ["No reviewer verdict recorded."], []),
        ("Opportunities", opportunities or [("This Opportunity draft contains no candidates."
                                            if stages.get("opportunity", {}).get("opportunity_result") == "no_candidates"
                                            else "No opportunities recorded.")], []),
        ("Plans", plans or [("Plan is waiting for the Opportunity decision."
                             if stages.get("opportunity", {}).get("research") and "plan" not in stages
                             and stages["opportunity"]["phase"] == "awaiting_review"
                             else "No plans recorded.")], []),
        *test_sections,
        ("Scores", scores or ["No scores recorded."], []),
        ("Trace and timeline", [], evidence),
    ])
    return sections


SOURCE_NAMES = {"forum": "Livepeer forum", "forum-demand": "Forum, demand thread", "forum-yield": "Forum, yield thread",
                "forum-survey": "Forum, survey thread", "docs": "Livepeer docs", "releases": "go-livepeer release",
                "chain": "Arbitrum chain"}


def short(value, limit=150):
    text = str(display(value))
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", text)  # markdown links -> their text
    text = re.sub(r"\[![A-Z]+\]|[*>#`]|^- ", " ", text)
    text = re.sub(r"^([a-z-]+) reported:\s*", lambda m: SOURCE_NAMES.get(m.group(1), m.group(1)) + ": ", text.strip())
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def at_a_glance(stages, delta, new, changed):
    """A plain-language summary so the owner can decide in one read."""
    lines = []
    plan = stages.get("plan", {})
    if plan.get("research") and not plan["plans"]:
        count = len(plan["research"])
        lines.append(f"The Plan contains {count} no-spend research {'test' if count == 1 else 'tests'}.")
    for stage, row in ordered_stages(stages):
        name = label(stage)
        if row["binding_digest"] and row["phase"] == "awaiting_review" and stage in ("knowledge", "opportunity", "plan"):
            lines.append(f"{name} is ready for review. Only the items you mark Yes and sign can move on.")
    if stages.get("knowledge", {}).get("has_edition"):
        lines.append(f"Fact book: {new} new and {changed} changed facts in this draft.")
        for key, desk in DESKS.items():
            for row in delta.get(key, ()):
                when = row["sources"][0][1] if row["sources"] else row["date"]
                lines.append(f"  {desk} · {short(row['after'])} (fetched {when})")
    for stage, row in ordered_stages(stages):
        name = label(stage)
        if reviewer := row["reviewer"]:
            counts = {}
            for finding in reviewer["findings"]:
                counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
            meaning = {"escalate": "needs your judgment", "approve": "looks good",
                       "reject": "recommends rejecting"}.get(reviewer["outcome"], reviewer["outcome"])
            detail = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no findings"
            lines.append(f"Reviewer agent on {name}: {meaning} ({detail}). Blocking notes are advice; you decide.")
        results = [score["result"] for score in row["scores"]]
        if results:
            passed, failed = results.count("pass"), results.count("fail")
            unknown = len(results) - passed - failed
            text = f"Automatic checks on {name}: {passed} passed, {failed} failed, {unknown} not checked"
            if unknown:
                text += " (not checked = this run had nothing to check them against, e.g. no SPE goals set yet)"
            lines.append(text + ".")
        for item in row.get("feedback", ()):
            if row.get("used_feedback") and item.get("from") == "human":
                lines.append(f"Your last evaluation was used: score {display(item['score'])}. {item['note'] or ''}".strip())
    return lines or ["Nothing to summarise for this run yet."]


def label(stage):
    return {"knowledge": "Edition", "opportunity": "Opportunities", "plan": "Plan"}.get(stage, stage)


def money(amount, currency):
    return f"{amount} {currency}" if amount is not None and currency else "Not recorded"


def markdown_text(value):
    # Escape arbitrary model and source text, including link/image delimiters and raw HTML.
    line = " ".join(str(value).split())
    return re.sub(r"""([\\~*_{}\[\]()!|#>])""", r"\\\1", escape(line, quote=False))


def render(workflow_id, sections, *, html):
    if html:
        result = [
            '<!doctype html><html lang="en"><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>SPE run report</title><style>{CSS}</style><article>",
            f"<header><h1>SPE run report</h1><p>{escape(workflow_id)}</p></header>",
        ]
    else:
        result = ["# SPE run report", "", markdown_text(workflow_id), ""]
    for title, items, links in sections:
        if html:
            style = ' class="decision"' if title in ("At a glance", "Owner’s decision") else ""
            result.append(f"<section{style}><h2>{escape(title)}</h2><ul>")
        else:
            result.extend([f"## {title}", ""])
        for item in items:
            text, citations = item if isinstance(item, tuple) else (item, ())
            listing = [format_link(name, url, html=html) for name, url in citations]
            if html:
                note = f'<p class="evidence">{" · ".join(listing)}</p>' if listing else ""
                result.append(f"<li>{escape(text)}{note}</li>")
            else:
                result.append(f"- {markdown_text(text)}" + (" · " + " · ".join(listing) if listing else ""))
        for name, url in links:
            entry = format_link(name, url, html=html)
            result.append(f"<li>{entry}</li>" if html else f"- {entry}")
        result.extend(["</ul></section>"] if html else [""])
    return "\n".join([*result, "</article></html>" if html else ""])


def format_link(name, url, *, html):
    if url is None:
        name += " not available"
        return escape(name) if html else markdown_text(name)
    if html:
        return f'<a href="{escape(url, quote=True)}">{escape(name)}</a>'
    return f"[{markdown_text(name)}](<{url}>)"


def temporal_link(base, namespace, workflow_id, run_id):
    return f"{base.rstrip('/')}/namespaces/{quote(namespace, safe='')}/workflows/" \
           f"{quote(workflow_id, safe='')}/{quote(run_id, safe='')}/history" if base else None


def phoenix_link(base, trace_id):
    if not base or not trace_id:
        return None
    return f"{base.rstrip('/')}/traces/{trace_id:032x}"
