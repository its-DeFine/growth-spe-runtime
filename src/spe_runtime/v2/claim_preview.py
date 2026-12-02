"""Review saved public claims before the first signed Knowledge review."""

import argparse
import fcntl
import json
import os
import re
import shlex
import stat
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from pydantic import Field, ValidationError, field_validator

from ..contracts import digest
from ..public_sources import saved_snapshots, unavailable_feed_message
from ..source_catalog import DEFAULT_CATALOG
from .contracts import Closed, Hash, NonNegInt, is_none
from .factbook_form import FormHandler, FormServer, page
from .interfaces import DeskResult
from .item_review import Choice, review_items
from .knowledge_edition import EditionSealNode
from .live_inputs import knowledge
from .operator_intake import credential_like
from .qualified_worker import edition_content, load_admission, private_dir, workflow_identity
from .research_review import REVIEW_SCRIPT, WORLD_TOPICS, ResearchReview, cycle_report
from .run_report import replace_file, safe_url, short
from .truth_loop import checked_note, scope_of

DRAFT_NAME = "claim-review-draft.json"
DESK_RESULTS_NAME = "claim-review-desk-results.json"
LABELS = {"docs": "Livepeer documentation", "releases": "Livepeer software release"}
LINK_LABELS = {"docs": "Read the documentation index", "releases": "Read the release announcement"}
DECISIONS = {"pending": None, "yes": True, "no": False}


def open_signing_terminal(launcher: Path):
    # With two argv entries, Ghostty executes the launcher as a literal path, including spaces.
    subprocess.run(["/usr/bin/open", "-na", "Ghostty", "--args", "-e", "/usr/bin/env", str(launcher)],
                   check=True, timeout=5)


class DraftChoice(Closed):
    selected: bool | None = None
    comment: str = ""

    @field_validator("comment")
    @classmethod
    def check_comment(cls, value):
        return checked_note(value) if value.strip() else ""


class Draft(Closed):
    kind: Literal["unsigned-spe-knowledge-choices.v1"] = "unsigned-spe-knowledge-choices.v1"
    scope: Hash
    cycle: str
    choices: dict[Hash, DraftChoice]
    desk_choices: dict[Hash, DraftChoice] = Field(default_factory=dict, exclude_if=lambda rows: not rows)


class SourceCheckCounts(Closed):
    records: NonNegInt
    unique_records: NonNegInt
    exact_duplicate_groups: NonNegInt
    exact_duplicate_rows: NonNegInt
    revision_groups: NonNegInt
    related_threads: NonNegInt

    def summary(self):
        copies = "extra copy" if self.exact_duplicate_rows == 1 else "extra copies"
        return (f"Source check: {self.unique_records} distinct records out of {self.records}. "
                f"{self.exact_duplicate_rows} {copies} across {self.exact_duplicate_groups} "
                f"duplicate group{'s' if self.exact_duplicate_groups != 1 else ''}. "
                f"{self.revision_groups} source URL{'s' if self.revision_groups != 1 else ''} had multiple versions. "
                f"{self.related_threads} related forum thread{'s' if self.related_threads != 1 else ''}.")


class CycleDeskResults(Closed):
    cycle: str
    desk_results: tuple[DeskResult, ...]
    reviewed_records: NonNegInt | None = Field(default=None, exclude_if=is_none)
    source_check: SourceCheckCounts | None = Field(default=None, exclude_if=is_none)
    proposal_notes: dict[Hash, str] = Field(default_factory=dict, exclude_if=lambda rows: not rows)


def proposal_key(cycle, desk, fact, occurrence=0):
    return digest(["desk-proposal", cycle, desk, fact.statement, fact.source, occurrence])


def proposal_identity(fact):
    # Whitespace may differ across replies. Keep case, numbers, punctuation and citation intact.
    return " ".join(fact.statement.split()), fact.source


def proposal_duplicate_groups(desk_results):
    groups = defaultdict(list)
    for result in desk_results:
        for fact in result.proposals:
            groups[proposal_identity(fact)].append(result.desk)
    return {identity: tuple(desks) for identity, desks in groups.items() if len(desks) > 1}


def desk_name(desk):
    return "SPE" if desk == "spe" else desk.replace("_", " ").title()


@dataclass
class DeskSummary:
    coverage: str = ""
    notes: tuple[str, ...] = ()
    groups: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    proposal_notes: dict = field(default_factory=dict)
    shared_source: set = field(default_factory=set)

    def matching_desks(self, fact):
        desks = self.groups.get(proposal_identity(fact), ())
        if not desks:
            return ""
        return "Matching desks: " + ", ".join(desk_name(d) for d in dict.fromkeys(desks)) + "."

    def source_notes(self, key):
        return tuple(dict.fromkeys(note for row, note in self.proposal_notes.items()
                                   if self.aliases.get(row, row) == key))


def desk_proposals(state, cycle, saved, counts=None, *, retain_saved_keys=False):
    try:
        raw = (state / DESK_RESULTS_NAME).read_bytes()
    except FileNotFoundError:
        return {}, DeskSummary(notes=("No desk results have been supplied for this cycle.",))
    try:
        header = json.loads(raw)
        if isinstance(header, dict) and isinstance(header.get("cycle"), str) and header["cycle"] != cycle:
            return {}, DeskSummary(notes=("The saved desk results belong to a different cycle.",))
        output = CycleDeskResults.model_validate_json(raw)
    except ValueError:
        raise ValueError("The saved desk results are invalid. Check the cycle and desk output.") from None
    groups = proposal_duplicate_groups(output.desk_results)
    repeats = sum(len(desks) - 1 for desks in groups.values())
    notes = [(f"Proposal check: {repeats} repeated agent proposal{'s' if repeats != 1 else ''} "
              "(same statement and source).")]
    if output.source_check is not None:
        notes.append(output.source_check.summary())
    if output.reviewed_records is not None:
        coverage = f"{output.reviewed_records} records reviewed by the desks"
    elif output.source_check is not None or counts is None:
        coverage = "Model coverage not measured"
    else:
        # The legacy envelope predates full intake: one record per populated feed.
        coverage = f"First pass used {sum(bool(n) for n in counts.values())} records"
    summary = DeskSummary(coverage, tuple(notes), groups, proposal_notes=output.proposal_notes)
    rows = {}
    urls_for_key = {}
    statements_by_url = defaultdict(set)
    per_desk = defaultdict(list)
    occurrences = Counter()
    for result in output.desk_results:
        for fact in result.proposals:
            identity = (cycle, result.desk, fact.statement, fact.source)
            key = proposal_key(cycle, result.desk, fact, occurrences[identity])
            occurrences[identity] += 1
            rows[key] = (result.desk, fact)
            per_desk[(result.desk, proposal_identity(fact))].append(key)
            urls_for_key[key] = {token for token, href in citation_tokens(fact.source) if href}
            for url in urls_for_key[key]:
                statements_by_url[url].add(proposal_identity(fact)[0])
    if output.proposal_notes.keys() - rows.keys():
        raise ValueError("A source-check note refers to an unknown proposal in this cycle.")
    summary.shared_source = {key for key, urls in urls_for_key.items()
                             if any(len(statements_by_url[url]) > 1 for url in urls)}
    for keys in per_desk.values():
        primary = next((k for k in keys if k in saved), keys[0])
        for key in keys:
            if retain_saved_keys and key in saved:
                continue
            if key != primary and (key not in saved or saved[key] == saved.get(primary, DraftChoice())):
                summary.aliases[key] = primary
                del rows[key]
    return rows, summary


def read_draft(path):
    try:
        return Draft.model_validate_json(path.read_bytes())
    except ValidationError:
        raise ValueError("The file is not a valid unsigned SPE claim draft.") from None


def matching_key(row):
    # The stage's stable review key includes publisher identity, value and status.
    # Also bind the exact displayed wording (including changes) and citation.
    return digest([row.key, row.slot, row.source, row.fingerprint, row.description, row.source_links])


def suggestions(path, items, *, scope):
    draft = read_draft(Path(path))
    choices = {k: v for k, v in draft.choices.items() if v.selected is not None or v.comment}
    matches = {}
    if draft.scope == scope:
        for row in items.values():
            entry = choices.pop(matching_key(row), None)
            if entry is not None:
                matches[row.id] = (Choice(selected=entry.selected, comment=entry.comment)
                                   if entry.selected is not None else entry)
    # The signed edition can suggest only source choices. Desk feedback is unsigned.
    desk_count = sum(row.selected is not None or bool(row.comment) for row in draft.desk_choices.values())
    return matches, len(choices) + desk_count


@dataclass
class Preview:
    state: Path
    scope: str
    cycle: str
    items: dict
    sources: dict
    counts: dict
    config: Path
    selection: dict | None
    selection_used: bool
    inputs: tuple
    operation: str
    done: bool = False

    @property
    def path(self):
        return self.state / DRAFT_NAME

    @classmethod
    def load(cls, config):
        settings = json.loads(config.read_bytes())
        state = config.parent / settings["state_dir"]
        current = json.loads((state / "current.json").read_bytes())
        cycle, catalog = current["cycle"], current.get("source_catalog", DEFAULT_CATALOG)
        batches = saved_snapshots(state, cycle, catalog)
        snapshots = {body["source"]: body for body in batches}
        inputs = cls.input_stamp(state, current)
        sidecar = cycle_report(state, cycle, "source-selection.json")
        selection = visible_selection = sidecar
        if admission_id := (current.get("stages") or {}).get("knowledge"):
            # The immutable admitted decision controls which records could enter this edition.
            pin = load_admission(state, admission_id).source_selection
            if pin:
                bound = json.loads(edition_content(state).read(pin))
                if digest(bound) != pin.sha256:
                    raise ValueError("The source selection differs from this Knowledge admission.")
                if selection is not None and digest(selection) != pin.sha256:
                    raise ValueError("The displayed selection differs from this Knowledge admission.")
                selection = visible_selection = bound
            else:
                selection = None
        elif (selection and (desk_path := state / DESK_RESULTS_NAME).exists()
              and json.loads(desk_path.read_bytes()).get("cycle") == cycle):
            # A later selection pass cannot rewrite earlier desk results or their saved claim cards.
            selection = None
        # The normal input mapping, edition delta and review rows run only in scratch storage.
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            manifest = knowledge(root, cycle, batches, (), selection=selection, source_catalog=catalog)
            content = edition_content(root)
            seal = EditionSealNode(content, manifest.rights, lambda _: manifest.source_facts)
            draft = seal({"prior_edition": manifest.prior_edition, "intake": manifest.batches},
                         context=manifest.context)
            if draft.get("artifact") is None:
                raise ValueError("Could not read the proposed claims from these snapshots.")
            items = review_items(content, manifest, draft)
        return cls(state, scope_of(settings["server"]["namespace"], manifest.context), cycle, items,
                   snapshots, {s: len(b["records"]) for s, b in snapshots.items()}, config.resolve(),
                   visible_selection, selection is not None, inputs,
                   workflow_identity(settings["server"]["namespace"], "knowledge", manifest.context))

    @property
    def knowledge_admitted(self):
        return self.inputs[0] is not None

    def selection_frozen(self):
        if self.selection is not None or self.knowledge_admitted:
            return True
        journal = self.state / "activity-journal.db"
        if not journal.is_file():
            return False
        with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return bool(db.execute("SELECT 1 FROM effects WHERE operation=? AND stage='source-selection-inputs'",
                                   (self.operation,)).fetchone())

    def terminal_launcher(self):
        launcher = self.state / "Continue-to-Knowledge.command"
        try:
            meta = launcher.lstat()
        except FileNotFoundError:
            return None
        if (sys.platform == "darwin" and stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                and stat.S_IMODE(meta.st_mode) == 0o700):
            return launcher.absolute()
        return None

    def signing_runtime(self):
        enrolled = self.state / "knowledge-signing-runtime.json"
        if not (enrolled.is_symlink() or enrolled.is_file()):
            active = self.config.with_name("active.json")
            enrolled = active if active.is_file() else self.config
        return enrolled.resolve()

    def browser_step(self):
        """Show the current form only while this cycle's browser review is registered."""
        try:
            with open(self.state / "artifact-review.json", encoding="utf-8",
                      opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600):
                    return None
                descriptor = json.load(file)
        except (OSError, ValueError):
            return None
        stages = ("knowledge", "opportunity", "plan")
        if (not isinstance(descriptor, dict) or descriptor.get("cycle") != self.cycle
                or descriptor.get("stage") not in stages):
            return None
        stage, url = descriptor["stage"], descriptor.get("url")
        current = json.loads((self.state / "current.json").read_bytes())
        latest = next((s for s in reversed(stages) if s in (current.get("stages") or {})), None)
        if current["cycle"] != self.cycle or current.get("finished"):
            body = "<p>This cycle has finished or changed.</p>"
        elif url is None or stage != latest:
            body = "<p>Waiting for the current stage review. Reload this page to check again.</p>"
        else:
            match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/[A-Za-z0-9_-]{32}/",
                                 url) if isinstance(url, str) else None
            subject, run = descriptor.get("subject"), descriptor.get("run")
            if (match and int(match[1]) <= 65535 and isinstance(run, str) and run
                    and isinstance(subject, str) and re.fullmatch("[0-9a-f]{64}", subject)):
                body = (f'<p><strong><a href="{url}" target="_blank" rel="noreferrer">'
                        'Open current stage review</a></strong></p>'
                        f'<p>Review {stage.title()} and submit your decision there. '
                        'Your saved preview stays here.</p>')
            else:
                body = "<p>The current stage review link is unavailable. Reload to check again.</p>"
        return f'<section id="next-step"><h2>Current stage review</h2>{body}</section>'

    def next_step(self):
        from .review_continue import ForegroundReview

        enrolled = self.signing_runtime()
        try:
            ForegroundReview(self.config, enrolled, expected_cycle=self.cycle)
            ready = True
        except (OSError, ValueError):
            ready = False
        launcher = self.terminal_launcher()
        label = "Continue to signed Knowledge review" if ready else "Set up YubiKey and continue"
        command = shlex.join([str(REVIEW_SCRIPT), "continue", "--config", str(self.config),
                              "--signing-config", str(enrolled), "--cycle", self.cycle])
        options = []
        if launcher:
            options.append(f'<form method="post" action="continue" target="_blank" rel="noopener">'
                           f'<button name="action" value="continue">{label}</button>'
                           '<p>Opens a new Ghostty window on this Mac.</p></form>')
            if not ready:
                command = shlex.quote(str(launcher))
        else:
            if not ready:
                options.append('<p>First enroll the operator and reviewer signing keys in your trusted terminal. '
                               'If you enrolled a separate runtime for this preview, use its configuration path '
                               'after <code>--signing-config</code> below.</p>')
        timing = ("Knowledge already fixed its inputs. Newly prepared premises can enter a later cycle."
                  if self.knowledge_admitted else
                  "In the terminal, you can sign the owner premises you prepared before Knowledge starts.")
        return ('<section id="next-step"><h2>Continue to signed Knowledge review</h2>'
                '<p>Save any edits you want to use. Continue uses saved choices and leaves this tab open. '
                'Choose which notes to share or prepare in the <a href="#notebook">world notebook</a>.</p>'
                f'<p>{timing} You decide which claims to approve in the signed review.</p>'
                + ('<p>Your enrolled signer will be checked again in the terminal.</p>' if ready else
                   '<p>This preview has no verified enrolled signer yet.</p>')
                + "".join(options) + f'<details{"" if launcher else " open"}><summary>Continue in my terminal</summary>'
                f'<pre>{escape(command)}</pre></details></section>')

    def desk_proposals(self, saved):
        return desk_proposals(self.state, self.cycle, saved, self.counts)

    @staticmethod
    def input_stamp(state, current):
        def stamp(path):
            try:
                stat = path.stat()
                return stat.st_ino, stat.st_mtime_ns, stat.st_size
            except FileNotFoundError:
                return None
        selected = stamp(state / "source-selection.json")
        return ((current.get("stages") or {}).get("knowledge"), selected,
                stamp(state / DESK_RESULTS_NAME) if selected else None)

    def current(self):
        current = json.loads((self.state / "current.json").read_bytes())
        if current["cycle"] != self.cycle:
            raise ValueError("The cycle changed. Reopen the preview for the current cycle.")
        if self.input_stamp(self.state, current) != self.inputs:
            latest = type(self).load(self.config)
            if latest.cycle != self.cycle or latest.scope != self.scope:
                raise ValueError("The cycle changed. Reopen the preview for the current cycle.")
            self.items, self.selection = latest.items, latest.selection
            self.selection_used, self.inputs = latest.selection_used, latest.inputs
        if self.path.exists():
            draft = read_draft(self.path)
            if draft.scope != self.scope:
                raise ValueError("The saved draft belongs to a different SPE scope.")
        else:
            draft = Draft(scope=self.scope, cycle=self.cycle, choices={})
        proposals, summary = self.desk_proposals(draft.desk_choices)
        revision = digest([self.cycle, list(self.items), list(proposals), summary.aliases, summary.coverage,
                           summary.notes, summary.proposal_notes, draft.model_dump(mode="json")])
        return revision, draft, proposals, summary

    def save(self, token, choices):
        private_dir(self.state)
        with (self.state / "claim-review-draft.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            version, old, proposals, summary = self.current()
            if old.cycle != self.cycle:
                raise ValueError("The new cycle is preparing its review draft. Reload before saving.")
            if version != token:
                raise ValueError("The draft or proposals changed. Reload the preview to see the latest choices.")
            source_rows = {**old.choices, **{k: v for k, v in choices.items() if k not in proposals}}
            desk_rows = {**old.desk_choices, **{k: choices[k] for k in proposals}}
            for alias, primary in summary.aliases.items():
                if alias in old.desk_choices:
                    desk_rows[alias] = choices[primary]
            draft = Draft(scope=self.scope, cycle=self.cycle, choices=source_rows, desk_choices=desk_rows)
            replace_file(self.path, draft.model_dump_json())


def citation_tokens(citation):
    for token in re.split(r"(\s+)", citation):
        yield token, safe_url(token)


def citation_html(citation):
    parts = []
    for token, url in citation_tokens(citation):
        if url:
            parts.append(f'<a href="{escape(url, quote=True)}" target="_blank" rel="noreferrer">{escape(token)}</a>')
        else:
            parts.append(escape(token))
    return "".join(parts)


def counts_line(book, proposals, summary):
    counts = [f"{sum(book.counts.values())} records collected"]
    if summary.coverage:
        counts.append(summary.coverage)
    counts.extend(unavailable_feed_message(s) for s in book.sources.values() if s.get("coverage") == "unavailable")
    counts.extend([f"{len(book.items)} source claims", f"{len(proposals)} agent proposals for review"])
    return " · ".join(counts)


def controls(book, token, choices, proposals, summary, message=""):
    research = ResearchReview(book, proposals, [matching_key(row) for row in book.items.values()])
    browser_step = book.browser_step()
    parts = [
        browser_step or "",
        ('<nav aria-label="Review sections"><a href="#claims">Claims</a> · '
        '<a href="#source-decisions">Source decisions</a> · <a href="#discovery">Discovery</a> · '
        '<a href="#notebook">World notebook</a> · <a href="#source-updates">Source updates</a> · '
        '<a href="#next-step">Next step</a></nav>'),
        f"<p><strong>{escape(counts_line(book, proposals, summary))}</strong></p>",
        ("<p>Saving this draft keeps your choices and comments here. "
         "In the Knowledge review, you can confirm the source claims and choose which agent proposals "
         "Opportunity receives as research.</p>" if browser_step else
         "<p>Saving this unsigned draft accepts zero claims into Knowledge. "
         "The external-signer review can import matching source choices. "
         "In browser confirmation mode, you can approve agent proposals for Opportunity.</p>"),
    ]
    parts.extend(f'<p role="status">{escape(note)}</p>' for note in summary.notes)
    if message:
        parts.append(f'<p role="status">{escape(message)}</p>')
    parts += ['<h2 id="claims">📋 Claims</h2><form id="draft" method="post" action="edit">',
              f'<input type="hidden" name="revision" value="{token}">',
              ('<p><button name="action" value="all-yes">Accept all (draft)</button> '
               '<button name="action" value="all-no">Accept none (draft)</button> '
               '<button name="action" value="all-pending">Mark all pending</button></p></form>')]
    rows = []
    for row in book.items.values():
        source = row.source.split("/", 1)[0]
        snapshot = book.sources[source]
        meta = snapshot["provenance"][0]
        value = row.description.removesuffix(" (supported)")
        text = value.partition(" reported: ")[2] or value
        link = "".join(f'<a href="{escape(url, quote=True)}" target="_blank" rel="noreferrer">'
                       f'{escape(LINK_LABELS.get(source, label))}</a>' for label, url in row.source_links)
        body = (f'<p>{escape(short(text, limit=450))}</p>'
                f'<details><summary>Exact claim proposed for Knowledge</summary><pre>{escape(value)}</pre></details>'
                f'<p>{link}<br>Source date {escape(meta.get("source_updated_at") or "unknown")}<br>'
                f'Collected {escape(snapshot["retrieved_at"])}</p>')
        rows.append((matching_key(row), f"Source claim · {LABELS.get(source, source)}", body))
    for key, (desk, fact) in proposals.items():
        body = f'<p>{escape(fact.statement)}</p><p>Source: {citation_html(fact.source)}</p>'
        for note in summary.source_notes(key):
            body += f"<p><strong>Check against source:</strong> {escape(note)}</p>"
        if key in summary.shared_source:
            body += "<p>Other claims cite this source.</p>"
        matching = summary.matching_desks(fact)
        if matching:
            body += f"<p>{escape(matching)}</p>"
        rows.append((key, f"Agent proposal · {desk_name(desk)} desk", body))
    for n, (key, label, body) in enumerate(rows):
        mark = choices.get(key, DraftChoice())
        options = "".join(f'<option value="{name}"{" selected" if decision is mark.selected else ""}>'
                          f'{name.title()}</option>' for name, decision in DECISIONS.items())
        parts += [f'<fieldset><legend id="claim-{key}">{escape(label)}</legend>{body}',
                  f'<label>Keep in this draft?<select form="draft" name="choice-{n}">{options}</select></label>',
                  (f'<label>Optional comment<textarea form="draft" name="note-{n}" maxlength="4000">'
                   f'{escape(mark.comment)}</textarea></label>'),
                  research.rating_form("claim", key, has_comment=bool(mark.comment)), '</fieldset>']
    parts += ['<p><button form="draft" name="action" value="save">Save unsigned draft</button></p>',
              research.source_section(), research.discovery_section(), research.notebook_section(),
              research.source_updates_section(), research.buffer_script(), "" if browser_step else book.next_step(),
              '<form method="post" action="close"><button class="secondary">Close preview</button></form>']
    return page("Review proposed claims · unsigned draft", "".join(parts)).replace("</style>", """
.secondary { background: transparent; color: #21583f; border: 1px solid #638372 }
table { border-collapse: collapse; max-width: 100% } th, td { padding: .4rem; text-align: left }
nav { display: flex; flex-wrap: wrap; gap: .5rem; margin-bottom: 1.25rem }
section { border-top: 2px solid #c7d4cc; margin-top: 2rem }
summary { cursor: pointer; padding: .3rem 0 }
fieldset, article, li { margin: .8rem 0; overflow-wrap: anywhere }
fieldset { padding: .9rem; min-width: 0 }
article, .group li { border-bottom: 1px solid #d8e1db; padding-bottom: .8rem }
.rating { margin: .5rem 0; color: #254e3d }
.rating select { max-width: 20rem }
.rating textarea { min-height: 3rem }
.actions { display: flex; flex-wrap: wrap; gap: .45rem; margin: .6rem 0 }
.group ul { list-style: none; padding-left: .8rem }
.note-text { white-space: pre-wrap; font: inherit }
.lead { margin: 1rem 0; padding-left: 1rem; border-left: 2px solid #d8e1db }
</style>""")


class PreviewHandler(FormHandler):
    content_policy = FormHandler.content_policy + "; script-src 'self'; base-uri 'none'"

    def do_GET(self):
        route = self.route()
        if route == "notebook-buffers.js":
            data = Path(__file__).with_name("notebook_buffers.js").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if route == "terminal-requested":
            self.show(page("Continue in your terminal",
                           "<p>Check Ghostty for the review or signing setup. Your preview tab is still open.</p>"))
            return
        if route != "":
            self.show(page("Page unavailable", ""), 404)
            return
        try:
            book = self.server.book
            token, draft, proposals, summary = book.current()
            saved = urlsplit(self.path).query == f"saved={token}" and book.path.is_file()
            message = "Unsigned draft saved. You can edit it here." if saved else ""
            if parse_qs(urlsplit(self.path).query).get("research") == ["saved"]:
                message = "Research changes saved."
            self.show(controls(book, token, draft.choices | draft.desk_choices, proposals, summary, message))
        except KeyError:
            self.refused("The saved research inputs are incomplete. Check the current cycle.")
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.refused(exc)

    def do_POST(self):
        route = self.route()
        if route not in {"edit", "close", "continue", "rate", "note", "source-update", "withdraw"} or self.headers.get("Origin") != self.server.origin:
            self.show(page("Request refused", ""), 403)
            return
        book = self.server.book
        if route == "close":
            book.done = True
            self.show(page("Preview closed", "<p>You can reopen your saved draft with the review launcher.</p>"))
            return
        try:
            data = self.form_data()
            if route == "continue":
                if data != {"action": "continue"}:
                    raise ValueError("Use the Continue button in this preview.")
                book.current()
                if book.browser_step():
                    self.redirect("./#next-step")
                    return
                launcher = book.terminal_launcher()
                if launcher is None:
                    raise ValueError("Open Next step and follow the trusted terminal instructions.")
                try:
                    open_signing_terminal(launcher)
                except (OSError, subprocess.SubprocessError):
                    raise ValueError("Ghostty could not open the signing window. In Ghostty, run the command "
                                     "under Next step in your preview.") from None
                self.redirect("terminal-requested")
                return
            if route in {"rate", "note", "source-update", "withdraw"}:
                _, draft, proposals, _ = book.current()
                research = ResearchReview(book, proposals, [matching_key(row) for row in book.items.values()])
                target = "notebook"
                query = {"research": "saved"}
                if route in {"note", "source-update"}:
                    update = route == "source-update"
                    scope = "source-updates" if update else data.get("scope", "")
                    if not update and scope not in WORLD_TOPICS:
                        raise ValueError("Choose a notebook topic.")
                    target = scope if update else "notebook-" + scope
                    ident = data.get("update_id" if update else "note_id", "")
                    if ident and not re.fullmatch(r"[0-9a-f]{32}", ident):
                        raise ValueError("Unknown notebook entry.")
                    editor = f"{scope}-{ident or 'new'}"
                    if data.pop("editor", editor) != editor:
                        raise ValueError("Use the editor for this topic.")
                    receipt = data.pop("buffer_receipt", "")
                    if receipt and not re.fullmatch(r"[0-9a-f-]{36}", receipt):
                        raise ValueError("Reopen the editor before saving.")
                    try:
                        if update:
                            research.save_source_update(data)
                        else:
                            research.save_note(data)
                    except ValueError as exc:
                        text = data.get("text", "")
                        if credential_like(text):
                            raise ValueError("Enter text without credentials.") from None
                        latest = research.saved.get("source_updates" if update else "notes", {}).get(ident)
                        if latest is not None and not update and latest["scope"] != scope:
                            raise ValueError("Use the editor for the saved note’s topic.") from None
                        current = (f'<p>Currently saved</p><pre>{escape(latest["text"])}</pre>' if latest else "")
                        self.show(page("Your entry is unsaved", f"<p>{escape(str(exc))}</p>" + current
                                       + research.editor_form(scope, ident, text) + research.buffer_script()
                                       + f'<p><a href="./#{target}">Return to this editor</a></p>'), 400)
                        return
                    if receipt:
                        query.update(editor=editor, receipt=receipt)
                elif route == "withdraw":
                    research.withdraw(data)
                else:
                    form = research.save_rating(data, draft.choices | draft.desk_choices)
                    if form is not None:
                        self.show(page("Review your coaching reason", "<p>Edit this copy of your comment. "
                                       "Choose a rating and save it privately or share it for future research.</p>"
                                       + form + '<p><a href="./#claims">Back to claims</a></p>'))
                        return
                    target = "rating-" + research.rating_id(data)
                self.redirect("./?" + urlencode(query) + "#" + target)
                return
            action = data.pop("action", "")
            token = data.pop("revision", "")
            if action not in ("save", "all-yes", "all-no", "all-pending"):
                raise ValueError("Choose a draft action.")
            version, _, proposals, summary = book.current()
            if token != version:
                raise ValueError("The draft or proposals changed. Reload the preview to see the latest choices.")
            edit = {}
            keys = [matching_key(row) for row in book.items.values()]
            for n, key in enumerate([*keys, *proposals]):
                val = data.pop(f"choice-{n}")
                comment = data.pop(f"note-{n}")
                selected = DECISIONS[val if action == "save" else action.removeprefix("all-")]
                edit[key] = DraftChoice(selected=selected, comment=comment)
            if data:
                raise ValueError("Unexpected form fields.")
            if action == "save":
                book.save(token, edit)
                token, _, _, _ = book.current()
                self.redirect("./?saved=" + token)
            else:
                self.show(controls(book, token, edit, proposals, summary,
                                   "Choices changed on this page. Save to keep them."))
        except ValidationError:
            self.refused("Enter a short comment without credential-like text.")
        except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
            self.refused(exc)

    def redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    action = args.pop(0)
    base = Path(os.environ.get("SPE_RUNTIME_CONFIG", "deploy/local-live/runtime.json"))
    parser = argparse.ArgumentParser(description=__doc__, add_help=action == "preview")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--cli", action="store_true", help="show the unsigned claims and saved choices in this terminal")
    parser.add_argument("--open-section", choices=("discovery", "notebook", "source-updates", "next-step"), help="open this section once on macOS")
    options, extra = parser.parse_known_args(args)
    if options.open_section and (action != "preview" or options.cli):
        parser.error("--open-section requires the browser preview")
    supplied = options.config or base
    template = supplied.with_name("runtime.json") if supplied.name == "active.json" else supplied
    try:
        if action != "preview":
            active = supplied if supplied.name == "active.json" else supplied.with_name("active.json")
            signed = active.exists() or bool(extra) or not template.is_file()
            if not signed:
                settings = json.loads(template.read_bytes())
                current = template.parent / settings["state_dir"] / "current.json"
                signed = settings.get("admissions") or (current.is_file() and
                                                        json.loads(current.read_bytes()).get("stages"))
            if signed:
                from .review_form import main as signed_review

                if (options.config and supplied != active and active.is_file()
                        and not json.loads(supplied.read_bytes()).get("admissions")):
                    for i, arg in enumerate(args):
                        if arg == "--sign-with":
                            break
                        if arg == "--config":
                            args[i + 1] = str(active)
                        elif arg.startswith("--config="):
                            args[i] = f"--config={active}"
                return signed_review(["--action", action, *args])
        if extra:
            parser.error("unsupported preview options: " + " ".join(extra))
        if not 0 <= options.port <= 65535:
            parser.error("supply a valid loopback port")
        book = Preview.load(template)
        if options.cli:
            _, draft, proposals, summary = book.current()
            print("Unsigned claim preview · " + counts_line(book, proposals, summary))
            print("Saving this draft accepts zero claims into Knowledge. "
                  "In browser confirmation mode, you can approve agent proposals for Opportunity.")
            for note in summary.notes:
                print(note)
            for row in book.items.values():
                mark = draft.choices.get(matching_key(row), DraftChoice())
                status = next(k for k, v in DECISIONS.items() if v is mark.selected)
                print(f"{status.title()} · {row.description.removesuffix(' (supported)')}")
                for _, url in row.source_links:
                    print(f"Source: {url}")
                if mark.comment:
                    print(f"Your note: {mark.comment}")
            for key, (desk, fact) in proposals.items():
                mark = draft.desk_choices.get(key, DraftChoice())
                status = next(k for k, v in DECISIONS.items() if v is mark.selected)
                print(f"{status.title()} · Agent proposal · {desk_name(desk)} desk · {fact.statement}")
                print(f"Source: {fact.source}")
                for note in summary.source_notes(key):
                    print(f"Check against source: {note}")
                if key in summary.shared_source:
                    print("Other claims cite this source.")
                matching = summary.matching_desks(fact)
                if matching:
                    print(matching)
                if mark.comment:
                    print(f"Your note: {mark.comment}")
            print("Run scripts/review.sh preview without --cli to edit your private draft.")
            return
        with FormServer(book, options.port, PreviewHandler) as server:
            url = server.origin + server.prefix
            if options.open_section:
                url += "#" + options.open_section
            print(url, flush=True)
            if options.open_section and sys.platform == "darwin":
                try:
                    subprocess.run(["/usr/bin/open", url], check=True, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    print("Open the printed review link in your browser.", file=sys.stderr)
            while not book.done:
                server.handle_request()
    except (OSError, KeyError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Claim preview unavailable: {exc}\n")


if __name__ == "__main__":
    os.umask(0o077)
    main()
