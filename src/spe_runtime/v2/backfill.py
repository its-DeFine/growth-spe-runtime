"""S19 source rights (Q13) and cursor backfill on fixtures (engineering/S19.md).

Design and fixture implementation only. Nothing here fetches, sleeps or schedules. A page
source is any object that implements ``PageSource``; tests supply ``FixturePager``. The live
adapters (``public_sources``, ``sources``) are not imported: they gain a ``PageSource`` wrapper
in a later step, after the source/data rights owner attests each source (Q13).

Rules:
- Storage needs ``may_store == "yes"`` and a ``checked_at`` time that is not in the future.
  Unknown rights (any ``unknown`` value, no check time) refuse storage of the whole page.
- ``may_quote``, ``may_publish`` and ``attribution`` travel with each stored record, so a
  later writer can refuse a quote or a publication; storage permission grants neither.
- Backfill resumes from the last committed cursor. A record is stored once per
  (source, record_id, version); a page that repeats a record does not duplicate it.
- A cursor that repeats the current or an earlier cursor is refused, so a broken source
  cannot loop. Cursors stay opaque; the runtime never orders them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from ..contracts import digest
from .contracts import ID, Closed, NonNegInt, Time

Tri = Literal["yes", "no", "unknown"]

RIGHTS_CODES: tuple[str, ...] = (
    "rights_check_in_future",
    "rights_not_checked",
    "rights_source_mismatch",
    "rights_store_denied",
    "rights_store_unknown",
)


class SourceRights(Closed):
    """One source-rights record (Q13). ``unknown`` is the honest default, never ``yes``."""

    source_id: ID
    licence: ID | None = None  # licence name or terms URL; None = not known
    may_store: Tri = "unknown"
    may_quote: Tri = "unknown"
    may_publish: Tri = "unknown"
    attribution: ID | None = None
    checked_at: Time | None = None
    checked_by: ID | None = None  # the source/data rights owner who attested


def storage_refusals(rights: SourceRights, source_id: str, now: datetime) -> list[str]:
    """Sorted refusal codes for storing records of ``source_id``; empty = may store."""
    codes = set()
    if rights.source_id != source_id:
        codes.add("rights_source_mismatch")
    if rights.may_store == "unknown":
        codes.add("rights_store_unknown")
    elif rights.may_store == "no":
        codes.add("rights_store_denied")
    if rights.checked_at is None or rights.checked_by is None:
        codes.add("rights_not_checked")
    elif rights.checked_at > now:
        codes.add("rights_check_in_future")
    return sorted(codes)


class RightsRefused(PermissionError):
    def __init__(self, source_id: str, codes: list[str]):
        super().__init__(f"{source_id}: storage refused: {', '.join(codes)}")
        self.source_id = source_id
        self.codes = codes


class SourceRecord(Closed):
    record_id: ID
    version: NonNegInt
    text: str
    url: ID | None = None


class Page(Closed):
    records: tuple[SourceRecord, ...]
    next_cursor: ID | None  # None = no more pages


class PageSource(Protocol):
    source_id: str

    def page(self, cursor: str | None, limit: int) -> Page: ...


@dataclass
class FixturePager:
    """Offline page source over a fixed record list. Cursor = opaque string of an offset.

    ``overlap`` repeats that many records of the previous page, like sources that page by
    time stamp; ``fail_after`` raises after that many page calls, to test resume.
    """

    source_id: str
    records: Sequence[dict]
    overlap: int = 0
    fail_after: int | None = None
    calls: int = 0

    def page(self, cursor: str | None, limit: int) -> Page:
        if self.fail_after is not None and self.calls >= self.fail_after:
            raise ConnectionError("fixture interruption")
        self.calls += 1
        start = int(cursor) if cursor is not None else 0
        begin = max(0, start - self.overlap) if cursor is not None else 0
        chunk = self.records[begin : start + limit]
        end = start + limit
        return Page(
            records=tuple(SourceRecord(**row) for row in chunk),
            next_cursor=str(end) if end < len(self.records) else None,
        )


@dataclass
class BackfillState:
    """Committed progress. A store writes ``stored`` and ``cursor`` in one transaction."""

    source_id: str
    cursor: str | None = None
    done: bool = False
    stored: dict[tuple[str, int], dict] = field(default_factory=dict)
    pages: int = 0
    repeats_skipped: int = 0
    seen_cursors: set[str] = field(default_factory=set)


def backfill(
    source: PageSource,
    rights: SourceRights,
    state: BackfillState,
    now: datetime,
    *,
    limit: int = 50,
    max_pages: int = 100,
) -> BackfillState:
    """Read pages from ``state.cursor`` and store each new record version once.

    Rights are checked before the first page is read: unknown rights store nothing.
    Each page is committed (records + cursor) only after it is fully accepted, so an
    interruption resumes at the last committed cursor with no duplicate and no gap.
    """
    if state.source_id != source.source_id:
        raise ValueError("state belongs to another source")
    codes = storage_refusals(rights, source.source_id, now)
    if codes:
        raise RightsRefused(source.source_id, codes)
    if not 1 <= limit <= 1000 or max_pages < 1:
        raise ValueError("bounded page limit required")
    for _ in range(max_pages):
        if state.done:
            break
        page = source.page(state.cursor, limit)
        if page.next_cursor is not None and (
            page.next_cursor == state.cursor or page.next_cursor in state.seen_cursors
        ):
            raise ValueError("cursor did not advance")
        staged: dict[tuple[str, int], dict] = {}
        repeats = 0
        for record in page.records:
            key = (record.record_id, record.version)
            if key in state.stored or key in staged:
                repeats += 1
                continue
            staged[key] = {
                "source_id": source.source_id,
                "record_id": record.record_id,
                "version": record.version,
                "url": record.url,
                "text_sha256": digest(record.text),
                "text": record.text,
                "may_quote": rights.may_quote,
                "may_publish": rights.may_publish,
                "attribution": rights.attribution,
                "rights_digest": digest(rights.model_dump(mode="json")),
            }
        # commit point: records and cursor together
        state.stored.update(staged)
        state.repeats_skipped += repeats
        if state.cursor is not None:
            state.seen_cursors.add(state.cursor)
        state.cursor = page.next_cursor if page.next_cursor is not None else state.cursor
        state.done = page.next_cursor is None
        state.pages += 1
    return state
