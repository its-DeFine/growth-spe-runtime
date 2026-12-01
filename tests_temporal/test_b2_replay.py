"""Replay the retained flat histories and the pinned reference parent and children."""

import asyncio
import json
import tarfile
from pathlib import Path

from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from ab_workflow import CycleStage, CycleV2

CORPUS = Path(__file__).parent / "fixtures" / "b2-histories.tar.gz"


def test_sdk_replays_every_retained_flat_history_and_the_new_tree():
    async def replay():
        verified = {"flat": 0, "current": 0}
        replayer = Replayer(workflows=[CycleV2, CycleStage])
        with tarfile.open(CORPUS, "r:gz") as archive:
            for row in archive:
                if not row.isfile():
                    continue
                group, filename = row.name.split("/")
                with archive.extractfile(row) as stream:
                    data = json.load(stream)
                workflow_id = data["events"][0]["workflowExecutionStartedEventAttributes"]["workflowId"]
                history = WorkflowHistory.from_json(workflow_id, data)
                has_children = any(
                    e.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED for e in history.events
                )
                assert has_children == (group == "current" and filename.endswith("v2-new.history.json"))
                await replayer.replay_workflow(history)
                verified[group] += 1
        assert verified == {"flat": 26, "current": 4}

    asyncio.run(replay())
