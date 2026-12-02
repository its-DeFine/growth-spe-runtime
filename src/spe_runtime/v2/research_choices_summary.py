"""Bind the formal Knowledge form to its saved desk proposals and choices."""

from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import StringConstraints, ValidationError, field_validator

from ..contracts import digest
from .claim_preview import DRAFT_NAME, DraftChoice, citation_tokens, desk_proposals, read_draft
from .contracts import Closed, Hash
from .public_search import _eligible_url

Category = Literal["Research papers", "Competitor news", "GPU market"]
WORLD_DESKS = {"Research papers": "world_technology", "Competitor news": "market_competitor",
               "GPU market": "market_competitor"}
ArticleText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class WorldArticle(Closed):
    category: Category
    title: ArticleText
    url: Annotated[str, StringConstraints(max_length=1000)]
    date: date
    claim: ArticleText
    relevance: ArticleText
    limitation: ArticleText

    @field_validator("url")
    @classmethod
    def public_link(cls, value):
        if not _eligible_url(value):
            raise ValueError("A public HTTPS article link is required.")
        return value


class WorldResearch(Closed):
    cycle: str
    scope: Hash
    items: tuple[WorldArticle, ...]

    @classmethod
    def for_review(cls, state, cycle, scope):
        if cycle is None:
            return None
        if not cycle or Path(cycle).name != cycle or cycle in {".", ".."}:
            raise ValueError("Invalid world research cycle.")
        try:
            packet = cls.model_validate_json((state / "world-research" / f"{cycle}.json").read_bytes())
        except FileNotFoundError:
            return None
        except ValidationError:
            raise ValueError("The world research file has an invalid article, date, link, or scope.") from None
        if packet.cycle != cycle or packet.scope != scope:
            raise ValueError("The world research file belongs to a different scope or cycle.")
        return packet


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
    articles: dict[str, WorldArticle] | None = None


def formal_desk_choices(state: Path, *, scope: str, cycle: str, draft_path: Path | None = None,
                        pinned_items=()) -> DeskReview:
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
    stamp = [scope, cycle, draft.model_dump(mode="json") if draft else None, [asdict(row) for row in rows]]
    packet = WorldResearch.for_review(state, cycle, scope)
    if packet is None:
        return DeskReview(digest(stamp), tuple(rows))

    # Keep every existing review ID. Only omit new copies of the same claim with the same single source.
    known = [(row.statement, {token for token, url in citation_tokens(row.source) if url}) for row in rows]
    known.extend((item.description.removesuffix(" (supported)"), {url for _, url in item.source_links})
                 for item in pinned_items)
    seen = {(" ".join(claim.split()), url) for claim, urls in known if len(urls) == 1 for url in urls}
    articles = {}
    for item in packet.items:
        identity = (" ".join(item.claim.split()), item.url)
        if identity in seen:
            continue
        seen.add(identity)
        key = digest(["world-research", cycle, scope, *identity])
        articles[key] = item
        notes = (f"{item.category} · {item.date.isoformat()}", f"Why it matters: {item.relevance}",
                 f"Limit: {item.limitation}")
        rows.append(DeskReviewRow(key, WORLD_DESKS[item.category], item.claim, item.url, notes, None, ""))
    stamp.append(["world-research", [item.model_dump(mode="json") for item in articles.values()]])
    return DeskReview(digest(stamp), tuple(rows), articles)
