"""Review the items in one waiting local workflow and submit one signed decision."""

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
import shlex
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import TemporalError

from ..contracts import digest
from .factbook_form import FormHandler, FormServer, fields, page
from .interfaces import PlanDraft
from .item_review import (
    REVIEW_PIN,
    Choice,
    ItemReview,
    ResearchPacket,
    ResearchRow,
    check_proposed_selection,
    review_items,
    review_subject,
    selection,
)
from .knowledge_admission import DiscoveryEvidence
from .live_review import sign_review, unsigned_review
from .native_state import decode
from .native_workflow import SPEWorkflow
from .qualified_worker import Runtime, deliver_review, private_dir, write_immutable
from .receipt_verifier import HUMAN_TO_RECEIPT
from .research_notebook import Notebook
from .review_authority import SignedReviewReceipt
from .run_report import plan_design_lines, replace_file, temporal_link, validation_plan_lines, yt_budget_lines
from .truth_loop import checked_note, scope_of

MACOS_OPEN = "/usr/bin/open" if sys.platform == "darwin" else None
LOCAL_SIGNER = Path(__file__).resolve().parents[3] / "scripts/sign_local.sh"
CHOICES = {"pending": None, "yes": True, "no": False}
COUNT_SCRIPT = """const form = document.querySelector('#research-count').form;
const choices = form.querySelectorAll('[data-desk-choice]');
function updateCount() {
    form.querySelector('#research-count').value = [...choices].filter(c => c.value === 'yes').length;
}
for (const button of form.querySelectorAll('[data-select-proposals]')) {
    button.hidden = false;
    button.addEventListener('click', () => {
        for (const choice of button.closest('section').querySelectorAll('[data-desk-choice]')) {
            choice.value = button.dataset.selectProposals;
        }
        updateCount();
    });
}
form.addEventListener('change', updateCount);
window.addEventListener('pageshow', updateCount);"""


def require_artifact_signer(config):
    if not config.review_signer or config.review_signer.sign_with != (str(LOCAL_SIGNER),):
        raise ValueError("Artifact decisions require this runtime's configured local software signer.")


async def confirm_result(handle, stage, receipt_id, output, decision=None):
    # Completed stages release their worker. Temporal retains their return value.
    try:
        values = decode(await asyncio.wait_for(handle.result(follow_runs=False), timeout=15))
    except TimeoutError:
        waiting = await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=3))
        if waiting:
            raise ValueError("The stage still needs a decision. Reopen its current review.") from None
        raise ValueError("The signed receipt is saved. Acceptance is pending. Check the report.") from None
    if stage == "knowledge":
        record = values.get("edition_decision")
        if record and record.receipt_id == receipt_id:
            if decision == "reject" and record.decision == "reject" and record.approved_digest is None:
                return
            if (output and record.artifact.pin == output
                    and record.approved_digest == output.sha256 and record.artifact.review):
                return
    elif values.get("receipt_id") == receipt_id:
        if decision == "reject":
            if values.get("decision") == "reject" and values.get("approved_digest") is None:
                return
        elif stage == "plan":
            row = values.get("owner_plan")
            if (decision in ("approve", "change") and values.get("decision") == decision and output and row
                    and values.get("approved_digest") == row.payload_sha256 == output.sha256):
                return
        elif values.get("committed_digest") == output.sha256:
            return
    raise ValueError("The completed stage did not accept this signed output.")


class PendingReview:
    def __init__(self, config, runtime, pending, issuer, key_id, command, *, artifact_click=False):
        self.config, self.runtime = config, runtime
        if self.runtime.config.server.auth != "local-dev":
            raise ValueError("Item review needs the local Temporal server.")
        self.pending, self.issuer, self.key_id, self.command = pending, issuer, key_id, command
        self.admission = self.runtime.admissions[pending["admission"]]
        if self.runtime.workflow_id(self.admission) != pending["workflow"]:
            raise ValueError("The waiting workflow differs from this admission.")
        self.done = False
        self.artifact_click = artifact_click
        self.research = None
        self.review_scope = scope_of(self.runtime.config.server.namespace, self.admission.context)
        self.draft_path = self.runtime.state / "claim-review-draft.json"
        self.draft_fields = {}
        self.draft_notice = ""

    async def handle(self):
        client = await self.runtime.config.server.connect()
        return client.get_workflow_handle(self.pending["workflow"], run_id=self.pending["run"])

    async def load(self):
        handle = await self.handle()
        gate = await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=5))
        if (not gate or gate.channel != "human_approval"
                or gate.payload["binding"] != self.pending["binding"]):
            raise ValueError("This stage is no longer waiting for this decision.")
        self.state = decode(await handle.query(SPEWorkflow.state, rpc_timeout=timedelta(seconds=5)))
        self.subject = review_subject(self.admission, self.state)
        if (self.subject.model_dump() != self.pending["subject"]
                or self.subject.sha256 != gate.payload["binding"]["artifact_digest"]):
            raise ValueError("The waiting draft differs from the report.")
        self.gate = gate
        self.items = review_items(self.runtime.content, self.admission, self.state)
        if self.artifact_click and self.admission.kind == "plan":
            self.plan = self.runtime.content.get(self.subject, PlanDraft)
        return self

    def load_draft(self, path):
        from .claim_preview import suggestions

        choices, unmatched = suggestions(path, self.items, scope=self.review_scope)
        for n, ident in enumerate(self.items):
            if ident in choices:
                row = choices[ident]
                self.draft_fields[f"keep-{n}"] = {True: "yes", False: "no", None: "pending"}[row.selected]
                self.draft_fields[f"note-{n}"] = row.comment
        if self.artifact_click:
            self.draft_notice = (f"Loaded saved choices or feedback for {len(choices)} matching facts. "
                                 "You can edit them here.")
        else:
            self.draft_notice = (f"Unsigned draft: {len(choices)} matching choices or notes, "
                                 f"{unmatched} unmatched. Review and edit before signing.")

    def refresh_research(self):
        from .research_choices_summary import formal_desk_choices

        self.research = formal_desk_choices(self.runtime.state, scope=self.review_scope, cycle=self.admission.cycle_id,
                                            draft_path=self.draft_path, pinned_items=self.items.values())
        self.draft_fields.clear()
        self.draft_notice = ""
        if self.draft_path.is_file():
            self.load_draft(self.draft_path)

    async def submit(self, choices, research=None):
        content = self.runtime.content
        ballot = ItemReview(subject=self.subject, choices=choices, research=research)
        decision, output, _, _ = selection(content, self.admission, self.state, ballot)
        candidate = content.put(REVIEW_PIN, ballot)
        await self.record(decision, candidate, output)
        if self.artifact_click and self.admission.kind == "plan":
            return "Final Plan review complete. You selected " + choice_count(ballot.choices.values(), "plan item") + "."
        if self.artifact_click and self.admission.kind == "knowledge":
            sentences = []
            if ballot.research:
                # read_research binds a headline only to a new world source.
                sources = [row for row in ballot.research.rows if row.headline is not None]
                proposals = [row for row in ballot.research.rows if row.headline is None]
                proposal_noun = "earlier desk proposal" if sources else "desk proposal"
                groups = [choice_count(rows, noun) for rows, noun in
                          ((sources, "new world source"), (proposals, proposal_noun)) if rows]
                sentences.append("For Opportunity, you selected " + " and ".join(groups) + ".")
            if ballot.choices:
                sentences.append("You accepted " + choice_count(ballot.choices.values(), "source fact") + ".")
            return " ".join(sentences) or "Knowledge review complete."
        kept = sum(c.selected is True for c in choices.values())
        pending = sum(c.selected is None for c in choices.values())
        message = f"Recorded {decision}. Kept {kept} of {len(choices)} items. {pending} pending."
        if self.research is not None:
            carried = sum(row.selected is True for row in research.rows) if research else 0
            noun = "research items" if self.research.articles is not None else "desk proposals"
            message += f" Selected {carried} of {len(self.research.rows)} {noun} for Opportunity."
        return message

    async def record(self, decision, candidate, output, *, verified_envelope=None):
        if candidate is None and decision == "approve" and self.admission.kind == "opportunity":
            check_proposed_selection(self.admission, self.state["draft_body"], self.items)
        directory = private_dir(self.runtime.state / "item-reviews")
        name = digest([self.pending["run"], self.gate.token, self.subject.sha256])
        path = directory / (name + ".json")
        handle = await self.handle()
        with (directory / (name + ".lock")).open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another submission is in progress for this stage.") from None
            closed = (await handle.describe()).status != WorkflowExecutionStatus.RUNNING
            gate = None if closed else await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=5))
            if path.exists():
                signed = SignedReviewReceipt.model_validate_json(path.read_bytes())
                if (signed.receipt.candidate != candidate or signed.receipt.decision != HUMAN_TO_RECEIPT[decision]
                        or signed.receipt.approved_output != output):
                    raise ValueError("A different selection was already signed for this review. Check the report.")
            else:
                if gate != self.gate:
                    raise ValueError("This review has closed. Open the current report.")
                signed = verified_envelope
                if signed is None:
                    unsigned, verifier = unsigned_review(
                        self.config, self.pending, self.issuer, self.key_id, decision,
                        candidate=candidate, approved_output=output,
                    )
                    print(f"Decision {decision} · {self.admission.kind} · {self.pending['run']}\n"
                          f"Draft {self.subject.sha256}\n"
                          f"Item selection {candidate.sha256 if candidate else 'whole stage'}\n"
                          f"Approved output {output.sha256 if output else 'none'}", file=sys.stderr, flush=True)
                    signed = sign_review(unsigned, verifier, self.command)
                write_immutable(path, signed.model_dump_json(by_alias=True).encode())
            if gate == self.gate:
                await deliver_review(handle, gate, decision, signed.model_dump_json(by_alias=True))
            await confirm_result(handle, self.admission.kind, signed.receipt_id, output, decision)
            self.done = True


def choice_count(rows, noun):
    votes = [row.selected for row in rows]
    count = f"{votes.count(True)} of {len(votes)} {noun}{'s' if len(votes) != 1 else ''}"
    details = []
    if declined := votes.count(False):
        details.append(f"{declined} declined")
    if pending := votes.count(None):
        details.append(f"{pending} pending")
    return count + (f" ({', '.join(details)})" if details else "")


def claim_text(book, item):
    if book.admission.kind == "knowledge":
        text = item.description.removesuffix(" (supported)")
        status = " (marked supported by this draft)" if text != item.description else ""
        return f"Proposed claim: {text}{status}"
    return item.description


def plan_details(draft):
    parts = []
    for idea in draft.ideas:
        parts.append(f"<h2>{escape(idea.idea.id)}</h2><p>Goal: {escape(idea.goal_id)} · "
                     f"Cost: {idea.cost} {escape(idea.currency)} · Planning ceiling: {idea.budget} {escape(idea.currency)} "
                     f"· Owner: {escape(idea.owner)}<br>"
                     f"Stop: {escape(idea.stop_rule)}</p><ol>")
        for action in idea.actions:
            evidence = ", ".join(ref.id for ref in action.evidence_refs)
            parts.append(f"<li>{escape(action.action)} · {escape(action.measure)}: {action.target} "
                         f"· due {escape(action.due_at.isoformat())}<br>Evidence: {escape(evidence)}</li>")
        parts.append("</ol>")
        if idea.design:
            parts.extend(f"<p>{escape(line)}</p>" for line in plan_design_lines(idea.design.model_dump(mode="json")))
    for gap in draft.research:
        if gap.discriminator == "conditional_research":
            parts.append(f"<h2>Validation plan · {escape(gap.candidate.id)}</h2>")
            parts.extend(f"<p>{escape(line)}</p>" for line in validation_plan_lines(gap.model_dump(mode="json")))
    parts.append("<details><summary>Full plan</summary><pre>"
                 f"{escape(draft.model_dump_json(by_alias=True, indent=2))}</pre></details>")
    return "".join(parts)


def decision_controls(value, choice_name, note_name, comment, *, desk=False):
    options = "".join(f'<option value="{v}"{" selected" if v == value else ""}>{label}</option>'
                      for v, label in (("pending", "Pending"), ("yes", "Yes · accept"), ("no", "No · decline")))
    attribute = " data-desk-choice" if desk else ""
    return (f'<label>Decision<select name="{choice_name}"{attribute}>{options}</select></label>'
            f'<label>Feedback (optional)<textarea name="{note_name}" maxlength="4000">'
            f'{escape(comment)}</textarea></label>')


def feedback_targets(book):
    """Bind each comment to its reviewed row. Only the desk label travels with shared text."""
    topics = {"spe": "SPE desk", "livepeer": "Livepeer desk", "world_technology": "World technology desk",
              "market_competitor": "Market competitor desk"}
    prefix = ["review-feedback", book.admission.cycle_id, book.subject.sha256]
    targets = {f"note-{n}": (digest([*prefix, "fact", ident]), "Source fact")
               for n, ident in enumerate(book.items)}
    for row in book.research.rows:
        targets[f"desk-note-{row.id}"] = (digest([*prefix, "desk", row.id]), topics[row.desk])
    return targets


def feedback_buttons(book, notebook):
    buttons = {}
    for name, (key, _) in feedback_targets(book).items():
        saved = notebook.get("source_updates", {}).get(key)
        status = ""
        if saved and saved["share"]:
            status = (f'<details><summary>Shared for future source selection</summary>'
                      f'<p>{escape(saved["text"])}</p></details>')
        buttons[name] = (status + f'<button name="action" value="share/{notebook["revision"]}/{name}">'
                         'Share this comment with future scouts</button>')
    return buttons


def proposal_controls(row, data, buttons):
    choice_name, note_name = f"desk-{row.id}", f"desk-note-{row.id}"
    saved = {True: "yes", False: "no", None: "pending"}[row.selected]
    return (decision_controls(data.get(choice_name, saved), choice_name, note_name,
                              data.get(note_name, row.comment), desk=True) + buttons.get(note_name, ""))


def world_research_section(research, data, buttons):
    from .research_choices_summary import WORLD_DESKS

    parts = ['<section><h2>New world research</h2>',
             ('<p>Choose Yes to send an article and your comment to Opportunity. '
              'These links were added for this review. The workflow pinned its original source facts earlier.</p>')]
    for category in WORLD_DESKS:
        parts.append(f'<h3>{category}</h3>')
        group = [row for row in research.rows if row.id in research.articles
                 and research.articles[row.id].category == category]
        if not group:
            parts.append('<p>No new article in this category for this review.</p>')
        for row in group:
            item = research.articles[row.id]
            parts.append(f'<fieldset><legend><a href="{escape(item.url, quote=True)}" target="_blank" rel="noreferrer">'
                         f'{escape(item.title)}</a></legend><p>{escape(urlsplit(item.url).hostname)} · '
                         f'<time datetime="{item.date}">{item.date}</time></p><p>{escape(item.claim)}</p>'
                         f'<p><strong>Why it matters</strong> · {escape(item.relevance)}</p>'
                         f'<p><strong>Limit</strong> · {escape(item.limitation)}</p>'
                         + proposal_controls(row, data, buttons) + '</fieldset>')
    parts.append('</section>')
    return "".join(parts)


def research_section(research, data, buttons):
    from .claim_preview import citation_html, desk_name

    parts = ['<section><h2>Desk proposals for Opportunity</h2>',
             ('<p>Choose Yes to send a proposal, its source checks, and your feedback to Opportunity as research. '
              'Opportunity receives only the Yes proposals. These choices are separate from the fact book.</p>')]
    earlier = [row for row in research.rows if row.id not in (research.articles or {})]
    if earlier:
        parts.append('<button type="button" data-select-proposals="yes" hidden>Select all proposals</button> '
                     '<button type="button" data-select-proposals="no" hidden>Select none</button>')
    for row in earlier:
        parts.append(f'<fieldset><legend>{escape(desk_name(row.desk))} desk</legend>'
                     f'<p>{escape(row.statement)}</p><p>Source: {citation_html(row.source)}</p>')
        parts.extend(f'<p><strong>Check against source:</strong> {escape(note)}</p>' for note in row.source_check)
        parts.append(proposal_controls(row, data, buttons) + '</fieldset>')
    parts.append('</section>')
    return "".join(parts)


def review_page(book, data=None, error="", notice=""):
    data = book.draft_fields if data is None else data
    stage = book.admission.kind
    target = escape(getattr(book, "submit_path", "submit"), quote=True)
    parts = [f'<form method="post" action="{target}">']
    pinned = f'<input type="hidden" name="draft" value="{book.subject.sha256}">'
    parts.append(pinned)
    if error:
        parts.append(f'<p role="alert">{escape(error)}</p>')
    if notice:
        parts.append(f'<p role="status">{escape(notice)}</p>')
    if stage == "knowledge":
        for batch in getattr(book.admission, "batches", ()):
            if batch.coverage.status == "unavailable":
                parts.extend(f'<p role="status">{escape(gap)}</p>' for gap in batch.coverage.missing)
    buttons = {}
    if book.research is not None:
        parts.append(f'<input type="hidden" name="research-digest" value="{book.research.digest}">')
        try:
            notebook = Notebook(book.runtime.state, book.review_scope).read()
        except (OSError, ValueError):
            sharing = '<p>Feedback sharing is unavailable. You can still review and submit your choices.</p>'
        else:
            buttons = feedback_buttons(book, notebook)
            sharing = ('<p>To teach future scouts what to look for, share a comment beside its item. '
                       'Scouts receive that comment and its desk label or “Source fact.” '
                       'Sharing works with Yes, No or Pending. You can withdraw shared comments in Source updates.</p>')
        if book.research.articles is not None:
            parts.append(world_research_section(book.research, data, buttons))
            parts.append('<details><summary>Earlier Knowledge items</summary>')
        parts.append(sharing)
        parts.append("<h2>Source evidence for the fact book</h2>"
                     "<p>Choose Yes to accept a fact, No to decline it, or Pending to leave it for later.</p>")
    elif stage == "plan":
        parts.append("<p>Choose Yes to include an item in your final private plan, No to decline it, or Pending "
                     "to leave it undecided. You can add feedback to each choice. Only Yes items enter the plan.</p>")
        if book.plan.research:
            parts.append("<p>Approving a research brief records the proposed test for further review. "
                         "Outreach, spending, publishing, assignment and running the test require separate approval.</p>")
    else:
        parts.append("<p>Choose Yes to accept an item, No to decline it, or Pending to review it later. "
                     "Only Yes items pass to the next stage. You can add feedback to any item.</p>")
    if stage == "opportunity":
        from .item_review import describe_decision, describe_design
        body = book.state.get("draft_body") or {}
        if audit := body.get("candidate_decisions"):
            parts.append("<details><summary>All generated candidates and selection reasons</summary>")
            for row in audit:
                parts.append(f"<p><strong>{escape(describe_decision(row))}</strong></p>")
                candidate = row.get("candidate") or {}
                if row["disposition"] != "retained":
                    if design := candidate.get("design"):
                        parts.extend(f"<p>{escape(line)}</p>" for line in describe_design(design).splitlines())
                    if test := candidate.get("research_test"):
                        parts.append(f"<p>{escape(test['hypothesis'])}<br>{escape(test['free_test'])}</p>")
            parts.append("</details>")
    if book.draft_notice:
        parts.append(f"<p>{escape(book.draft_notice)}</p>")
    parts.append(f'<p>Awaiting your decision · {escape(book.admission.kind.title())} · {escape(book.admission.cycle_id or book.pending["run"])}</p>')
    if getattr(book.admission, "discovery_evidence", None) is not None:
        packet = DiscoveryEvidence.for_admission(book.runtime.content, book.admission)
        parts.append('<details><summary>Source passages from discovery</summary>'
                     '<p>These passages were supplied for research. You can inspect the source before choosing a proposal.</p>')
        for row in packet.rows:
            if row.gap:
                parts.append(f'<p><strong>Research question</strong> {escape(row.gap)}</p>')
            if row.status == "read":
                parts.append(f'<p><a href="{escape(row.url, quote=True)}" target="_blank" rel="noreferrer">'
                             f'{escape(row.title or row.url)}</a> · <code>{escape(row.citation)}</code></p>'
                             f'<blockquote>{escape(row.text)}</blockquote><p>{escape(row.scope)}</p>')
            else:
                parts.append(f'<p><strong>Unread source</strong> {escape(row.title or row.url)} · {escape(row.reason)}</p>')
        parts.append('</details>')
    if funding := getattr(book.admission, "yt_funding", None):
        parts.append('<section><h2>YT planning budget</h2><ul>')
        lines = yt_budget_lines(book.runtime.content, funding, book.admission.context.cutoff)
        parts.extend(f'<li>{escape(line)}</li>' for line in lines)
        parts.append('</ul></section>')
    if book.artifact_click:
        config = book.runtime.config
        history = temporal_link(config.temporal_ui_base, config.server.namespace,
                                book.pending["workflow"], book.pending["run"])
        if history:
            parts.append(f'<p><a href="{escape(history, quote=True)}" target="_blank" rel="noreferrer">'
                         'View this stage in Temporal</a></p>')
    findings = book.state.get("reviewer_result")
    if findings and findings.findings:
        parts.append("<details><summary>Reviewer findings</summary><ul>")
        parts.extend(f"<li>{escape(f.detail)}</li>" for f in findings.findings)
        parts.append("</ul></details>")
    if book.items:
        noun = " source facts" if book.research is not None else ""
        parts.append(f'<button name="action" value="all">Accept all{noun}</button> '
                     f'<button name="action" value="none">Accept none{noun}</button> '
                     '<small>These shortcuts change the choices without signing.</small>')
    for n, item in enumerate(book.items.values()):
        value = data.get(f"keep-{n}", "pending")
        links = " ".join(f'<a href="{escape(url, quote=True)}" target="_blank" rel="noreferrer">'
                         f'{escape(label)}</a>' for label, url in item.source_links)
        parts.append(
            f'<fieldset><legend>{escape(item.slot)}</legend><p>{("<br>".join(escape(line) for line in claim_text(book, item).splitlines()))}</p>'
            f'<p>Source: {escape(item.source)} {links}</p>'
            + decision_controls(value, f"keep-{n}", f"note-{n}", data.get(f"note-{n}", ""))
            + buttons.get(f"note-{n}", "") + '</fieldset>'
        )
    if book.artifact_click and stage == "plan":
        parts.append("<details><summary>Original draft details</summary>" + plan_details(book.plan) + "</details>")
    elif not book.items and book.research is None:
        parts.append("<p>There are no new or changed items in this draft.</p>")
    if book.artifact_click:
        if book.research is not None:
            if not book.items:
                parts.append("<p>There are no new or changed source facts.</p>")
            parts.append(research_section(book.research, data, buttons))
            noun = "desk proposals"
            if book.research.articles is not None:
                parts.append('</details>')
                noun = "research items"
            selected = sum(data.get(f"desk-{r.id}", "yes" if r.selected else "") == "yes" for r in book.research.rows)
            parts.append(f'<p><output id="research-count">{selected}</output> of {len(book.research.rows)} {noun} '
                         f'will go to Opportunity. With zero selected, Opportunity receives no {noun}.</p>')
            parts.append(f'<script>{COUNT_SCRIPT}</script>')
        meaning = {
            "knowledge": "Continue signs your fact-book decisions and your desk-proposal choices together.",
            "opportunity": "Continue to Plan with the opportunities you accepted. "
                           "The cycle ends if there are no actionable opportunities.",
            "plan": "Finish review signs your item choices and feedback. With no Yes items, the cycle closes "
                    "without an approved plan.",
        }
        if book.research is not None and book.research.articles is not None:
            meaning["knowledge"] = "Continue signs your fact-book decisions and research choices together."
        advance = "Finish review" if stage == "plan" else "Go to the next stage"
        if getattr(book, "detached", False):
            advance = "Review decision for signature"
            meaning[stage] = "Your owner device must sign this decision before the workflow continues."
        parts.append(f'<p>{meaning[stage]}</p><button name="action" value="advance">{advance}</button></form>')
        parts.append(f'<form method="post" action="{target}">{pinned}'
                     f'<p>Reject the whole {stage} draft to stop this cycle.</p>'
                     f'<button name="action" value="reject">Reject {stage}</button></form>')
        return page({"knowledge": "Knowledge review", "opportunity": "Opportunity review", "plan": "Plan review"}[stage],
                    "".join(parts))
    parts.append('<button name="action" value="sign">Sign and submit this selection</button></form>')
    if stage == "knowledge":
        command = shlex.join([str(Path(__file__).resolve().parents[3] / "scripts/review.sh"),
                              "preview", "--config", str(book.config.resolve())])
        parts.append('<details><summary>World notebook and source decisions</summary>'
                     f'<p>Run this command and open the private link it prints.</p><pre>{escape(command)}</pre></details>')
    return page("Review this draft", "".join(parts))


def read_choices(book, data, *, research_decided=False):
    choices = {}
    pending = []
    fields = dict(data)
    if fields.pop("draft", "") != book.subject.sha256:
        raise ValueError("This form belongs to a different draft.")
    for n, ident in enumerate(book.items):
        decision = fields.pop(f"keep-{n}", "")
        if decision not in CHOICES or f"note-{n}" not in fields:
            raise ValueError("The form is incomplete. Review the items again.")
        comment = fields.pop(f"note-{n}").strip()
        if decision == "pending":
            pending.append(book.items[ident].slot)
        choices[ident] = Choice(selected=CHOICES[decision],
                                comment=checked_note(comment) if comment else "")
    if fields:
        raise ValueError("The form contains an unknown item.")
    if pending and len(pending) == len(choices) and not research_decided:
        raise ValueError(f"{len(pending)} pending: {', '.join(pending)}. Choose Yes or No for at least one item.")
    return choices


def read_research(book, fields):
    rows = []
    for row in book.research.rows:
        value = fields.pop(f"desk-{row.id}", "")
        comment = fields.pop(f"desk-note-{row.id}", None)
        if value not in CHOICES or comment is None:
            raise ValueError("The form is missing a desk proposal choice or feedback field. Reload the review.")
        article = (book.research.articles or {}).get(row.id)
        rows.append(ResearchRow(id=row.id, selected=CHOICES[value], comment=comment.strip(),
                                headline=article.title if article else None,
                                statement=row.statement, source=row.source, source_check=row.source_check))
    if not rows:
        return None
    return ResearchPacket(cycle=book.admission.cycle_id, run=book.pending["run"],
                          draft_digest=book.research.digest, rows=tuple(rows))


class ReviewHandler(FormHandler):
    content_policy = (FormHandler.content_policy + "; script-src 'sha256-"
                      + base64.b64encode(hashlib.sha256(COUNT_SCRIPT.encode()).digest()).decode() + "'")

    def form_data(self):
        book = self.server.book
        if book.research is None:
            return super().form_data()
        # A 4,000-character note can need 48,000 bytes after UTF-8 and browser URL encoding.
        limit = max(256_000, (len(book.items) + len(book.research.rows)) * 48_200 + 1024)
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= limit or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise ValueError("Invalid review form data.")
        return fields(self.rfile.read(length).decode("utf-8"))

    def decision_response(self, message):
        self.show(page("Decision recorded", f"<p>{escape(message)}</p>"))

    def unavailable(self, reason):
        self.show(page("Reload Knowledge review", f'<p role="alert">{escape(str(reason))}</p>'
                       '<p><a href="./">Reload the current choices and sources</a></p>'), 400)

    def do_GET(self):
        if self.route() != "":
            self.show(page("Page unavailable", ""), 404)
            return
        book = self.server.book
        if book.artifact_click and book.admission.kind == "knowledge":
            try:
                book.refresh_research()
            except (OSError, ValueError) as exc:
                self.unavailable(exc)
                return
        self.show(review_page(book))

    def do_POST(self):
        if self.route() != "submit" or self.headers.get("Origin") != self.server.origin:
            self.show(page("Request refused", ""), 403)
            return
        data = {}
        try:
            data = self.form_data()
            book = self.server.book
            if data.get("draft") != book.subject.sha256:
                if book.artifact_click and book.admission.kind == "knowledge":
                    self.unavailable("This form belongs to a different Knowledge draft.")
                    return
                raise ValueError("This form belongs to a different draft.")
            action = data.pop("action", "")
            research = None
            remaining = dict(data)
            if book.artifact_click and book.admission.kind == "knowledge" and action != "reject":
                try:
                    book.refresh_research()
                except (OSError, ValueError) as exc:
                    self.unavailable(exc)
                    return
                if remaining.pop("research-digest", "") != book.research.digest:
                    self.unavailable("The saved choices or source checks changed. Review the current version.")
                    return
                if action.startswith("share/"):
                    _, revision, name = action.split("/", 2)
                    target = feedback_targets(book).get(name)
                    if target is None or name not in remaining or not revision.isdecimal():
                        raise ValueError("Choose a comment on this review to share.")
                    key, topic = target
                    Notebook(book.runtime.state, book.review_scope).save_source_update(
                        int(revision), text=remaining[name], share=True, update_id=key, review_topic=topic)
                    self.show(review_page(book, data, notice="Shared for future source selection. Your review is still open."))
                    return
                research = read_research(book, remaining)
            if action in ("all", "none") and (book.admission.kind != "plan" or book.items):
                for n in range(len(book.items)):
                    data[f"keep-{n}"] = "yes" if action == "all" else "no"
                self.show(review_page(book, data))
                return
            if book.artifact_click and action == "reject":
                if set(data) != {"draft"}:
                    raise ValueError("This whole-stage decision contains unexpected fields.")
                asyncio.run(book.record("reject", None, None))
                message = f"Recorded reject for {book.admission.kind.title()}."
            elif action == ("advance" if book.artifact_click else "sign"):
                decided = research and any(r.selected is not None for r in research.rows)
                choices = read_choices(book, remaining, research_decided=decided)
                if research and not decided and not choices:
                    raise ValueError("All desk proposals are pending. Choose Yes or No for at least one proposal.")
                message = asyncio.run(book.submit(choices, research) if research else book.submit(choices))
            else:
                raise ValueError("Choose an action to continue.")
            self.decision_response(message)
        except ValueError as exc:
            self.show(review_page(self.server.book, data, str(exc)), 400)
        except (OSError, TemporalError, subprocess.SubprocessError, RuntimeError):
            self.show(review_page(self.server.book, data, "Could not confirm this decision. Check the local runner and report."), 503)


def terminal(book):
    print(f"{book.admission.kind.title()} · awaiting your decision. Yes accepts, No declines, "
          f"Pending leaves the item for later. Only Yes items pass forward.\nDraft {book.subject.sha256}")
    if book.draft_notice:
        print(book.draft_notice)
    data = {"draft": book.subject.sha256}
    items = list(book.items.values())
    for n, item in enumerate(items):
        data[f"note-{n}"] = book.draft_fields.get(f"note-{n}", "")
        data[f"keep-{n}"] = book.draft_fields.get(f"keep-{n}", "pending")
        print(f"\n{n + 1}. {item.slot}\n{claim_text(book, item)}\nSource: {item.source}")
        for label, url in item.source_links:
            print(f"  {label}: {url}")
    while True:
        for n, item in enumerate(items):
            print(f"{n + 1}. {item.slot}: {data[f'keep-{n}']}  {data[f'note-{n}']}")
        command = input("Edit an item by number, accept all/none, sign, or cancel: ").strip().lower()
        if command in ("cancel", ""):
            return
        if command == "sign":
            try:
                choices = read_choices(book, data)
            except ValueError as exc:
                print(exc)
                continue
            print(asyncio.run(book.submit(choices)))
            return
        if command in ("all", "none", "accept all", "accept none"):
            for n in range(len(items)):
                data[f"keep-{n}"] = "yes" if command in ("all", "accept all") else "no"
            continue
        if command in ("y", "n"):  # Successive answers also work in item order.
            n = next((i for i in range(len(items)) if data[f"keep-{i}"] == "pending"), None)
            if n is None:
                print("All items have a decision. Enter an item number to edit it.")
                continue
            decision = "yes" if command == "y" else "no"
        elif command.isascii() and command.isdigit() and len(command) <= 9 and 1 <= int(command) <= len(items):
            n = int(command) - 1
            decision = input(f"{items[n].slot} · Yes, No, Pending, or Enter to keep: ").strip().lower()
            decision = {"y": "yes", "n": "no", "": data[f"keep-{n}"]}.get(decision, decision)
            if decision not in ("yes", "no", "pending"):
                print("Choose Yes, No, or Pending.")
                continue
        else:
            print("Enter an item number, all, none, sign, or cancel.")
            continue
        data[f"keep-{n}"] = decision
        note = input("Optional feedback (Enter to keep, - to clear): ").strip()
        if note:
            data[f"note-{n}"] = "" if note == "-" else checked_note(note)


def describe(book, report):
    stage = book.admission.kind
    meaning = {
        "knowledge": "Approve makes this the fact book used by Opportunity. Reject keeps the previous edition and stops this cycle.",
        "opportunity": "Approve sends this shortlist to Plan. Reject stops this cycle before planning.",
        "plan": "Approve records these proposed actions in the private plan. It does not execute or fund them. Reject leaves the plan unapproved.",
    }
    print(f"{stage.title()} · {book.admission.cycle_id}\nRun {book.pending['run']}\n"
          f"Draft {book.subject.sha256}\nReport {report}\n{meaning[stage]}")
    for item in book.items.values():
        print(f"  {item.slot}: {claim_text(book, item)} [{item.source}]")
        for label, url in item.source_links:
            print(f"    {label}: {url}")
    if stage in ("knowledge", "opportunity"):
        print("To adjust any item or add feedback, use scripts/review.sh items or scripts/review.sh items --cli.")
    if stage == "plan":
        draft = book.state["draft"]
        for idea in draft.ideas:
            print(f"  {idea.idea.id}: {idea.cost} {idea.currency} · planning ceiling {idea.budget} {idea.currency}"
                  f" · owner {idea.owner} · stop {idea.stop_rule}")
            for action in idea.actions:
                print(f"    {action.order}. {action.action} · {action.measure} {action.target} · due {action.due_at}")
                print(f"       Reviewed evidence: {', '.join(ref.id for ref in action.evidence_refs)}")
            if idea.design:
                print("\n".join(plan_design_lines(idea.design.model_dump(mode="json"))))
        for gap in draft.research:
            if gap.discriminator == "conditional_research":
                print(f"Validation plan · {gap.candidate.id}")
                print("\n".join(validation_plan_lines(gap.model_dump(mode="json"))))
    findings = book.state.get("reviewer_result")
    for finding in findings.findings if findings else ():
        print(f"  Reviewer: {finding.detail}")


def current_review(runtime, requested):
    current_file = runtime.state / "current.json"
    if requested and not runtime.config.review_signer and not current_file.exists():
        return requested, json.loads(requested.read_bytes())
    current = json.loads((runtime.state / "current.json").read_bytes())
    if current.get("finished"):
        raise ValueError("The current cycle has finished.")
    knowledge = runtime.admissions[current["stages"]["knowledge"]]
    canonical = runtime.reports.path / digest(runtime.cycle_key(knowledge)) / "pending-review.json"
    pending = json.loads(canonical.read_bytes())
    if requested and json.loads(requested.read_bytes()) != pending:
        raise ValueError("This request differs from the current cycle's waiting stage.")
    stage = runtime.admissions[pending["admission"]].kind
    if current["stages"].get(stage) != pending["admission"]:
        raise ValueError("The pending stage is outside the current cycle.")
    return canonical, pending


@contextmanager
def artifact_link(book, url):
    path = book.runtime.state / "artifact-review.json"
    ready = {"cycle": book.admission.cycle_id, "stage": book.admission.kind, "url": url,
             "run": book.pending["run"], "subject": book.subject.sha256}
    replace_file(path, json.dumps(ready))
    try:
        yield
    finally:
        if path.is_file() and json.loads(path.read_bytes()) == ready:
            replace_file(path, json.dumps({**ready, "url": None}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("show", "items", "approve", "reject"), default="items")
    base = Path(os.environ.get("SPE_RUNTIME_CONFIG", "deploy/local-live/runtime.json"))
    parser.add_argument("--config", type=Path, default=base.with_name("active.json"))
    parser.add_argument("--pending", type=Path)
    parser.add_argument("--draft-from", type=Path, help="Import editable unsigned choices into a Knowledge item review")
    parser.add_argument("--issuer")
    parser.add_argument("--key-id")
    parser.add_argument("--cli", action="store_true")
    parser.add_argument("--artifact-click", action="store_true",
                        help="Decide this stage on its private browser artifact using the configured local key")
    parser.add_argument("--open", action="store_true", help="Open the private artifact URL on this Mac")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--sign-with", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.sign_with == [] or not 0 <= args.port <= 65535:
        parser.error("Supply a local signer and a valid port.")
    if args.open and not args.artifact_click:
        parser.error("--open requires --artifact-click.")
    if args.artifact_click and (args.cli or args.action != "items"):
        parser.error("Use --artifact-click with the browser items action.")
    try:
        runtime = Runtime(args.config)
        if args.artifact_click:
            require_artifact_signer(runtime.config)
        canonical, pending = current_review(runtime, args.pending)
        stage = runtime.admissions[pending["admission"]].kind
        if signer := runtime.config.review_signer:
            if (args.issuer not in (None, signer.issuer) or args.key_id not in (None, signer.key_id)
                    or (args.sign_with is not None and tuple(args.sign_with) != signer.sign_with)):
                raise ValueError("This cycle is bound to its configured review signer.")
            issuer, key_id, command = signer.issuer, signer.key_id, signer.sign_with
        else:
            issuer, key_id = args.issuer or "owner", args.key_id or "owner-local-1"
            command = args.sign_with or ["scripts/sign_local.sh"]
        book = PendingReview(args.config, runtime, pending, issuer, key_id, command, artifact_click=args.artifact_click)
        asyncio.run(book.load())
        if args.draft_from and (stage != "knowledge" or args.action != "items"):
            raise ValueError("Import an unsigned draft with the Knowledge items command.")
        if stage == "knowledge" and args.action == "items":
            draft_path = args.draft_from or book.draft_path
            if args.artifact_click:
                book.draft_path = draft_path
                if args.draft_from and not draft_path.is_file():
                    raise ValueError("The requested unsigned draft is missing.")
            elif args.draft_from:
                book.load_draft(draft_path)
            elif draft_path.is_file():
                try:
                    book.load_draft(draft_path)
                except (OSError, ValueError):
                    book.draft_fields.clear()
                    book.draft_notice = "The saved unsigned draft could not be read. All items start pending."
        if args.action != "items":
            describe(book, canonical.with_name("report.html"))
            if args.action == "show":
                if not args.cli and sys.platform == "darwin":
                    subprocess.run(["open", str(canonical.with_name("report.html"))], check=False)
                return
            if input(f"Type {args.action} to sign this {stage} decision: ") != args.action:
                raise ValueError("No decision signed.")
            output = book.subject if args.action == "approve" else None
            asyncio.run(book.record(args.action, None, output))
            print(f"Recorded {args.action} for {stage}.")
        elif stage == "plan" and not args.artifact_click:
            raise ValueError("Review the whole plan with scripts/review.sh approve or scripts/review.sh reject.")
        elif args.cli:
            terminal(book)
        else:
            with FormServer(book, args.port, ReviewHandler) as server:
                url = server.origin + server.prefix
                with artifact_link(book, url) if args.artifact_click else nullcontext():
                    print(url, flush=True)
                    if args.open and MACOS_OPEN:
                        subprocess.run([MACOS_OPEN, url], check=True, timeout=5)
                    while not book.done:
                        server.handle_request()
    except (KeyboardInterrupt, EOFError):
        print("Review closed.", file=sys.stderr)
    except (OSError, KeyError, ValueError, TemporalError, subprocess.SubprocessError, RuntimeError) as exc:
        parser.exit(1, f"Review unavailable: {exc}\n")


if __name__ == "__main__":
    main()
