"""Review the items in one waiting local workflow and submit one signed decision."""

import argparse
import asyncio
import fcntl
import json
import os
import subprocess
from datetime import timedelta
from html import escape
from pathlib import Path

from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import TemporalError

from ..contracts import digest
from .factbook_form import FormHandler, FormServer, page
from .item_review import REVIEW_PIN, Choice, ItemReview, review_items, review_subject, selection
from .live_review import sign_review, unsigned_review
from .native_state import decode
from .native_workflow import SPEWorkflow
from .qualified_worker import Runtime, deliver_review, private_dir, write_immutable
from .review_authority import SignedReviewReceipt
from .truth_loop import checked_note


async def confirm_result(handle, stage, receipt_id, output):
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
        if (record and record.receipt_id == receipt_id and record.artifact.pin == output
                and record.approved_digest == output.sha256 and record.artifact.review):
            return
    elif values.get("receipt_id") == receipt_id and values.get("committed_digest") == output.sha256:
        return
    raise ValueError("The completed stage did not accept this signed output.")


class PendingReview:
    def __init__(self, config, runtime, pending, issuer, key_id, command):
        self.config, self.runtime = config, runtime
        if self.runtime.config.server.auth != "local-dev":
            raise ValueError("Item review needs the local Temporal server.")
        self.pending, self.issuer, self.key_id, self.command = pending, issuer, key_id, command
        self.admission = self.runtime.admissions[pending["admission"]]
        if self.runtime.workflow_id(self.admission) != pending["workflow"]:
            raise ValueError("The waiting workflow differs from this admission.")
        self.done = False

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
        return self

    async def submit(self, choices):
        content = self.runtime.content
        ballot = ItemReview(subject=self.subject, choices=choices)
        decision, output, _, _ = selection(content, self.admission, self.state, ballot)
        candidate = content.put(REVIEW_PIN, ballot)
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
                if signed.receipt.candidate != candidate:
                    raise ValueError("A different selection was already signed for this review. Check the report.")
            else:
                if gate != self.gate:
                    raise ValueError("This review has closed. Open the current report.")
                unsigned, verifier = unsigned_review(
                    self.config, self.pending, self.issuer, self.key_id, decision,
                    candidate=candidate, approved_output=output,
                )
                signed = sign_review(unsigned, verifier, self.command)
                write_immutable(path, signed.model_dump_json(by_alias=True).encode())
            if gate == self.gate:
                await deliver_review(handle, gate, decision, signed.model_dump_json(by_alias=True))
            await confirm_result(handle, self.admission.kind, signed.receipt_id, output)
            self.done = True
            return f"Recorded {decision}. Kept {sum(c.selected for c in choices.values())} of {len(choices)} items."


def review_page(book, data=None, error=""):
    data = data or {}
    parts = ['<form method="post" action="submit">',
             ("<p>Tick the items to keep. Give a reason for each item you leave out. "
             "You can also comment on a ticked item. The next run receives your comments.</p>")]
    parts.append(f'<input type="hidden" name="draft" value="{book.subject.sha256}">')
    if error:
        parts.append(f'<p role="alert">{escape(error)}</p>')
    parts.append(f'<p>Stage: {escape(book.admission.kind)} · {escape(book.admission.cycle_id or book.pending["run"])}</p>')
    findings = book.state.get("reviewer_result")
    if findings and findings.findings:
        parts.append("<details><summary>Reviewer findings</summary><ul>")
        parts.extend(f"<li>{escape(f.detail)}</li>" for f in findings.findings)
        parts.append("</ul></details>")
    for n, item in enumerate(book.items.values()):
        checked = " checked" if data.get(f"keep-{n}") == "yes" else ""
        parts.append(
            f'<fieldset><legend>{escape(item.slot)}</legend><p>{escape(item.description)}</p>'
            f'<p>Source: {escape(item.source)}</p><label><input style="display:inline;width:auto" '
            f'type="checkbox" name="keep-{n}" value="yes"{checked}> Keep this item</label>'
            f'<label>Comment or reason<textarea name="note-{n}" maxlength="4000">'
            f'{escape(data.get(f"note-{n}", ""))}</textarea></label></fieldset>'
        )
    if not book.items:
        parts.append("<p>There are no new or changed items in this draft.</p>")
    parts.append('<button type="submit">Sign and submit this selection</button></form>')
    return page("Review this draft", "".join(parts))


def read_choices(book, data):
    choices = {}
    fields = dict(data)
    if fields.pop("draft", "") != book.subject.sha256:
        raise ValueError("This form belongs to a different draft.")
    for n, ident in enumerate(book.items):
        tick = fields.pop(f"keep-{n}", "")
        if tick not in ("", "yes") or f"note-{n}" not in fields:
            raise ValueError("The form is incomplete. Review the items again.")
        comment = fields.pop(f"note-{n}").strip()
        if not tick and not comment:
            raise ValueError(f"Give a reason for leaving out {book.items[ident].slot}.")
        choices[ident] = Choice(selected=bool(tick), comment=checked_note(comment) if comment else "")
    if fields:
        raise ValueError("The form contains an unknown item.")
    return choices


class ReviewHandler(FormHandler):
    def do_GET(self):
        if self.route() != "":
            self.show(page("Page unavailable", ""), 404)
            return
        self.show(review_page(self.server.book))

    def do_POST(self):
        if self.route() != "submit" or self.headers.get("Origin") != self.server.origin:
            self.show(page("Request refused", ""), 403)
            return
        data = {}
        try:
            data = self.form_data()
            book = self.server.book
            choices = read_choices(book, data)
            message = asyncio.run(book.submit(choices))
            self.show(page("Decision recorded", f"<p>{escape(message)}</p>"))
        except ValueError as exc:
            self.show(review_page(self.server.book, data, str(exc)), 400)
        except (OSError, TemporalError, subprocess.SubprocessError, RuntimeError):
            self.show(review_page(self.server.book, data, "Could not confirm this decision. Check the local runner and report."), 503)


def terminal(book):
    choices = {}
    for item in book.items.values():
        print(f"\n{item.slot}\n{item.description}\nSource: {item.source}")
        answer = input("Keep this item? [y/n] ").strip().lower()
        if answer not in ("y", "n"):
            raise ValueError("Enter y or n. No decision was signed.")
        note = input("Comment (optional): " if answer == "y" else "Reason for leaving it out: ").strip()
        choices[item.id] = Choice(selected=answer == "y", comment=checked_note(note) if note or answer == "n" else "")
    print(f"Keep {sum(c.selected for c in choices.values())} of {len(choices)} items.")
    if input("Type sign to submit this selection: ") == "sign":
        print(asyncio.run(book.submit(choices)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("deploy/local-live/active.json"))
    parser.add_argument("--pending", type=Path)
    parser.add_argument("--issuer", default="owner")
    parser.add_argument("--key-id", default="owner-local-1")
    parser.add_argument("--cli", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--sign-with", nargs=argparse.REMAINDER, default=["scripts/sign_local.sh"])
    args = parser.parse_args(argv)
    os.umask(0o077)
    if not args.sign_with or not 0 <= args.port <= 65535:
        parser.error("Supply a local signer and a valid port.")
    try:
        runtime = Runtime(args.config)
        if not args.pending:
            current = json.loads((runtime.state / "current.json").read_bytes())
            if current.get("finished"):
                raise ValueError("The current cycle has finished.")
            knowledge = runtime.admissions[current["stages"]["knowledge"]]
            args.pending = runtime.reports.path / digest(runtime.cycle_key(knowledge)) / "pending-review.json"
        pending = json.loads(args.pending.read_bytes())
        book = PendingReview(args.config, runtime, pending, args.issuer, args.key_id, args.sign_with)
        asyncio.run(book.load())
        if args.cli:
            terminal(book)
        else:
            with FormServer(book, args.port, ReviewHandler) as server:
                print(server.origin + server.prefix, flush=True)
                while not book.done:
                    server.handle_request()
    except (OSError, KeyError, ValueError, TemporalError, subprocess.SubprocessError, RuntimeError) as exc:
        parser.exit(1, f"Review unavailable: {exc}\n")


if __name__ == "__main__":
    main()
