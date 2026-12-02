"""Dated rule checks and a fan-in boundary for Opportunity challenges."""

from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from datetime import date
from json import dumps
from typing import Any, get_args

from opentelemetry.trace import Tracer
from pydantic import Field, TypeAdapter, model_validator

from ..contracts import digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import ID, Closed, Context, Time
from .interfaces import (
    ChallengeRecord,
    ChallengeUpdate,
    LeverComparison,
    LeverKind,
    OpportunityState,
    ScoutIdea,
)
from .model_port import CostGateClosed, MeteredCallPort
from .routes import FailureRoute
from .state import Failure

LEVERS: frozenset[LeverKind] = frozenset(get_args(LeverKind))


class DatedRule(Closed):
    id: ID
    date: date
    lever: LeverKind
    text: str


class DatedRules(Closed):
    as_of: Time
    rules: tuple[DatedRule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_snapshot(self) -> DatedRules:
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError("rule IDs must be unique")
        if any(rule.date > self.as_of.date() for rule in self.rules):
            raise ValueError("a rule cannot postdate its snapshot")
        if {rule.lever for rule in self.rules} != LEVERS:
            raise ValueError("the snapshot must cover all four levers")
        return self


_COMPARISONS = TypeAdapter(tuple[LeverComparison, ...])


def challenger_request(scout: ScoutIdea, rules: DatedRules) -> dict[str, Any]:
    task = ("Compare all four levers using the dated rules and pinned evidence. Also return challenge: "
            "the strongest counter_reason, evidence pins, response and outcome for this idea_id.")
    if scout.research_test and not scout.evidence:
        task = ("This is a conditional research question with no verified fact pins. Compare the four levers "
                "under the dated rules; use unknown and empty evidence where unsupported. Omit challenge "
                "because there is no verified fact pin for a counterclaim.")
    return {
        "task": task,
        "scout": scout.model_dump(mode="json"),
        "rules": rules.model_dump(mode="json"),
    }


def _group_failure(
    scout: ScoutIdea, rows: list[LeverComparison] | tuple[LeverComparison, ...], rules: DatedRules
) -> FailureRoute | None:
    if any(row.idea_id != scout.idea.id for row in rows):
        return FailureRoute.SUBJECT_MISMATCH
    if len(rows) != len(LEVERS) or {row.lever for row in rows} != LEVERS:
        return FailureRoute.UNSETTLED_GAP
    rule_levers = {rule.id: rule.lever for rule in rules.rules}
    if any(
        row.rules_as_of != rules.as_of
        or not row.rule_ids
        or any(rule_levers.get(rule_id) != row.lever for rule_id in row.rule_ids)
        or not set(row.evidence) <= set(scout.evidence)
        for row in rows
    ):
        return FailureRoute.LOOKUP_REFUSED
    return None


def _input_failure(
    scout: ScoutIdea, state: OpportunityState, context: Context, rules: DatedRules
) -> FailureRoute | None:
    if scout.world_digest != state.get("world_digest"):
        return FailureRoute.PIN_MISMATCH
    if rules.as_of > context.cutoff:
        return FailureRoute.LOOKUP_REFUSED
    return None


def challenge(
    state: OpportunityState,
    *,
    context: Context,
    model_port: MeteredCallPort,
    rules: DatedRules,
    tracer: Tracer | None = None,
) -> ChallengeUpdate:
    """Record one metered challenger result group (or a typed refusal) per idea."""
    comparisons, challenges, failures, usage = [], [], [], []
    span = tracer.start_as_current_span("opportunity.challenger") if tracer else nullcontext()
    with span:
        for scout in state.get("shortlist", ()):
            idea_id = scout.idea.id
            route = _input_failure(scout, state, context, rules)
            if route is None:
                call_id = "challenger:" + digest([context.run_id, "challenger", idea_id, 1])
                try:
                    reply = model_port.call(
                        "challenger", challenger_request(scout, rules), call_id=call_id, slot="primary"
                    )
                except CostGateClosed as exc:
                    if exc.usage is not None:
                        usage.append(exc.usage)
                    route = FailureRoute.MODEL_UNCERTAIN
                except Exception:  # noqa: BLE001 - adapter failures have no shared exception type.
                    # The adapter may have run; do not retry an uncertain effect.
                    route = FailureRoute.MODEL_UNCERTAIN
                else:
                    usage.append(reply.usage)
                    try:
                        rows = _COMPARISONS.validate_json(dumps(reply.output["comparisons"]), strict=True)
                    except (KeyError, ValueError, TypeError):
                        route = FailureRoute.MODEL_UNCERTAIN
                    else:
                        route = _group_failure(scout, rows, rules)
                        if route is None:
                            comparisons.extend(rows)
                            if "challenge" in reply.output:
                                try:
                                    record = ChallengeRecord.model_validate_json(
                                        dumps(reply.output["challenge"])
                                    )
                                    if not _grounded_challenge(record, scout):
                                        raise ValueError("challenge does not cite this idea and its evidence")
                                except (ValueError, TypeError):
                                    route = FailureRoute.LOOKUP_REFUSED
                                else:
                                    challenges.append(record)
            if route is not None:
                failures.append(Failure(route=route, node="challenger", detail=idea_id))
    return {
        "comparisons": tuple(comparisons),
        "challenges": tuple(challenges),
        "usage": tuple(usage),
        "failures": tuple(failures),
    }


def _grounded_challenge(record: ChallengeRecord, scout: ScoutIdea) -> bool:
    return (
        record.idea_id == scout.idea.id
        and bool(record.counter_reason.strip() and record.response.strip())
        and set(record.evidence) <= set(scout.evidence)
    )


def comparison_failures(
    state: OpportunityState, *, context: Context, rules: DatedRules
) -> tuple[Failure, ...]:
    """Fail closed on incomplete, conflicting or ungrounded comparison groups."""
    by_idea: dict[str, list[LeverComparison]] = defaultdict(list)
    for row in state.get("comparisons", ()):
        by_idea[row.idea_id].append(row)

    shortlist = state.get("shortlist", ())
    failures = []
    if by_idea.keys() - {scout.idea.id for scout in shortlist}:
        failures.append(
            Failure(route=FailureRoute.SUBJECT_MISMATCH, node="challenge_join", detail="unshortlisted idea")
        )
    refused = {failure.detail for failure in state.get("failures", ()) if failure.node == "challenger"}
    for scout in shortlist:
        idea_id = scout.idea.id
        if idea_id in refused:
            continue  # Preserve the challenger's more specific route.
        route = _input_failure(scout, state, context, rules) or _group_failure(scout, by_idea[idea_id], rules)
        if route is not None:
            failures.append(Failure(route=route, node="challenge_join", detail=idea_id))
    return tuple(failures)


def challenge_join(state: OpportunityState, *, context: Context, rules: DatedRules) -> ChallengeUpdate:
    return {"failures": comparison_failures(state, context=context, rules=rules)}


def build_challenger_graph(
    rules: DatedRules, model_port: MeteredCallPort, *, tracer: Tracer | None = None
) -> Workload:
    """Run the challenger before its comparison join, with separate checkpoints."""
    def challenger(state: OpportunityState, runtime: Runtime) -> ChallengeUpdate:
        return challenge(state, context=runtime.context, model_port=model_port, rules=rules, tracer=tracer)

    join = build_lever_join(rules)
    return Workload("challenger", OpportunityState, {"challenger": challenger, **join.steps},
                    output=ChallengeUpdate)


def build_lever_join(rules: DatedRules) -> Workload:
    def join(state: OpportunityState, runtime: Runtime) -> ChallengeUpdate:
        return challenge_join(state, context=runtime.context, rules=rules)

    return Workload("lever_join", OpportunityState, {"challenge_join": join}, output=ChallengeUpdate)
