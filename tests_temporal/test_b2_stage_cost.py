"""Stage costs survive Activity boundaries, retries and concurrent desk admission."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest
from opentelemetry.trace import get_tracer
from temporalio.common import RawValue
from temporalio.testing import ActivityEnvironment

pytest.importorskip("fixture_port")
import ab_fixture
from ab_model import StageModelPort
from spe_runtime.v2.evaluation import CostCeiling
from spe_runtime.v2.model_port import CostGateClosed, CostPolicy, FixtureAdapter
from spe_runtime.v2.native_state import WorkflowState, decode, encode
from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker
from spe_runtime.v2.native_workflow import StepInput, activity_presentation
from spe_runtime.v2.routes import FailureRoute

CAP = CostCeiling(amount=Decimal("1.00"), currency="USD")
QUOTE = CostCeiling(amount=Decimal("0.60"), currency="USD")
POLICY = CostPolicy(per_run_cap=CAP, monthly_cap=CAP)
FIXTURES = Path(__file__).parents[1] / "tests/fixtures/s11/model_fixtures.json"


class PricedTape:
    """Replay the recorded reviewer output with synthetic USD usage."""

    kind = "provider"

    def __init__(self, price="0.60", tape=None):
        self.tape = tape if tape is not None else FixtureAdapter.from_file(FIXTURES)
        self.price = Decimal(price)
        self.calls = []

    def invoke(self, call, request):
        self.calls.append(call.call_id)
        result = self.tape.invoke(call, request)
        cost = result.usage.cost.model_copy(update={"amount": self.price, "currency": "USD"})
        return result.model_copy(update={"usage": result.usage.model_copy(update={"cost": cost})})


def call(port, call_id):
    return port.call("reviewer", {"edition": "e-1"}, call_id=call_id)


def test_separate_activity_ports_share_the_stage_ceiling(tmp_path):
    tape = PricedTape()
    ledger = tmp_path / "edition.db"

    def step(call_id):
        port = StageModelPort(ledger, tape, policy=POLICY, max_call_cost=QUOTE)
        try:
            return call(port, call_id)
        except CostGateClosed as error:
            assert error.where == "before the call"
            assert error.codes == ["projected_cost_above_ceiling"]
            return None

    with ThreadPoolExecutor(2) as pool:
        replies = [result for result in pool.map(step, ("desk", "review")) if result]
    (accepted,) = replies
    assert tape.calls == [accepted.call.call_id]
    assert step(accepted.call.call_id) == accepted
    assert tape.calls == [accepted.call.call_id]
    next_stage = StageModelPort(tmp_path / "triage.db", tape, policy=POLICY, max_call_cost=QUOTE)
    assert call(next_stage, "review").usage.cost.amount == Decimal("0.60")


def test_postflight_refusal_retains_the_charge_across_activities(tmp_path):
    tape = PricedTape("1.10")
    ledger = tmp_path / "edition.db"
    for _ in range(2):
        restarted = StageModelPort(ledger, tape, policy=POLICY, max_call_cost=QUOTE)
        with pytest.raises(CostGateClosed) as after:
            call(restarted, "same")
        assert after.value.where == "after the call"
        assert after.value.codes == ["cost_above_ceiling"]
        assert after.value.usage.cost.amount == Decimal("1.10")
    with pytest.raises(CostGateClosed) as before:
        call(restarted, "next")
    assert before.value.where == "before the call"
    assert tape.calls == ["same"]


def test_provider_requires_a_quote_before_invocation(tmp_path):
    tape = PricedTape()
    with pytest.raises(CostGateClosed) as error:
        call(StageModelPort(tmp_path / "edition.db", tape, policy=POLICY), "review")
    assert error.value.codes == ["call_cost_bound_unset"]
    assert not tape.calls


@pytest.mark.parametrize(("budget", "allow_second"), [("1.00", False), ("1.20", True)])
def test_activity_resolver_shares_edition_budget(tmp_path, monkeypatch, budget, allow_second):
    tape = PricedTape(tape=ab_fixture.recorded_model("report"))
    monkeypatch.setattr(ab_fixture, "recorded_model", lambda _day: tape)
    ceiling = CostCeiling(amount=Decimal(budget), currency="USD")
    policy = CostPolicy(per_run_cap=ceiling, monthly_cap=ceiling)
    journal = ActivityJournal(tmp_path / "activity-journal.db")
    tracer = get_tracer(__name__)
    worker = ActivityWorker(journal, {}, resolve=partial(
        ab_fixture.resolve, tmp_path, journal, tracer, model_policy=policy, max_call_cost=QUOTE,
    ))
    env = ActivityEnvironment()
    metadata = {
        "schema": "spe.ab.input.v1", "fixture_id": "s13c-lp-01",
        "operation_id": "priced-edition", "day": "report", "fault": "none", "stage": "edition",
    }

    async def step(kind, name, values, context=None):
        request = StepInput("edition", kind, name, encode(values), context, metadata=metadata)
        activity_type, _ = activity_presentation(request)
        env.info = replace(env.info, workflow_id="priced-edition/edition",
                           activity_id=name, activity_type=activity_type)
        raw = RawValue(env.payload_converter.to_payload(request))
        return decode(await env.run(worker.named_step, [raw]))

    async def edition():
        prepared = await step("cycle", "prepare/edition", {})
        state = WorkflowState("knowledge", prepared["state"])
        context = encode(prepared["context"])
        for name in ("load_and_fetch", "operator_intake", "route_day"):
            state.apply(await step("knowledge", name, state.values, context))
        first = await step("knowledge", "desk/livepeer", state.values, context)
        second = await step("knowledge", "desk/world_technology", state.values, context)
        return first, second

    first, second = asyncio.run(edition())
    (usage,) = first["usage"]
    assert usage.cost.amount == Decimal("0.60")
    assert first["desk_results"]
    if allow_second:
        (usage,) = second["usage"]
        assert usage.cost.amount == Decimal("0.60")
        assert second["desk_results"]
        assert len(tape.calls) == 2
    else:
        assert len(tape.calls) == 1, "The second step reached the priced adapter"
        assert not second.get("usage")
        (failure,) = second["failures"]
        assert (failure.route, failure.detail) == (FailureRoute.MODEL_UNCERTAIN, "world_technology")
