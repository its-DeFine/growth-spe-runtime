"""Canonical text for the two review rubrics used by the live stages."""

from ..contracts import digest
from .contracts import Pin


EVIDENCE_CRITERIA = "Check source support, missing evidence, provenance and contradictions."
OPPORTUNITY_CRITERIA = {
    "G1": "grounded",
    "G2": "charter goal",
    "G3": "feasible",
    "G4": "testable with stop rule",
    "G5": "inside limits",
    "G6": "challenged",
}

EVIDENCE_RUBRIC = Pin(id="evidence-review", version="1", sha256=digest(EVIDENCE_CRITERIA))
OPPORTUNITY_RUBRIC = Pin(id="spe.rubric.v1", version="1", sha256=digest(OPPORTUNITY_CRITERIA))
