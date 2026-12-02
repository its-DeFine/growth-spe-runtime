"""Bind the formal Knowledge form to its saved desk proposals and choices."""

from dataclasses import asdict, dataclass
from pathlib import Path

from ..contracts import digest
from .claim_preview import DRAFT_NAME, DraftChoice, desk_proposals, read_draft


@dataclass(frozen=True)
class DeskReviewRow:
    id: str
    desk: str
    statement: str
    source: str
    source_check: tuple[str, ...]
    selected: bool | None
    comment: str


@dataclass(frozen=True)
class DeskReview:
    digest: str
    rows: tuple[DeskReviewRow, ...]


def formal_desk_choices(state: Path, *, scope: str, cycle: str, draft_path: Path | None = None) -> DeskReview:
    try:
        draft = read_draft(draft_path if draft_path is not None else state / DRAFT_NAME)
    except FileNotFoundError:
        draft = None
    saved = draft.desk_choices if draft else {}
    annotated = {key for key, row in saved.items() if row.selected is not None or row.comment}
    if draft is not None and (draft.scope != scope or draft.cycle != cycle):
        if annotated:
            raise ValueError(f"{len(annotated)} saved desk choices or comments belong to a different scope or cycle.")
        saved = {}
    proposals, checks = desk_proposals(state, cycle, saved, retain_saved_keys=True)
    if unmatched := annotated - proposals.keys():
        raise ValueError(f"{len(unmatched)} saved desk choices or comments have no matching proposal in this cycle.")
    rows = []
    for key, (desk, fact) in proposals.items():
        choice = saved.get(key, DraftChoice())
        rows.append(DeskReviewRow(key, desk, fact.statement, fact.source, checks.source_notes(key),
                                  choice.selected, choice.comment))
    stamp = digest([scope, cycle, draft.model_dump(mode="json") if draft else None, [asdict(row) for row in rows]])
    return DeskReview(stamp, tuple(rows))
