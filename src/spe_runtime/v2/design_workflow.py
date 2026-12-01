"""Deterministic routes for the S3 design fixtures."""

import asyncio

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from .native_state import WorkflowState, decode
    from .routes import (
        CHIEF_TARGETS, DAY_TARGETS, FAILURE_TARGETS, GAP_TARGETS, INCENTIVE_TARGETS,
        ChiefOutcome, DayRoute, GapRoute, IncentiveFit,
    )
    from .skeleton import DESKS, SCOUTS, _evaluate_independent, _park_by_review, _wait_for_knowledge


async def run_design(run) -> None:
    choices = run.request.metadata or {}

    def route(name, default, table=None):
        value = choices.get(name, default)
        if table is not None and value in table:
            return table[value]
        return FAILURE_TARGETS.get(value, value)

    async def fanout(state, requests):
        updates = await asyncio.gather(*(run.activity(step, values=payload) for step, payload in requests))
        for update in updates:
            state.apply(decode(update))

    async def discover():
        await fanout(run.state, [(role, run.values) for role in SCOUTS])
        await run.step("synthesis_editor")

    async def evaluate(state):
        demand = run.activity("demand_reviewer", values=state.values)
        delivery = run.activity("delivery_reviewer", values=state.values)
        state.apply(decode(await run.activity("diagnose", values=state.values)))
        state.apply(decode(await run.activity("compare", values=state.values)))
        for update in await asyncio.gather(demand, delivery):
            state.apply(decode(update))
        if route("incentive_reviewer", IncentiveFit.VERIFIED_FIT, INCENTIVE_TARGETS) == "request_knowledge":
            state.apply(_wait_for_knowledge(state.values))
        state.apply(_evaluate_independent(state.values))

    async def review():
        await run.gates.wait("human_approval", {"review": "pending"})

    kind = run.request.kind
    if kind == "design_desk":
        await run.step("analyst")
    elif kind == "design_discover":
        await discover()
    elif kind == "design_incentive":
        await run.sequence("diagnose", "compare")
    elif kind == "design_evaluate":
        await evaluate(run.state)
    elif kind == "design_knowledge":
        if (route("admit_run", "fetch_source") != "fetch_source"
                or route("fetch_source", "route_day") != "route_day"
                or route("route_day", DayRoute.REPORT, DAY_TARGETS) not in {"draft_report", "draft_partial_report"}):
            return
        payload = {"gaps": tuple(run.values.get("gaps") or ())}
        await fanout(run.state, [("analyst", payload) for _ in DESKS])
        while route("desk", "join_desks") == "join_desks":
            await review()
            target = route("record_review", ChiefOutcome.ACCEPT, CHIEF_TARGETS)
            if target == "desk":
                await fanout(run.state, [("analyst", payload)])
            elif target != "request_review":
                return
    elif kind == "design_opportunity":
        if (route("admit_run", "bind_reviewed") != "bind_reviewed"
                or route("bind_reviewed", "discover") != "discover"):
            return
        await discover()
        if route("discover", "evaluate_candidate") != "evaluate_candidate":
            return
        candidates = run.values.get("candidates") or (None,)
        for candidate in candidates:
            payload = {"bundle": run.values["bundle"]}
            if candidate is not None:
                payload["candidate"] = candidate
            evaluation = WorkflowState("design_evaluate", payload)
            await evaluate(evaluation)
            run.state.apply(evaluation.output())
        if route("evaluate_candidate", "seal_proposal") not in {"seal_proposal", "request_knowledge"}:
            return
        while True:
            await review()
            target = route("record_review", "route_chief")
            if target != "request_review":
                break
        if target == "route_chief" and route("route_chief", ChiefOutcome.ACCEPT, CHIEF_TARGETS) == "park_candidate":
            run.state.apply(_park_by_review(run.values))
    else:
        target = route("route_gap", GapRoute.CONTINUE, GAP_TARGETS)
        while target in ("request_knowledge", "request_review"):
            if target == "request_review":
                await review()
                target = route("record_review", "route_gap")
            elif route("request_knowledge", "desk") == "desk":
                gaps = run.values.get("gaps") or (None,)
                await fanout(run.state, [("analyst", {"gaps": (gap,)} if gap else {}) for gap in gaps])
                target = route("desk", "join_returns")
            else:
                return
            if target in ("route_gap", "join_returns"):
                target = route("route_gap", GapRoute.CONTINUE, GAP_TARGETS)
        if target == "commit_continuation" and route("commit_continuation", "end") == "request_knowledge":
            gaps = run.values.get("gaps") or (None,)
            await fanout(run.state, [("analyst", {"gaps": (gap,)} if gap else {}) for gap in gaps])
