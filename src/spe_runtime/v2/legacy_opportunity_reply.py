"""Original model wire contract for resuming pre-v1 admissions and their paid reply ledger."""

from typing import Annotated

from pydantic import Field, StringConstraints

from .contracts import ID, ID_MAX, Closed, Hash, Pin, is_none
from .interfaces import ProposedTerms


ResearchText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=ID_MAX)]


class ResearchTest(Closed):
    """A hypothesis and private, no-spend test based on one selected Knowledge lead."""

    lead_id: Hash
    hypothesis: ResearchText
    missing_evidence: ResearchText
    free_test: ResearchText
    stop_rule: ResearchText


class ScoutIdea(Closed):
    idea: Pin
    world_digest: Hash
    evidence: tuple[Pin, ...]
    research_test: ResearchTest | None = Field(default=None, exclude_if=is_none)


class _ScoutReply(Closed):
    ideas: tuple[ScoutIdea, ...]


class _EditorReply(Closed):
    idea_ids: tuple[ID, ...]
    proposed_terms: dict[ID, ProposedTerms] = {}
