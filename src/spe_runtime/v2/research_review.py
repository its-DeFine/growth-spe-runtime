"""Owner controls for research coaching and the world notebook on the private review page."""

import json
import shlex
from collections import Counter, defaultdict
from html import escape
from pathlib import Path

from ..contracts import digest
from ..source_catalog import SOURCES
from .research_notebook import DISCOVERY_RATINGS, Notebook, coaching_id
from .run_report import safe_url
from .source_selection import source_candidates

TOPICS = {"spe": "SPE", "livepeer": "Livepeer", "market": "Market"}
WORLD_TOPICS = {**TOPICS, "market": "Market / world"}
TOPIC_FOR_DESK = {"spe": "spe", "livepeer": "livepeer", "market_competitor": "market", "world_technology": "market"}
DECISIONS = {"use": "Use", "context": "Background", "skip": "Skip", "cited": "Cited",
             "uncited": "Uncited", "available": "Available"}
SOURCE_RATINGS = {"good_choice": "Good choice", "should_use": "Should use",
                  "should_context": "Should be background", "should_skip": "Should skip"}
CLAIM_RATINGS = {"useful": "Worth showing", "low_value": "Low relevance"}
RATINGS = {"source": SOURCE_RATINGS, "claim": CLAIM_RATINGS, **DISCOVERY_RATINGS}
RATE_TITLES = {"source": "Rate this source choice", "claim": "Rate claim relevance",
               "search": "Rate the search strategy", "link": "Rate this link"}
SEARCH_ENGINES = {"hn": "Hacker News · community links", "github": "GitHub · public repositories",
                  "crossref": "Crossref · research literature", "ted": "TED · European public procurement notices"}
MODES = {"local": "Private note", "context": "Shared with SPE", "hypothesis": "Shared for source checks",
         "premise": "Awaiting your signature"}
NOTE_STATES = {"local": "Private", "context": "Shared with SPE", "hypothesis": "Shared for source checks", "premise": "Awaiting signature",
               "pending": "Signed, awaiting submission", "submitted": "Signed and submitted"}
REVIEW_SCRIPT = Path(__file__).resolve().parents[3] / "scripts/review.sh"


def cycle_report(state, cycle, filename):
    try:
        value = json.loads((state / filename).read_bytes())
    except FileNotFoundError:
        return None
    match value:
        case {"cycle": str() as recorded_cycle}:
            return value if recorded_cycle == cycle else None
    raise ValueError(f"The saved research report {filename} is invalid.")


def hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{escape(str(value), quote=True)}">'


def options(items, selected):
    return "".join(f'<option value="{value}"{" selected" if value == selected else ""}>{label}</option>'
                   for value, label in items.items())


def link(label, url):
    href = safe_url(url)
    if href:
        return f'<a href="{escape(href, quote=True)}" target="_blank" rel="noreferrer">{escape(label)}</a>'
    return escape(label)


class ResearchReview:
    def __init__(self, book, proposals, claim_keys):
        self.book = book
        self.notebook = Notebook(book.state, book.scope)
        self.saved = self.notebook.read()
        self.selection = book.selection
        self.sources = source_candidates(book.sources)
        self.cited = defaultdict(list)
        by_url = defaultdict(list)
        by_id = {}
        for row in self.sources:
            by_url[row["url"]].append(row["citation_id"])
            by_id[row["citation_id"]] = row
        for key, (_, fact) in proposals.items():
            words = {word.strip("(),;[]") for word in fact.source.split()}
            ids = by_id.keys() & words
            named_urls = {by_id[ident]["url"] for ident in ids}
            for url in (words & by_url.keys()) - named_urls:
                if len(by_url[url]) == 1:
                    ids.add(by_url[url][0])
            for ident in ids:
                self.cited[ident].append(key)
        choices = {}
        if self.selection is not None:
            rows = self.selection["rows"]
            choices = {r["citation_id"]: r for r in rows}
            if (len(rows) != len(by_id) or choices.keys() != by_id.keys()
                    or any(any(row[k] != by_id[cite][k] for k in ("source", "record_id", "url"))
                           for cite, row in choices.items())):
                raise ValueError("The selection does not match the saved public records.")
        self.items = {}
        self.has_proposals = bool(proposals)
        for row in self.sources:
            ident = row["citation_id"]
            row["proposal_citation"] = ("cited" if self.cited[ident] else "uncited") if proposals else "available"
            picked = choices.get(ident)
            desk = picked["desk"] if picked else SOURCES[row["source"]]["desk"]
            row["decision"] = picked["decision"] if picked else row["proposal_citation"]
            row["reason"] = picked["reason"] if picked else ""
            row["desk"] = desk
            key = f'{row["source"]}/{row["record_id"]}'
            self.items["source", key] = {"subject": row["title"], "decision": row["decision"],
                "scope": TOPIC_FOR_DESK[desk], "context": digest([ident, row["decision"], row["reason"], desk])}
        for key, row in zip(claim_keys, book.items.values(), strict=True):
            self.claim(key, row.description.removesuffix(" (supported)"), row.slot.split(".")[0])
        for key, (desk, fact) in proposals.items():
            self.claim(key, fact.statement, desk)
        self.claim_numbers = {key: i for i, key in enumerate([*claim_keys, *proposals], 1)}

        self.discovery = cycle_report(book.state, book.cycle, "source-discovery.json")
        if self.discovery is not None:
            for search in self.discovery["searches"]:
                engine = search["engine"]
                self.items["search", search["id"]] = {
                    "subject": search["query"], "decision": search["status"], "scope": "spe", "origin": engine,
                    "context": digest(search),
                }
                for field, decision in (("links", "shortlisted"), ("other_links", "passed over")):
                    for lead in search.get(field, []):
                        self.items["link", lead["id"]] = {
                            "subject": lead["title"], "decision": decision, "scope": "spe", "origin": engine,
                            "url": lead["url"], "context": digest([search["id"], decision, lead]),
                        }

    def claim(self, key, subject, desk):
        self.items["claim", key] = {"subject": subject[:1000], "decision": "proposed",
                                    "scope": TOPIC_FOR_DESK.get(desk, "market"), "context": key}

    def rating_form(self, kind, key, *, has_comment=False, copy_reason=None, draft=None):
        entry = self.items[kind, key]
        ident = coaching_id(self.book.cycle, kind, key)
        saved = self.saved["coaching"].get(ident, {})
        ratings = RATINGS[kind]
        draft = draft or saved
        rating = saved.get("rating", "")
        summary = ratings.get(rating, "No rating yet")
        if saved and saved["decision"] != entry["decision"]:
            summary += f' · previously rated {saved["decision"]}'
        if saved:
            summary += " · shared" if saved["share"] else " · private"
        title = RATE_TITLES[kind]
        destination = "future discovery" if kind in DISCOVERY_RATINGS else "future research"
        reason = saved.get("reason", "") if copy_reason is None else copy_reason
        copy = ('<button name="action" value="copy" formnovalidate>Load my saved claim comment</button>'
                if has_comment else "")
        return (f'<details id="rating-{ident}" class="rating"{" open" if copy_reason is not None else ""}>'
                f'<summary>{title} · {escape(summary)}</summary><form method="post" action="rate">'
                + hidden("notebook_revision", self.saved["revision"]) + hidden("item_kind", kind)
                + hidden("item_key", key) + hidden("context", entry["context"])
                + f'<label>{"Your rating" if kind in DISCOVERY_RATINGS else "Research value"}<select name="rating" required>'
                  f'{options({"": "Choose a rating", **ratings}, draft.get("rating", ""))}</select></label>'
                  f'<label>Topic<select name="scope">{options(TOPICS, draft.get("scope", entry["scope"]))}</select></label>'
                  f'<label>Reason (optional, up to 1,000 characters)<textarea name="reason" maxlength="1000">{escape(reason)}</textarea></label>'
                  f'{copy}<div class="actions"><button name="action" value="local">Save privately</button> '
                  f'<button name="action" value="share">Share rating for {destination}</button></div>'
                  '</form></details>')

    def source_section(self):
        parts = ['<section id="source-decisions"><h2>🔎 Source decisions</h2>']
        if self.selection is not None:
            parts.append('<h3>Selection for this cycle</h3>'
                         f'<p>{escape(self.selection["purpose"])}</p><p>These are the analyst’s original choices.</p>')
            groups = ("use", "context", "skip")
        else:
            groups = ("cited", "uncited") if self.has_proposals else ("available",)
            parts.append('<h3>Earlier proposal citations</h3><p>No selection reason was recorded. '
                         'A citation shows which records a proposal named.</p>' if self.has_proposals else
                         '<p>The source selection is pending. You can rate any available record.</p>')
        for decision in groups:
            rows = [r for r in self.sources if r["decision"] == decision]
            parts.append(f'<details class="group"><summary><strong>{DECISIONS[decision]}</strong> · {len(rows)} records'
                         '</summary><ul>')
            for row in rows:
                key = f'{row["source"]}/{row["record_id"]}'
                source = link(row["title"], row["url"])
                detail = (f'<p>{escape(row["reason"])} <small>· {escape(row["desk"].replace("_", " "))} desk</small></p>'
                          if self.selection is not None else "")
                if row.get("history"):
                    detail += (f'<p><strong>Historical background only.</strong> {escape(row["history"])} '
                               'The owner limits desk use to the history of this proposal.</p>')
                cite = row["citation_id"]
                refs = self.cited[cite]
                related = ""
                if refs:
                    related = '<p class="refs">Cited by ' + ", ".join(
                        f'<a href="#claim-{k}">claim {self.claim_numbers[k]}</a>' for k in refs) + '</p>'
                elif self.selection is not None and self.has_proposals:
                    related = '<small>Uncited in saved proposals</small>'
                parts.append(f'<li><strong>{source}</strong><br><small>{escape(key)}</small>{detail}{related}'
                             f'{self.rating_form("source", key)}</li>')
            parts.append("</ul></details>")
        if self.selection is not None and self.has_proposals:
            counts = Counter(r["proposal_citation"] for r in self.sources)
            heading = "Proposal citations" if self.book.selection_used else "Earlier proposal citations"
            parts.append(f'<details><summary>{heading} · {counts["cited"]} cited · {counts["uncited"]} uncited'
                         '</summary><p>These counts come from the saved proposals. The selection above records '
                         'the separate decision about each available source.</p></details>')
        parts.append('</section>')
        return "".join(parts)

    def discovery_section(self):
        heading = '<section id="discovery"><h2>🧭 Discovery</h2>'
        if self.discovery is None:
            return heading + '<p>No completed discovery report for this cycle.</p></section>'
        for row in self.discovery.get("avenue_coverage", ()):
            heading += (f'<p><strong>{escape(row["avenue"])}</strong> · {row["searches"]} searches, '
                        f'{row["returned"]} results, {row["shortlisted"]} shortlisted.</p>')
        if reads := self.discovery.get("evidence"):
            read_count = sum(row["status"] == "read" for row in reads)
            heading += f'<p>Source passages retrieved: {read_count} of {len(reads)} selected links checked.</p>'
        if not self.discovery["searches"]:
            return heading + '<p>Planning completed. No new searches were selected for this cycle.</p></section>'
        parts = [heading, ('<p>Review where the analyst searched and which links were worth following. '
                           'A search result is a lead. Open the source to check what it supports. '
                           'For technical news, consider what changes for workloads, costs or customers.</p>')]
        for search in self.discovery["searches"]:
            title = SEARCH_ENGINES[search["engine"]]
            parts.append(f'<article><h3>{escape(title)}</h3><p><strong>Evidence gap</strong> {escape(search["gap"])}</p>'
                         f'<p><strong>Query</strong> <code>{escape(search["query"])}</code></p>'
                         f'<p><strong>Why search here?</strong> {escape(search["why"])}</p>')
            status = search["status"]
            if status == "completed":
                kept = len(search["links"])
                parts.append(f'<p><strong>Completed</strong> · {search["returned"]} returned · '
                             f'{search["duplicates"]} already seen · {kept} shortlisted</p>')
            elif status in {"failed", "uncertain"}:
                parts.append(f'<p><strong>{status.capitalize()}</strong> · {escape(search["error"])}</p>')
            else:
                raise ValueError("This discovery report has an unknown search status.")
            parts.append(self.rating_form("search", search["id"]))
            parts.extend(self.discovery_lead(lead) for lead in search["links"])
            if others := search.get("other_links"):
                parts.append(f'<details><summary>Other returned links · {len(others)}</summary>')
                parts.extend(self.discovery_lead(lead, shortlisted=False) for lead in others)
                parts.append('</details>')
            parts.append('</article>')
        return "".join(parts) + '</section>'

    def discovery_lead(self, lead, *, shortlisted=True):
        judgement = "Why follow this link?" if shortlisted else "Passed over"
        reason = lead.get("reason") or "No individual reason was recorded."
        excerpt = (f'<details><summary>Search result excerpt</summary><blockquote>{escape(lead["snippet"])}</blockquote></details>'
                   if lead.get("snippet") else "")
        return (f'<div class="lead"><h4>{link(lead["title"], lead["url"])}</h4>'
                f'<p><strong>{judgement}</strong> {escape(reason)}</p>{excerpt}'
                f'{self.rating_form("link", lead["id"])}</div>')

    def buffer_script(self):
        namespace = digest([str(self.book.config), self.book.scope])
        return f'<script src="notebook-buffers.js" defer data-notebook="{namespace}"></script>'

    def editor_form(self, scope, ident="", text=""):
        update = scope == "source-updates"
        route = "source-update" if update else "note"
        name = "update_id" if update else "note_id"
        label = "Source update" if update else WORLD_TOPICS[scope] + " note"
        controls = ('<button name="action" value="share">Share for future research</button>' if update else
                    '<button name="action" value="context">Share with SPE as context</button> '
                    '<button name="action" value="hypothesis">Share for source checks</button> '
                    '<button name="action" value="premise">Use as my premise · prepare to sign</button>')
        key = f"{scope}-{ident or 'new'}"
        if ident and not update:
            label = f"Edit saved {label}"
        field = (f'<label>{label}<textarea name="text" required maxlength="4000" rows="5">'
                 f'{escape(text)}</textarea></label>')
        return (f'<form method="post" action="{route}" data-editor="{escape(key, quote=True)}">'
                + hidden("editor", key) + hidden(name, ident)
                + hidden("notebook_revision", self.saved["revision"]) + hidden("buffer_receipt", "")
                + ("" if update else hidden("scope", scope))
                + field + '<div class="actions">'
                  '<button name="action" value="local">Save privately</button> '
                + controls + '</div></form>')

    def saved_note(self, ident, note):
        mode, scope = note["mode"], note["scope"]
        receipt = note.get("receipt_key")
        pending = note.get("submission_pending")
        status = "Signed and submitted" if receipt else "Submission pending" if pending else MODES[mode]
        parts = [f'<article><p><strong>{status}</strong></p>']
        if receipt or pending:
            parts.append(f'<pre class="note-text">{escape(note["text"])}</pre>')
        if receipt:
            parts.append(f'<p>Signed record <code>{escape(receipt)}</code>. Use the signed amendment '
                         'or retraction path to change this record.</p>')
        else:
            if mode == "premise":
                command = shlex.join([str(REVIEW_SCRIPT), "sign-note", ident, "--notebook-config", str(self.book.config),
                                      "--config", str(self.book.signing_runtime())])
                parts.append('<details><summary>Review and sign in my terminal</summary>'
                             '<p>Run this in your enrolled terminal. Review the exact text and confirm '
                             f'with your signer.</p><pre>{escape(command)}</pre></details>')
            if not pending:
                parts.append(self.editor_form(scope, ident, note["text"]))
        return "".join(parts) + '</article>'

    def source_updates_section(self):
        parts = [('<section id="source-updates"><h2>🗂 Source updates</h2>'
                  '<p>Paste a source URL, or tell the analysts where to look and why. Pasted links stay as text. '
                  'Save it privately or share it as guidance for future research.</p>'),
                 self.editor_form("source-updates")]
        for ident, item in self.saved.get("source_updates", {}).items():
            status = "Shared for future research" if item["share"] else "Private"
            if item.get("review_topic"):
                status += f' · {escape(item["review_topic"])} feedback'
            parts.append(f'<article><strong>{status}</strong><pre class="note-text">{escape(item["text"])}</pre>'
                         '<details><summary>Edit source update or change sharing</summary>'
                         + self.editor_form("source-updates", ident, item["text"]) + '</details></article>')
        return "".join(parts) + '</section>'

    def note_summary(self):
        counts = {scope: Counter() for scope in WORLD_TOPICS}
        for note in self.saved["notes"].values():
            state = ("submitted" if note.get("receipt_key") else "pending" if note.get("submission_pending")
                     else note["mode"])
            counts[note["scope"]][state] += 1
        totals = sum(counts.values(), Counter())
        summary = " · ".join(f"{totals[key]} {label[0].lower() + label[1:]}" for key, label in NOTE_STATES.items() if totals[key])
        if not summary:
            return "<p>No saved notebook notes.</p>"
        cols = {key: label for key, label in NOTE_STATES.items() if totals[key]}
        headers = "".join(f'<th scope="col">{label}</th>' for label in cols.values())
        rows = []
        for scope, title in WORLD_TOPICS.items():
            cells = "".join(f"<td>{counts[scope][state]}</td>" for state in cols)
            rows.append(f'<tr><th scope="row">{title}</th>{cells}</tr>')
        return (f'<p><strong>Saved notes</strong> · {summary}</p><table><caption>Saved notes by topic</caption>'
                f'<thead><tr><th scope="col">Topic</th>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table>')

    def notebook_section(self):
        notes = self.saved["notes"]
        parts = [('<section id="notebook"><h2>📓 World notebook</h2>'
                  '<p>Each topic has its own editor. Unfinished text stays in this browser tab. '
                  'A private note stays here. You choose how to use each note.</p>'), self.note_summary(),
                 '<p><strong>Share with SPE as context</strong> sends your words to the configured SPE models '
                 'to guide their suggestions in Knowledge, Opportunity and Plan. '
                 'The models treat your notes as unverified. Factual claims still need evidence. '
                 'Actions need separate approval.</p>',
                 ('<p>Knowledge already fixed the context for all three stages. Changes now apply to the next '
                  'Knowledge cycle.</p>' if self.book.knowledge_admitted else
                  '<p>Share now to include your context in this cycle. Knowledge takes a copy when its inputs '
                  'are admitted. Opportunity and Plan use that same copy.</p>'),
                 ('<p>This cycle already fixed its source-check inputs. A question shared now goes to '
                  'the next fresh source selection. Earlier checks stay as recorded.</p>'
                  if self.book.selection_frozen() else
                  '<p>This cycle can still receive questions. Choose “Share for source checks” before '
                  'the analysts start selecting sources.</p>'),
                 '<p>A signed premise records your own words for the operator inbox. '
                 'You approve proposed Knowledge claims separately.</p>']
        for scope, title in WORLD_TOPICS.items():
            parts.append(f'<section id="notebook-{scope}"><h3>{title}</h3>' + self.editor_form(scope))
            parts.extend(self.saved_note(ident, note) for ident, note in notes.items() if note["scope"] == scope)
            parts.append('</section>')
        if self.saved["coaching"]:
            parts.append('<details><summary>Saved research ratings</summary>')
            for ident, row in self.saved["coaching"].items():
                kind = row["item_kind"]
                label = RATINGS[kind][row["rating"]]
                dest = "future discovery" if kind in DISCOVERY_RATINGS else "future research"
                status = f"Shared for {dest}" if row["share"] else "Private"
                parts.append(f'<article><strong>{escape(label)} · {status}</strong> · {TOPICS[row["scope"]]}'
                             f'<p>{escape(row["subject"])}</p><p>{escape(row["reason"])}</p>')
                if kind in DISCOVERY_RATINGS:
                    origin = escape(SEARCH_ENGINES[row["origin"]])
                    parts.append(f'<small>{origin}</small>')
                    if kind == "link":
                        parts.append(f'<p>{link("Open saved link", row["url"])}</p>')
                if row["share"]:
                    parts.append('<form method="post" action="withdraw">'
                                 + hidden("coaching_id", ident) + hidden("notebook_revision", self.saved["revision"])
                                 + f'<button>Withdraw from {dest}</button></form>')
                parts.append('</article>')
            parts.append('</details>')
        if notes or self.saved["coaching"]:
            parts.append('<p>Saving privately withdraws a note or rating from future runs. '
                         'Past runs keep the guidance they already received.</p>')
        if self.selection and self.selection.get("checks"):
            parts.append('<h3>Source checks from this cycle</h3>'
                         '<p>These research findings describe the saved public sources checked in this cycle. '
                         'Only a signed review can admit a claim into Knowledge.</p>')
            for check in self.selection["checks"]:
                parts.append(f'<article><strong>{TOPICS[check["scope"]]} · {escape(check["status"].title())}</strong>'
                             f'<pre class="note-text">{escape(check["text"])}</pre><p>{escape(check["reason"])}</p>')
                for item in check["evidence"]:
                    parts.append(f'<blockquote>{escape(item["quote"])}</blockquote>'
                                 f'<p>{link(item["citation_id"], item["url"])}</p>')
                parts.append('</article>')
        parts.append("</section>")
        return "".join(parts)

    def rating_id(self, data):
        return coaching_id(self.book.cycle, data["item_kind"], data["item_key"])

    def withdraw(self, data):
        if data.keys() != {"coaching_id", "notebook_revision"}:
            raise ValueError("Choose a saved rating.")
        saved = self.saved["coaching"].get(data["coaching_id"])
        if saved is None:
            raise ValueError("This rating is no longer available.")
        self.notebook.save_coaching(int(data["notebook_revision"]), **{**saved, "share": False})

    def save_note(self, data):
        if data.keys() != {"note_id", "notebook_revision", "scope", "text", "action"} or data["action"] not in MODES:
            raise ValueError("Choose how to save this note.")
        if data["scope"] not in WORLD_TOPICS:
            raise ValueError("Choose a notebook topic.")
        original = self.saved["notes"].get(data["note_id"])
        if original is not None and original["scope"] != data["scope"]:
            raise ValueError("A saved note must be edited under its original topic.")
        self.notebook.save_note(int(data["notebook_revision"]), scope=data["scope"], text=data["text"],
                                mode=data["action"], note_id=data["note_id"] or None)

    def save_source_update(self, data):
        if data.keys() != {"update_id", "notebook_revision", "text", "action"} or data["action"] not in {"share", "local"}:
            raise ValueError("Choose how to save this source update.")
        self.notebook.save_source_update(int(data["notebook_revision"]), text=data["text"],
                                         share=data["action"] == "share", update_id=data["update_id"] or None)

    def save_rating(self, data, marks):
        if data.keys() != {"notebook_revision", "item_kind", "item_key", "scope", "reason", "rating", "action", "context"}:
            raise ValueError("Choose a rating on the review page.")
        kind, key = data["item_kind"], data["item_key"]
        entry = self.items.get((kind, key))
        if entry is None or entry["context"] != data["context"]:
            raise ValueError("This research item changed. Reopen the review and check its current wording.")
        if data["action"] == "copy":
            if kind != "claim" or int(data["notebook_revision"]) != self.saved["revision"]:
                raise ValueError("Reopen the review to use the latest comment.")
            if key not in marks or not marks[key].comment:
                raise ValueError("This claim has no saved comment.")
            return self.rating_form(kind, key, copy_reason=marks[key].comment, draft=data)
        if data["action"] not in {"share", "local"}:
            raise ValueError("Choose how to save this rating.")
        self.notebook.save_coaching(int(data["notebook_revision"]), scope=data["scope"], cycle=self.book.cycle,
                                    item_kind=kind, item_key=key, subject=entry["subject"], decision=entry["decision"],
                                    rating=data["rating"], reason=data["reason"], share=data["action"] == "share",
                                    origin=entry.get("origin"), url=entry.get("url"))
        return None
