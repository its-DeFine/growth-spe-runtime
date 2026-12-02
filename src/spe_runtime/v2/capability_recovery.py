"""Prepare the one expressly approved scout reply before resuming native fan-out."""

import argparse
import asyncio
import json
from copy import copy
from datetime import timedelta
from pathlib import Path

from temporalio.api.enums.v1 import EventType

from .execution import ActivityContext
from .native_state import decode
from .native_workflow import StepInput
from .provider_ledger import capability_admission
from .qualified_worker import Runtime


def prepare(runtime, step, *, scope, native_run, activity_id, admission_pin, call_id, fingerprint, summary=False):
    if (step.kind, step.step, step.binding, step.response) != ("opportunity", "capability_scout", admission_pin, None):
        raise ValueError("Native history does not contain the original admitted Capability input.")
    manifest = capability_admission(runtime.state, runtime.config.server.namespace, scope, call_id, admission_pin)
    ctx = ActivityContext(decode(step.context), scope, native_run, activity_id)
    if runtime.bound_admission(step, ctx) != manifest:
        raise ValueError("The historical step does not match the admitted Opportunity.")
    # Preserve normal prompt shaping, routing and private feedback. Do not commit new
    # activity output into the closed run. Only the provider ledger records the physical send.
    restricted = copy(runtime)
    billing = runtime.budget_port(manifest)
    guarded = copy(billing)
    guarded.ledger = copy(billing.ledger)
    restricted.budget_port = lambda _admission: guarded
    result = []

    def only_original(actual_scope, role, request, *, call_id: str, slot, **budget_scope):
        if (actual_scope, role, call_id, slot) != expected or result:
            raise ValueError("The recovery requested a different provider call.")
        answer = billing.ledger.call(actual_scope, role, request, call_id=call_id, slot=slot,
                                     require_replacement=fingerprint, **budget_scope)
        result.append(answer)
        return answer

    expected = (scope, "capability_scout", call_id, "primary")
    guarded.ledger.call = only_original
    outcome = restricted.handler().execute(step, ctx)
    if len(result) != 1:
        raise ValueError("No confirmed replacement reply. Inspect the existing ledger before continuing.")
    reply = result[0]
    if not summary:
        return reply.call.call_id
    rejected = outcome.get("scout_exclusions", ())
    return {
        "replacement_id": reply.call.call_id, "usage_state": reply.usage.tokens.state,
        "input_tokens": reply.usage.tokens.input_tokens, "output_tokens": reply.usage.tokens.output_tokens,
        "response_shape": ("malformed" if any(f.detail == "model response refused" for f in outcome.get("failures", ()))
                           else "parsed"),
        "admitted_ideas": len(outcome.get("scout_ideas", ())),
        "excluded_ideas": sum(row.disposition == "excluded" for row in rejected),
        "deferred_ideas": sum(row.disposition == "deferred" for row in rejected),
    }


async def run(args):
    runtime = Runtime(args.config)
    client = await runtime.config.server.connect()
    handle = client.get_workflow_handle(args.scope, run_id=args.native_run)
    history = await handle.fetch_history(rpc_timeout=timedelta(seconds=15))
    if not history.events or history.events[-1].event_type != EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED:
        raise ValueError("Prepare only from an already completed Opportunity history.")
    candidates = [event.activity_task_scheduled_event_attributes for event in history.events
                  if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                  and event.activity_task_scheduled_event_attributes.activity_type.name == "opportunity.capability_scout"]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one original Capability activity.")
    scheduled = candidates[0]
    step, = await client.data_converter.decode(scheduled.input.payloads, [StepInput])
    return prepare(runtime, step, scope=args.scope, native_run=args.native_run, activity_id=scheduled.activity_id,
                   admission_pin=args.opportunity_admission, call_id=args.call_id, fingerprint=args.fingerprint,
                   summary=args.summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Active admitted runtime configuration")
    parser.add_argument("--scope", required=True)
    parser.add_argument("--native-run", required=True)
    parser.add_argument("--opportunity-admission", required=True)
    parser.add_argument("--call-id", required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--summary", action="store_true", help="Print only usage and validated idea counts as JSON.")
    args = parser.parse_args()
    result = asyncio.run(run(args))
    print(json.dumps(result, sort_keys=True) if args.summary else result)


if __name__ == "__main__":
    main()
