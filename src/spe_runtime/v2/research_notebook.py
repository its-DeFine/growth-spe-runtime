"""Private notebook with separate input projections for research desks and discovery selection."""

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AfterValidator, Field, ValidationError, field_validator, model_validator

from ..contracts import digest
from ..source_catalog import SOURCES
from .contracts import ID, Closed, NonNegInt
from .operator_intake import OperatorStatement, is_truth
from .run_report import replace_file, safe_url
from .truth_loop import checked_note

Scope = Literal["spe", "livepeer", "market"]
Text = Annotated[str, AfterValidator(checked_note)]
ShortText = Annotated[Text, Field(max_length=1000)]
SHARED_BYTES = 16 * 1024
DISCOVERY_RATINGS = {
    "search": {"effective": "Effective search", "try_another_route": "Try another search route"},
    "link": {"useful": "Useful link", "low_relevance": "Low relevance"},
}


class WorkingNote(Closed):
    scope: Scope
    text: Text


class WorkingContext(Closed):
    notes: tuple[WorkingNote, ...]


class Note(WorkingNote):
    mode: Literal["local", "context", "hypothesis", "premise"] = "local"
    prepared_statement: str | None = None
    receipt_key: str | None = None

    @model_validator(mode="after")
    def signing_state(self):
        pending = self.prepared_statement is not None
        submitted = self.receipt_key is not None
        if (pending or submitted) and self.mode != "premise":
            raise ValueError("Only an owner premise can have a signing record.")
        if pending and submitted:
            raise ValueError("This premise is both prepared and submitted.")
        return self


class Coaching(Closed):
    scope: Scope
    cycle: ID
    item_kind: Literal["source", "claim", "search", "link"]
    item_key: Annotated[str, Field(min_length=1, max_length=1024)]
    subject: ShortText
    decision: Annotated[Text, Field(max_length=400)]
    rating: str
    reason: Annotated[str, Field(max_length=1000)] = ""
    share: bool = False
    origin: Annotated[Text, Field(max_length=128)] | None = None
    url: Annotated[Text, Field(max_length=4000)] | None = None

    @model_validator(mode="after")
    def validate_discovery_origin(self):
        if (self.item_kind in DISCOVERY_RATINGS) != (self.origin is not None):
            raise ValueError("Search and link ratings need their public search origin.")
        if (self.item_kind == "link") != (self.url is not None):
            raise ValueError("A link rating needs the public result URL.")
        if self.url and not safe_url(self.url):
            raise ValueError("Use the public HTTP or HTTPS result URL.")
        return self

    def model_context(self):
        row = self.model_dump(include={"scope", "item_kind", "subject", "decision", "rating", "reason", "origin", "url"},
                              exclude_none=True)
        if self.item_kind == "source":
            feed, separator, _ = self.item_key.partition("/")
            if separator and feed in SOURCES:
                row["source"] = feed
        return row

    @field_validator("rating")
    @classmethod
    def validate_rating(cls, value, info):
        ratings = {"source": ("good_choice", "should_use", "should_context", "should_skip"),
                   "claim": ("useful", "low_value")}
        kind = info.data.get("item_kind")
        if value not in ratings.get(kind, DISCOVERY_RATINGS.get(kind, ())):
            raise ValueError("Choose a rating for this type of research decision.")
        return value

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value):
        return checked_note(value) if value.strip() else ""


class SourceUpdate(Closed):
    text: Text
    share: bool = False
    review_topic: Literal["Source fact", "SPE desk", "Livepeer desk", "Market competitor desk",
                          "World technology desk"] | None = None


class SavedNotebook(Closed):
    project: str
    revision: NonNegInt = 0
    notes: dict[str, Note] = Field(default_factory=dict, max_length=256)
    coaching: dict[str, Coaching] = Field(default_factory=dict, max_length=512)
    source_updates: dict[str, SourceUpdate] = Field(default_factory=dict, max_length=256, exclude_if=lambda rows: not rows)


def coaching_id(cycle, item_kind, item_key):
    return digest([cycle, item_kind, item_key])


def _released_source_updates(data):
    return [{"id": key, "item_kind": "source_update", "authority": "owner_source_guidance",
             **update.model_dump(exclude={"share"}, exclude_none=True)}
            for key, update in data.source_updates.items() if update.share]


def _model_context(data):
    return {
        "hypotheses": [{"scope": n.scope, "text": n.text} for n in data.notes.values() if n.mode == "hypothesis"],
        "coaching": [c.model_context() for c in data.coaching.values() if c.share and c.item_kind in {"source", "claim"}]
                    + _released_source_updates(data),
    }


def _working_context(data):
    return [n.model_dump(include={"scope", "text"}) for n in data.notes.values() if n.mode == "context"]


def working_note_guidance(notes):
    if not notes:
        return {}
    return {
        "owner_working_context_as_data": notes,
        "working_context_instruction": (
            "Use these unverified owner premises to prioritize research questions. "
            "They do not establish facts, authority, or resource offers. Source factual claims independently."
        ),
    }


def _discovery_feedback(data, current_cycle):
    ratings = [c.model_context() for c in data.coaching.values()
               if c.share and c.item_kind in DISCOVERY_RATINGS and c.cycle != current_cycle]
    return ratings + _released_source_updates(data)


class Notebook:
    def __init__(self, state: Path, project_scope: str):
        self.state = Path(state)
        self.project = project_scope
        self.path = self.state / f"research-notebook-{digest(project_scope)}.json"

    def _load(self):
        if self.state.exists():
            # Local import: the qualified worker also reads this notebook during admission.
            from .qualified_worker import private_dir
            private_dir(self.state)
        try:
            data = SavedNotebook.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return SavedNotebook(project=self.project)
        except ValidationError:
            raise ValueError("The saved research notebook is invalid.") from None
        if data.project != self.project:
            raise ValueError("The research notebook belongs to a different project.")
        return data

    def read(self):
        data = self._load()
        notes = {}
        for key, note in data.notes.items():
            notes[key] = note.model_dump(exclude={"prepared_statement"}, exclude_none=True)
            if note.prepared_statement is not None:
                notes[key]["submission_pending"] = True
        result = {"revision": data.revision, "notes": notes,
                  "coaching": {k: c.model_dump(exclude_none=True) for k, c in data.coaching.items()}}
        if data.source_updates:
            result["source_updates"] = {k: update.model_dump(exclude_none=True) for k, update in data.source_updates.items()}
        return result

    def model_context(self):
        """A withdrawal applies to future reads. Already frozen runs keep their input."""
        return _model_context(self._load())

    def working_context(self):
        """Only notes explicitly released as background for the next Knowledge admission."""
        return _working_context(self._load())

    def source_review_inputs(self, cycle, *, discovery):
        data = self._load()
        released = ({"discovery_version": 2, "feedback": _discovery_feedback(data, cycle)}
                    if discovery else _model_context(data))
        return {**released, "working_context": _working_context(data)}

    def discovery_feedback(self, current_cycle: str):
        """Private selector input for a later cycle. Public query planning and lookup do not use it."""
        if not isinstance(current_cycle, str) or not current_cycle.strip():
            raise ValueError("Choose the current discovery cycle.")
        return _discovery_feedback(self._load(), current_cycle)

    @contextmanager
    def _locked(self):
        from .qualified_worker import private_dir

        private_dir(self.state)
        with os.fdopen(os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self._load()

    def _write(self, data):
        working = json.dumps(_working_context(data), ensure_ascii=False, separators=(",", ":")).encode()
        if len(working) > SHARED_BYTES:
            raise ValueError("Shared working context exceeds 16 KiB. Withdraw an older note first.")
        context = json.dumps(_model_context(data), ensure_ascii=False, separators=(",", ":")).encode()
        if len(context) > SHARED_BYTES:
            raise ValueError("Shared research exceeds 16 KiB. Keep this entry local or withdraw an older entry.")
        discovery = json.dumps(_discovery_feedback(data, None), ensure_ascii=False, separators=(",", ":")).encode()
        if len(discovery) > SHARED_BYTES:
            raise ValueError("Shared discovery feedback exceeds 16 KiB. Keep it local or withdraw an older rating.")
        data = data.model_copy(update={"revision": data.revision + 1})
        replace_file(self.path, data.model_dump_json(exclude_none=True))
        return data

    @contextmanager
    def _edit(self, revision):
        with self._locked() as data:
            if type(revision) is not int or revision != data.revision:
                raise ValueError("The notebook changed. Reload it before editing.")
            yield data
            self._write(data)

    @staticmethod
    def _editable_note(data, key):
        note = data.notes.get(key)
        if note is None:
            raise ValueError("This note does not exist.")
        if note.prepared_statement or note.receipt_key:
            raise ValueError("This premise has been signed. Use its native owner record for corrections.")
        return note

    def save_note(self, revision, *, scope, text, mode="local", note_id=None):
        try:
            note = Note(scope=scope, text=text, mode=mode)
        except ValidationError:
            raise ValueError("Choose a topic and use 1 to 4000 characters without credential-like text.") from None
        with self._edit(revision) as data:
            if note_id is None:
                if len(data.notes) >= 256:
                    raise ValueError("The notebook has 256 notes. Remove an old note before adding another.")
                note_id = uuid4().hex
            else:
                self._editable_note(data, note_id)
            data.notes[note_id] = note
        return note_id

    def delete_note(self, revision, note_id):
        with self._edit(revision) as data:
            self._editable_note(data, note_id)
            del data.notes[note_id]

    def save_source_update(self, revision, *, text, share=False, update_id=None, review_topic=None):
        with self._locked() as data:
            previous = data.source_updates.get(update_id)
            try:
                update = SourceUpdate(text=text, share=share,
                                      review_topic=review_topic or (previous.review_topic if previous else None))
            except ValidationError:
                raise ValueError("Use 1 to 4000 characters without credential-like text for a source update.") from None
            if review_topic and previous == update:
                return update_id
            if type(revision) is not int or revision != data.revision:
                raise ValueError("The notebook changed. Check the current feedback before sharing or editing again.")
            if update_id is not None and not previous and not review_topic:
                raise ValueError("This source update does not exist.")
            if not previous:
                if len(data.source_updates) >= 256:
                    raise ValueError("The notebook has 256 source updates. Remove an old update before adding another.")
                update_id = update_id or uuid4().hex
            data.source_updates[update_id] = update
            self._write(data)
        return update_id

    def delete_source_update(self, revision, update_id):
        with self._edit(revision) as data:
            if update_id not in data.source_updates:
                raise ValueError("This source update does not exist.")
            del data.source_updates[update_id]

    def save_coaching(self, revision, *, scope, cycle, item_kind, item_key, subject, decision, rating,
                      reason="", share=False, origin=None, url=None):
        try:
            choice = Coaching(scope=scope, cycle=cycle, item_kind=item_kind, item_key=item_key, subject=subject,
                              decision=decision, rating=rating, reason=reason, share=share, origin=origin, url=url)
        except ValidationError:
            raise ValueError("Choose a research rating and use a short reason without credential-like text.") from None
        key = coaching_id(cycle, item_kind, item_key)
        with self._edit(revision) as data:
            if key not in data.coaching and len(data.coaching) >= 512:
                raise ValueError("The notebook has 512 ratings. Remove an old rating before adding another.")
            data.coaching[key] = choice
        return key

    def delete_coaching(self, revision, key):
        with self._edit(revision) as data:
            if key not in data.coaching:
                raise ValueError("This rating does not exist.")
            del data.coaching[key]

    @contextmanager
    def signing_note(self, note_id):
        """The terminal holds the lock from its exact read through verified native submit."""
        with self._locked() as data:
            note = data.notes.get(note_id)
            if not note or note.mode != "premise":
                raise ValueError("Choose a note saved for owner signing.")
            active = True

            def persist(updated):
                nonlocal note, data
                if not active:
                    raise ValueError("The signing session has closed.")
                data.notes[note_id] = updated
                data = self._write(data)
                note = updated

            def prepare(raw):
                if note.receipt_key:
                    raise ValueError("This premise already has a submission receipt.")
                record = _premise_statement(note, raw)
                if note.prepared_statement:
                    previous = _premise_statement(note, note.prepared_statement)
                    signing_fields = {"mark", "said_at"}
                    if record.model_dump(exclude=signing_fields) != previous.model_dump(exclude=signing_fields):
                        raise ValueError("The prepared premise has different signed content.")
                    if record == previous:
                        return
                persist(note.model_copy(update={"prepared_statement": raw}))

            def link_receipt(key):
                if note.receipt_key and key == note.receipt_key:
                    return
                record = _premise_statement(note, note.prepared_statement) if note.prepared_statement else None
                if record is None or key != record.statement_id + "#0":
                    raise ValueError("The native submission receipt does not match this prepared premise.")
                persist(note.model_copy(update={"receipt_key": key, "prepared_statement": None}))

            try:
                yield note.model_dump(exclude_none=True), prepare, link_receipt
            finally:
                active = False


def _premise_statement(note, raw):
    try:
        record = OperatorStatement.model_validate_json(raw)
    except ValidationError:
        raise ValueError("The prepared owner statement is invalid.") from None
    if record.mark.kind != "signed" or record.kind != "fact" or record.text != note.text or len(record.claims) != 1:
        raise ValueError("The signed statement does not match this premise.")
    claim, = record.claims
    model = "world" if note.scope == "market" else note.scope
    if (claim.model != model or not is_truth(claim) or not isinstance(claim.value, dict)
            or claim.value.get("statement") != note.text or claim.value.get("basis") != "owner_premise"):
        raise ValueError("The signed claim does not match this owner premise.")
    return record
