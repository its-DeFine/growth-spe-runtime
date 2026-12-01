"""JSON wire contracts for the shared SPE suite (v1). No runtime dependency."""
from typing import Literal

from typing_extensions import TypedDict

WORKFLOW = "spe.ab.cycle"
STATE_QUERY = "state"
APPROVAL_SIGNAL = "review"
DESKS = ("livepeer", "world_technology", "market_competitor", "spe")
STAGES = ("edition", "triage", "plan")

Stage = Literal["edition", "triage", "plan"]
Day = Literal["report", "quiet", "partial", "unavailable"]
Decision = Literal["approve", "reject", "change"]
Fault = Literal["none", "retry_once", "timeout_once", "hold_desks", "crash_after_effect"]


class WorkflowInput(TypedDict):
    schema: Literal["spe.ab.input.v1"]
    fixture_id: str
    operation_id: str
    day: Day
    fault: Fault


class ApprovalRequest(TypedDict):
    stage: Stage
    binding: dict
    reviewer_findings: list[dict]


class Approval(TypedDict):
    delivery_id: str
    stage: Stage
    decision: Decision
    envelope_json: str


class WorkflowState(TypedDict):
    schema: Literal["spe.ab.state.v1"]
    version: Literal[1, 2]
    phase: Literal["running", "waiting_review", "completed", "cancelled", "failed"]
    day_route: str | None
    review: ApprovalRequest | None
    committed: dict[Stage, str]


class Artifact(TypedDict):
    kind: str
    body: dict
    sha256: str


class WorkflowOutput(TypedDict):
    schema: Literal["spe.ab.output.v1"]
    version: Literal[1, 2]
    day_route: str
    decision: Decision | None
    route: str | None
    artifacts: dict[Stage, Artifact]
    committed: dict[Stage, str]
    criteria: dict[str, str]
    plan_schema_valid: bool
    plan_rows: list[dict]
    failures: list[dict]
