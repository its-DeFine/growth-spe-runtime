"""Deterministic scheduled edition workflow; only the activity accesses private state."""

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ApplicationError

DAILY = "spe.edition-clock.v1"
ADVANCE = "spe.advance-edition.v1"
UPDATE = "spe.edition-update.v2"


@workflow.defn(name=DAILY)
class EditionClock:
    @workflow.signal(name="spe.edition-milestone.v1")
    def milestone(self, stage: str, operation: str) -> None:
        if stage in ("knowledge", "opportunity", "plan") and operation in (
            "source_collection", "source_selection", "source_discovery", "world_research",
            "stage_workflow", "awaiting_owner_review",
        ):
            workflow.set_current_details(f"{stage.title()} · {operation.replace('_', ' ')}")

    @workflow.signal(name=UPDATE)
    def edition_update(self, summary: str) -> None:
        workflow.set_current_details(summary)

    @workflow.run
    async def run(self, anchor: str) -> dict:
        attributes = workflow.info().typed_search_attributes
        slot = attributes.get(SearchAttributeKey.for_datetime("TemporalScheduledStartTime"))
        if slot is None:
            raise ApplicationError("The edition clock requires a Temporal Schedule slot.", non_retryable=True)
        start = datetime.fromisoformat(anchor)
        elapsed = slot - start
        if elapsed.days < 0 or elapsed.days % 3:
            return {"status": "between_editions", "slot": slot.isoformat()}
        window = start + timedelta(days=elapsed.days)
        return await workflow.execute_activity(
            ADVANCE, args=[slot.isoformat(), window.isoformat()],
            start_to_close_timeout=timedelta(days=3650), heartbeat_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), maximum_attempts=3),
        )
