"""Loopback client for one-shot hosts and fixture CLIs."""

import asyncio
import os
from contextlib import asynccontextmanager
from hashlib import sha256

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from .native_state import decode
from .native_worker import ActivityJournal, ActivityWorker, make_worker, start_workload
from .native_workflow import Response, SPEWorkflow


@asynccontextmanager
async def local_worker(journal_path, bindings):
    address = os.environ.get("SPE_TEMPORAL_ADDRESS", "127.0.0.1:7233")
    host, _, port = address.rpartition(":")
    if host != "127.0.0.1" or not port.isdecimal():
        raise ValueError("SPE requires a local Temporal dev server")
    client = await Client.connect(address)
    scope = sha256(str(journal_path.resolve()).encode()).hexdigest()[:24]
    queue = f"spe-local-{scope}"
    worker = make_worker(client, queue, ActivityWorker(ActivityJournal(journal_path), bindings))
    async with worker:
        yield client, queue


async def snapshot(handle):
    async with asyncio.timeout(30):
        while True:
            description = await handle.describe()
            if description.status is not WorkflowExecutionStatus.RUNNING:
                return decode(await handle.result()), None
            try:
                gate = await handle.query(SPEWorkflow.pending)
                if gate is not None:
                    return decode(await handle.query(SPEWorkflow.state)), gate
            except RPCError as exc:
                if exc.status != RPCStatusCode.FAILED_PRECONDITION:
                    raise
            await asyncio.sleep(.025)


async def existing(client, workflow_id):
    handle = client.get_workflow_handle(workflow_id)
    try:
        await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        raise
    return handle


async def open_workload(client, queue, workflow_id, binding, workload, state, context=None):
    try:
        return await start_workload(client, queue, workflow_id, binding, workload, state, context=context)
    except WorkflowAlreadyStartedError:
        return client.get_workflow_handle(workflow_id)


async def respond(handle, gate, body):
    endpoint = {
        "human_approval": SPEWorkflow.human_approval,
        "knowledge_return": SPEWorkflow.knowledge_return,
        "reviewer": SPEWorkflow.reviewer,
    }[gate.channel]
    await handle.execute_update(endpoint, Response(gate.token, body), id=gate.token)
    async with asyncio.timeout(30):
        while True:
            result, next_gate = await snapshot(handle)
            if next_gate is None or next_gate.token != gate.token:
                return result, next_gate
            await asyncio.sleep(.025)


async def draft(journal_path, workload, state, context):
    async with local_worker(journal_path, {workload.kind: workload}) as (client, queue):
        workflow_id = f"{queue}/{context.thread_id}"
        handle = await open_workload(client, queue, workflow_id, workload.kind, workload, state, context)
        values, pending = await snapshot(handle)
        return values, [pending.payload] if pending else []
