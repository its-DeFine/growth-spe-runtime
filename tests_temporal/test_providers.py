"""All transport responses are recorded stand-ins; no subprocess or HTTP model call."""

import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from temporalio.testing import ActivityEnvironment

from spe_runtime.contracts import digest
from spe_runtime.v2.live_inputs import RUBRIC as EVIDENCE_RUBRIC
from spe_runtime.v2.opportunity_triage import RUBRIC as OPPORTUNITY_RUBRIC

from spe_runtime.v2.execution import Workload
from spe_runtime.v2.model_port import AdapterNotConfigured, CallIdConflict, CostGateClosed, ModelCall
from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker
from spe_runtime.v2.native_workflow import StepInput
from spe_runtime.v2.provider_ledger import Budget, ProviderLedger
from spe_runtime.v2.provider_routing import ModelRouting, RoutedAdapter, prompt_for, usage_for


@pytest.mark.parametrize("pin", [EVIDENCE_RUBRIC, OPPORTUNITY_RUBRIC])
def test_reviewer_receives_the_exact_pinned_rules(pin):
    ref = pin.model_dump(mode="json")
    request = {"rubric_ref": ref}
    wire = json.loads(prompt_for(request).split("\n", 1)[1])
    assert digest(wire["rubric_criteria"]) == ref["sha256"]
    assert request == {"rubric_ref": ref}
    changed = {**ref, "sha256": digest("another version of these rules")}
    unknown = json.loads(prompt_for({"rubric_ref": changed}).split("\n", 1)[1])
    assert "rubric_criteria" not in unknown

ROUTES = {
    "providers": {
        "codex": {"transport": "codex", "model": "recorded-codex"},
        "claude": {"transport": "claude", "model": "recorded-claude"},
        "openai": {"transport": "openai", "model": "recorded-openai", "credential_ref": "SPE_TEST_OPENAI"},
        "anthropic": {"transport": "anthropic", "model": "recorded-anthropic", "credential_ref": "SPE_TEST_ANTHROPIC"},
        "local": {"transport": "compatible", "model": "recorded-local", "endpoint_ref": "SPE_TEST_ENDPOINT"},
    },
    "roles": {
        "desk_analyst": {"primary": "codex"},
        "reviewer": {"primary": "claude", "fallback": "openai"},
        "scout": {"primary": "local", "fallback": "anthropic"},
    },
}
REQUEST = {"question": "What changed?"}


def config(*, priced=False):
    data = json.loads(json.dumps(ROUTES))
    for provider in data["providers"].values():
        provider.update(max_input_bytes=256, max_input_tokens=256, max_output_tokens=16)
    if priced:
        price = {"amount": "1000", "currency": "USD"}
        data["providers"]["claude"].update(
            input_per_million=price, output_per_million=price,
            price_pin={"id": "test-price", "version": "1", "sha256": "a" * 64},
        )
    return ModelRouting.model_validate_json(json.dumps(data))


def test_shared_provider_switch_preserves_role_choices():
    legacy = config().model_dump(mode="json")
    assert "shared_provider" not in legacy
    for shared in ("codex", None, "codex"):
        routing = ModelRouting.model_validate({**legacy, "shared_provider": shared})
        assert routing.model_dump(mode="json")["roles"] == legacy["roles"]
        assert routing.route("desk_analyst", "primary") == routing.providers["codex"]
        assert routing.route("reviewer", "primary") == routing.providers[shared or "claude"]
        if shared is None:
            assert routing.route("reviewer", "fallback") == routing.providers["openai"]
            assert routing.model_dump(mode="json") == legacy
        else:
            with pytest.raises(AdapterNotConfigured):
                routing.route("reviewer", "fallback")
            with pytest.raises(AdapterNotConfigured):
                routing.route("challenger", "primary")  # Outside this configuration's roles.
    with pytest.raises(ValueError, match="unknown shared_provider"):
        ModelRouting.model_validate({**legacy, "shared_provider": "missing"})


@pytest.mark.parametrize(("role", "slot", "name", "options"), [
    ("desk_analyst", "primary", "codex", {}),
    ("desk_analyst", "primary", "codex", {"reasoning_effort": "xhigh", "service_tier": "priority"}),
    ("desk_analyst", "primary", "codex", {"reasoning_effort": "medium"}),
    ("reviewer", "primary", "claude", {}),
    ("reviewer", "fallback", "openai", {}), ("scout", "fallback", "anthropic", {}),
    ("scout", "primary", "local", {}),
])
def test_config_selects_transport_and_parses_recorded_usage(monkeypatch, role, slot, name, options):
    route_config = config()
    if name == "codex":
        raw = route_config.model_dump(mode="json")
        assert {"reasoning_effort", "service_tier"}.isdisjoint(raw["providers"]["codex"])
        raw["providers"]["codex"].update(options)
        route_config = ModelRouting.model_validate(raw)
    adapter = RoutedAdapter(route_config, enabled=True)
    monkeypatch.setenv("SPE_TEST_OPENAI", "dummy-recorded-only")
    monkeypatch.setenv("SPE_TEST_ANTHROPIC", "dummy-recorded-only")
    monkeypatch.setenv("SPE_TEST_ENDPOINT", "http://127.0.0.1:23456/v1")
    counts = {"input_tokens": 10, "output_tokens": 2}
    body = '{"recorded":true}'
    captures = []

    def recorded_cli(argv, **kwargs):
        captures.append(argv[0])
        assert body not in kwargs["input"] and REQUEST["question"] in kwargs["input"]
        assert "--no-session-persistence" in argv or "--ephemeral" in argv
        assert "SPE_TEST_OPENAI" not in kwargs["env"]
        if name == "codex":
            assert argv[argv.index("-m") + 1] == route_config.providers["codex"].model
            overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
            for key, cli_key in (("reasoning_effort", "model_reasoning_effort"), ("service_tier", "service_tier")):
                expected = [f"{cli_key}={json.dumps(options[key])}"] if key in options else []
                assert [arg for arg in overrides if arg.startswith(cli_key + "=")] == expected
            rows = [{"type": "item.completed", "item": {"type": "agent_message", "text": body}},
                    {"type": "turn.completed", "usage": counts}]
            return SimpleNamespace(stdout="\n".join(map(json.dumps, rows)))
        return SimpleNamespace(stdout=json.dumps({"subtype": "success", "result": body, "usage": counts}))

    def recorded_http(request):
        root = str(request.url)
        assert json.loads(request.content)["model"] == "recorded-" + name
        if name == "anthropic":
            assert root == "https://api.anthropic.com/v1/messages"
            assert request.headers["x-api-key"] == "dummy-recorded-only"
            payload = {"content": [{"type": "text", "text": body}], "usage": counts}
        else:
            assert root == {"openai": "https://api.openai.com/v1/chat/completions",
                            "local": "http://127.0.0.1:23456/v1/chat/completions"}[name]
            assert ("Authorization" in request.headers) is (name == "openai")
            payload = {"choices": [{"message": {"content": body}}],
                       "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        captures.append(name)
        return httpx.Response(200, json=payload)

    client = httpx.Client
    monkeypatch.setattr("spe_runtime.v2.provider_routing.subprocess.run", recorded_cli)
    monkeypatch.setattr("spe_runtime.v2.provider_routing.httpx.Client",
                        lambda **opts: client(transport=httpx.MockTransport(recorded_http), **opts))
    call = ModelCall(call_id="call-1", role=role, slot=slot, model=f"recorded-{name}", input_digest="a" * 64)
    reply = adapter.invoke(call, REQUEST)
    assert captures == [name] and reply.output == {"recorded": True}
    assert reply.usage.tokens.input_tokens == 10 and reply.usage.tokens.output_tokens == 2
    assert reply.usage.cost.state == "unknown"


class RecordedMeterAdapter(RoutedAdapter):
    def __init__(self, *, priced=False, counts=(100, 4), kill=False):
        super().__init__(config(priced=priced), enabled=True)
        self.sent = []
        self.counts = counts
        self.kill = kill

    def invoke_route(self, call, route, prompt):
        self.sent.append(call.call_id)
        if self.kill:
            # Just like a lost provider response, admission was committed but
            # no defensible measurement exists. No external service is contacted.
            os.kill(os.getpid(), signal.SIGKILL)
        from spe_runtime.v2.model_port import ModelReply
        return ModelReply(output={"recorded": True}, usage=usage_for(call, route, self.counts))


def call(ledger, stage, ident, request=REQUEST):
    return ledger.scoped(stage).call("reviewer", request, call_id=ident)


@pytest.mark.parametrize("end", ["cancel", "attempt_timeout", "schedule_timeout"])
def test_ended_activity_does_not_start_a_queued_provider_call(tmp_path, end):
    adapter = RecordedMeterAdapter()
    ledger = ProviderLedger(tmp_path / "ledger.db", adapter, Budget(stage_tokens=1000, monthly_tokens=1000))
    entered = Event()

    def analyze(values):
        entered.set()
        call(ledger, "stage", "queued")
        return {"done": True}

    journal = ActivityJournal(tmp_path / "steps.db")
    worker = ActivityWorker(journal, {"sample": Workload("sample", dict, {"analyze": analyze})})
    request = StepInput("sample", "sample", "analyze", {}, None)
    now = datetime.now(UTC)
    env = ActivityEnvironment()
    current = replace(env.info, started_time=now, scheduled_time=now, start_to_close_timeout=timedelta(minutes=1),
                      schedule_to_close_timeout=timedelta(minutes=2))
    env.info = current

    async def expire():
        if end != "cancel":
            field = "started_time" if end == "attempt_timeout" else "scheduled_time"
            env.info = replace(current, **{field: now - timedelta(minutes=3)})
            with pytest.raises(asyncio.CancelledError):
                await env.run(worker.step, request)
            return
        with ledger.path.with_suffix(".lock").open("ab") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            task = asyncio.create_task(env.run(worker.step, request))
            assert await asyncio.to_thread(entered.wait, 3)
            env.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            assert not adapter.sent

    asyncio.run(expire())  # Joins the worker thread after the lock is released.
    assert not adapter.sent
    with closing(ledger.connect()) as db, closing(journal.connect()) as steps:
        assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (0,)
        assert steps.execute("SELECT count(*) FROM steps").fetchone() == (0,)
    retry = ActivityEnvironment()
    retry.info = replace(current, attempt=2)
    assert asyncio.run(retry.run(worker.step, request)) == {"done": True}
    assert adapter.sent == ["queued"]


def test_token_fallback_and_monthly_limit_survive_reopen(tmp_path):
    file = tmp_path / "ledger.db"
    adapter = RecordedMeterAdapter()
    budget = Budget(stage_tokens=375, monthly_tokens=376)
    first = call(ProviderLedger(file, adapter, budget), "edition", "first")
    ledger = ProviderLedger(file, adapter, budget)
    assert call(ledger, "edition", "first") == first
    with pytest.raises(CallIdConflict):
        call(ledger, "edition", "first", {"question": "Changed"})
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, "edition", "blocked-stage")
    call(ledger, "triage", "second")
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, "others", "blocked-monthly")
    assert adapter.sent == ["first", "second"]
    assert first.usage.cost.amount is None


def test_priced_route_uses_currency_bound_not_token_fallback(tmp_path):
    budget = Budget.model_validate_json(
        '{"stage_tokens":1,"monthly_tokens":1,'
        '"stage_cost":{"amount":"0.375","currency":"USD"},'
        '"monthly_cost":{"amount":"1","currency":"USD"}}'
    )
    adapter = RecordedMeterAdapter(priced=True)
    ledger = ProviderLedger(tmp_path / "ledger.db", adapter, budget)
    assert str(call(ledger, "edition", "first").usage.cost.amount) == "0.104"
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, "edition", "blocked")
    assert adapter.sent == ["first"]


@pytest.mark.parametrize(("counts", "code"), [
    (None, "provider_usage_unknown"), ((257, 12), "provider_usage_above_bound"),
])
def test_unmeasured_or_over_bound_reply_is_refused_and_retained(tmp_path, counts, code):
    file = tmp_path / "ledger.db"
    adapter = RecordedMeterAdapter(counts=counts)
    policy = Budget(stage_tokens=1000, monthly_tokens=1000)
    for _ in range(2):
        ledger = ProviderLedger(file, adapter, policy)
        with pytest.raises(CostGateClosed, match=code) as error:
            call(ledger, "edition", "refused")
        assert error.value.usage is not None
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved_or_above_bound"):
        call(ledger, "plan", "blocked")
    assert adapter.sent == ["refused"]


def test_lost_reply_reservation_blocks_after_sigkill_and_month_rollover(tmp_path):
    path = tmp_path / "ledger.db"
    worker = subprocess.run([sys.executable, __file__, str(path)], capture_output=True, timeout=15, check=False)
    assert worker.returncode == -signal.SIGKILL
    adapter = RecordedMeterAdapter()
    policy = Budget(stage_tokens=1000, monthly_tokens=1000)
    ledger = ProviderLedger(path, adapter, policy, clock=lambda: datetime(2027, 2, 1, tzinfo=UTC))
    with pytest.raises(CostGateClosed, match="call_outcome_unknown"):
        call(ledger, "edition", "uncertain")
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved_or_above_bound"):
        call(ledger, "plan", "blocked")
    assert not adapter.sent
    with closing(ledger.connect()) as db:
        assert db.execute("SELECT id,usage,reply FROM provider_calls").fetchall() == [("uncertain", None, None)]


def test_disabled_live_transport_never_reserves_or_sends(tmp_path):
    adapter = RoutedAdapter(config())
    ledger = ProviderLedger(tmp_path / "ledger.db", adapter, Budget(stage_tokens=1000, monthly_tokens=1000))
    with pytest.raises(AdapterNotConfigured, match="disabled"):
        call(ledger, "edition", "no-live")
    with closing(ledger.connect()) as db:
        assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (0,)


if __name__ == "__main__":
    policy = Budget(stage_tokens=1000, monthly_tokens=1000)
    ledger = ProviderLedger(Path(sys.argv[1]), RecordedMeterAdapter(kill=True), policy)
    call(ledger, "edition", "uncertain")
