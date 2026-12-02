"""Worker entry point for the tester's run-suite and SDK replay commands."""

import argparse
import asyncio
import os
from functools import partial
from pathlib import Path

from contracts import STAGES
from fixture_port import after_effect, before_desk
from metrics import PhoenixSink
from opentelemetry import trace
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.opentelemetry import (
    OpenTelemetryPlugin,
    ReplaySafeTracerProvider,
    create_tracer_provider,
)
from temporalio.worker import Replayer

from ab_fixture import effect, exhaust_spe, resolve
from ab_workflow import CycleStage, CycleV1, CycleV2
from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker, make_worker

WORKFLOWS_V1 = [CycleV1, CycleStage]
WORKFLOWS_V2 = [CycleV2, CycleStage]


def make_replayer(version: int) -> Replayer:
    workflows = WORKFLOWS_V1 if version == 1 else WORKFLOWS_V2
    if not isinstance(trace.get_tracer_provider(), ReplaySafeTracerProvider):
        trace.set_tracer_provider(create_tracer_provider())
    return Replayer(workflows=workflows, plugins=[OpenTelemetryPlugin()])


class CorrelateCycle(SpanProcessor):
    """Correlate the actual exported span with the Temporal execution."""

    def on_start(self, span, parent_context=None):
        logical_id = span.attributes.get("spe.run.id")
        if logical_id:
            span.set_attribute("spe.fixture.id", logical_id)
        if activity.in_activity() and (workflow_id := activity.info().workflow_id):
            parent, _, stage = workflow_id.rpartition("/")
            span.set_attribute("spe.run.id", parent if stage in STAGES else workflow_id)


def span_attributes(request):
    step, stage = request.step, request.metadata["stage"]
    if step.startswith("desk/"):
        label = step.replace("/", ":")
    elif step.startswith("reviewer"):
        label = f"reviewer:{stage}"
    elif step == "final_review":
        label = f"approval:{stage}"
    elif step == "commit_edition":
        label = f"commit:{stage}"
    else:
        label = f"{stage}:{step}"
    return {"spe.ab.step": label}


async def before(request):
    if request.step.startswith("desk/"):
        desk = request.step.split("/", 1)[1]
        await before_desk(desk, request.metadata["fault"])
        if desk == "spe" and exhaust_spe(Path(os.environ["SPE_AB_RUN_DIR"]), request.metadata):
            raise RuntimeError("SPE AB injected exhausted desk")


async def after(request, stage, approved):
    await after_effect(stage, approved, request.metadata["fault"])


async def main(args):
    if args.address != "127.0.0.1:7233":
        raise ValueError("The experiment uses its own loopback Temporal server")
    root = Path(os.environ["SPE_AB_RUN_DIR"])
    journal = ActivityJournal(root / "activity-journal.db")
    provider = create_tracer_provider()
    trace.set_tracer_provider(provider)
    provider.add_span_processor(CorrelateCycle())
    provider.add_span_processor(SimpleSpanProcessor(PhoenixSink()))
    tracer = provider.get_tracer("spe-native-temporal")
    handler = ActivityWorker(
        journal, {}, resolve=partial(resolve, root, journal, tracer), tracer=tracer, before=before,
        effect=effect, after=after, span_attributes=span_attributes,
    )
    client = await Client.connect(args.address, plugins=[OpenTelemetryPlugin()])
    try:
        await make_worker(client, args.task_queue, handler,
                          workflows=WORKFLOWS_V1 if args.version == 1 else WORKFLOWS_V2).run()
    finally:
        provider.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", required=True)
    parser.add_argument("--task-queue", required=True)
    parser.add_argument("--version", type=int, choices=(1, 2), required=True)
    asyncio.run(main(parser.parse_args()))
