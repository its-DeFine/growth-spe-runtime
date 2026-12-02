"""Private, pinned source passages and operator inbox snapshots for Knowledge."""

import re
from base64 import b64decode, b64encode
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from ..contracts import digest
from .contracts import Closed, Hash, Pin
from .interfaces import KnowledgeGraphInput
from .operator_intake import RawInboxEntry, StatementInbox, credential_like, parse_inbox_entry
from .public_search import MAX_SOURCE_TEXT, _eligible_url

_SNAPSHOT = "operator-inbox-snapshot"


class DiscoveryRead(Closed):
    status: Literal["read", "unavailable"]
    source_kind: Literal["github_readme", "crossref_abstract", "hn_story", "ted_notice", "external_page"]
    url: str
    text: str = Field(max_length=MAX_SOURCE_TEXT)
    reason: str = Field(max_length=1000)
    lead_url: str = ""
    title: str = Field(default="", max_length=240)
    gap: str = Field(default="", max_length=450)
    query: str = Field(default="", max_length=160)
    why: str = Field(default="", max_length=450)

    @model_validator(mode="after")
    def check_source(self):
        if any(url and not _eligible_url(url) for url in (self.url, self.lead_url)):
            raise ValueError("Expected a public citation without access parameters")
        if any(credential_like(value) for value in self.model_dump().values()):
            raise ValueError("Discovery material contains credential-like text")
        if self.status == "unavailable":
            if self.text or not self.reason.strip():
                raise ValueError("An unavailable source needs a reason and cannot supply a passage")
            return self
        parts = urlsplit(self.url)
        if not self.text.strip():
            raise ValueError("A source read needs a nonempty passage")
        expected = {
            "github_readme": ("github.com", r"/[^/]+/[^/]+/blob/.+"),
            "crossref_abstract": ("doi.org", r"/10\.\d{4,9}/.+"),
            "hn_story": ("hn.algolia.com", r"/api/v1/items/\d+"),
            "ted_notice": ("ted.europa.eu", r"/[a-z]{2}/notice/-/detail/[0-9]{1,6}-[0-9]{4}"),
        }.get(self.source_kind)
        if not expected or parts.hostname != expected[0] or not re.fullmatch(expected[1], parts.path):
            raise ValueError("The citation does not identify the reported public source")
        return self

    @property
    def scope(self):
        return {
            "github_readme": "Repository authors’ README excerpt. It describes the project; customer use is unverified.",
            "crossref_abstract": "Publisher-deposited abstract. The full paper, methods and results were not inspected.",
            "hn_story": "The submitter’s own Hacker News story. Linked pages and replies were not inspected.",
            "ted_notice": ("Public procurement notice. Check its date, stage and lot. A tender requests bids. "
                           "Results can include lots without an award. Payment and demand for SPE remain unverified."),
        }[self.source_kind]

    @property
    def citation(self):
        return f"discovery/{self.source_kind}@{digest([self.url, self.text])[:12]}"


class DiscoveryEvidence(Closed):
    cycle: str
    rows: tuple[DiscoveryRead, ...] = Field(min_length=1, max_length=3)

    @classmethod
    def for_admission(cls, content, admission):
        packet = content.get(admission.discovery_evidence, cls)
        if packet.cycle != admission.cycle_id:
            raise ValueError("Discovery evidence belongs to a different Knowledge cycle")
        return packet


class _InboxSnapshot(Closed):
    files: tuple[tuple[Hash, str | None], ...]

    def raw_entries(self) -> Iterable[RawInboxEntry]:
        for opaque_id, encoded in self.files:
            body = None if encoded is None else b64decode(encoded, validate=True)
            yield parse_inbox_entry(opaque_id, body)


@dataclass(frozen=True)
class OfflineKnowledgeInbox:
    """Admit once from the live inbox; resolve only the private saved bytes on replay.

    Keep the snapshot directory separate from the live inbox and the shared edition
    store. It contains original inputs, including files that intake may refuse.
    """

    directory: Path

    def admit(self, state: KnowledgeGraphInput, *, inbox: Path, include: Pin | None = None,
              approved: Iterable[bytes] = ()) -> KnowledgeGraphInput:
        if not inbox.is_dir():
            raise FileNotFoundError("operator inbox is unavailable")
        files = list(self.resolve(include).files) if include else []
        entries = (*StatementInbox(inbox).file_bodies(), *((sha256(raw).hexdigest(), raw) for raw in approved))
        files.extend((key, None if raw is None else b64encode(raw).decode("ascii")) for key, raw in entries)
        snapshot = _InboxSnapshot(files=tuple(dict.fromkeys(files)))
        body = snapshot.model_dump_json().encode()
        pin = Pin(id=_SNAPSHOT, version="1", sha256=sha256(body).hexdigest())
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.directory / pin.sha256
        with NamedTemporaryFile(dir=self.directory) as staging:
            staging.write(body)
            staging.flush()
            # Publish a complete file atomically; identical concurrent admissions are safe.
            try:
                target.hardlink_to(staging.name)
            except FileExistsError:
                pass
        self.resolve(pin)
        return {**state, "operator_inbox_ref": pin}

    def resolve(self, pin: Pin) -> _InboxSnapshot:
        if pin.id != _SNAPSHOT or pin.version != "1":
            raise ValueError("not an operator inbox snapshot pin")
        body = (self.directory / pin.sha256).read_bytes()
        if sha256(body).hexdigest() != pin.sha256:
            raise ValueError("operator inbox snapshot does not match its pin")
        return _InboxSnapshot.model_validate_json(body)
