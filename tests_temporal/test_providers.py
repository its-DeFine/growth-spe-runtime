"""Recorded provider responses; subprocess fixtures never contact an external model."""

import asyncio
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from temporalio.testing import ActivityEnvironment
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401 - shared pytest fixtures

from spe_runtime.contracts import digest
from spe_runtime.v2.execution import Workload
from spe_runtime.v2.live_inputs import RUBRIC as EVIDENCE_RUBRIC
from spe_runtime.v2.model_port import AdapterNotConfigured, CallIdConflict, CostGateClosed, ModelCall
from spe_runtime.v2.native_worker import ActivityJournal, ActivityWorker
from spe_runtime.v2.native_workflow import StepInput
from spe_runtime.v2.opportunity_triage import RUBRIC as OPPORTUNITY_RUBRIC
from spe_runtime.v2.provider_ledger import Budget, ProviderLedger
from spe_runtime.v2.provider_routing import (
    ModelRouting,
    ProviderCompletionError,
    RoutedAdapter,
    prompt_for,
    usage_for,
)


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
        assert kwargs["timeout"] == (1800 if options.get("reasoning_effort") == "xhigh" else 120)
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


# Recorded from codex-cli 0.173.0 against an isolated loopback Responses SSE endpoint.
# Only the synthetic thread identifier changes. Progress and last-message text are not usage receipts.
NATIVE_TURN = (
    {"type": "thread.started", "thread_id": "00000000-0000-4000-8000-000000000001"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": '{"recorded":true}'}},
    {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
                                         "output_tokens": 2, "reasoning_output_tokens": 0}},
)


@pytest.mark.parametrize("case,code", [
    ("slow", None), ("terminal-before-timeout", None), ("partial", "provider_cli_timeout"),
    ("missing-usage-timeout", "provider_cli_timeout"), ("mixed-turns", "provider_cli_timeout"),
    ("nonzero", "provider_cli_nonzero_exit"), ("not-installed", "provider_cli_unavailable"),
    ("missing-terminal", "provider_completion_unconfirmed"), ("invalid-output", "provider_reply_invalid"),
])
def test_subscription_process_completion_and_retained_accounting(tmp_path, monkeypatch, case, code):
    routing = config().model_dump(mode="json")
    routing["providers"]["codex"]["reasoning_effort"] = "xhigh"
    adapter = RoutedAdapter(ModelRouting.model_validate(routing), enabled=True)
    ledger = ProviderLedger(tmp_path / "calls.db", adapter, Budget(stage_tokens=1000, monthly_tokens=1000))
    worker = tmp_path / "codex"
    tape = list(NATIVE_TURN)
    if case in ("partial", "missing-terminal"):
        tape.pop()
    elif case == "mixed-turns":
        tape = tape + tape
    elif case == "missing-usage-timeout":
        tape[-1] = {"type": "turn.completed"}
    elif case == "invalid-output":
        tape[2] = {"type": "item.completed", "item": {"type": "agent_message", "text": "private-invalid-body"}}
    if case != "not-installed":
        worker.write_text(f"""#!{sys.executable}
import sys, time
assert sys.stdin.read()
print("private-stderr", file=sys.stderr, flush=True)
if {case!r} == "slow":
    time.sleep(.55)
print({chr(10).join(json.dumps(row) for row in tape)!r}, flush=True)
if {case!r} in ("partial", "terminal-before-timeout", "mixed-turns", "missing-usage-timeout"):
    time.sleep(10)
sys.exit(27 if {case!r} == "nonzero" else 0)
""")
        worker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    actual_run = subprocess.run
    deadlines = []

    def scaled_run(argv, **kwargs):
        # Exercise real pipes, process kill, return code and TimeoutExpired.stdout.
        # The former 120 seconds scale to .30s; the xhigh 1800 seconds scale to 4.50s.
        deadlines.append(kwargs["timeout"])
        kwargs["timeout"] = kwargs["timeout"] / 400 if case == "slow" else .45
        return actual_run(argv, **kwargs)

    monkeypatch.setattr("spe_runtime.v2.provider_routing.subprocess.run", scaled_run)

    def invoke(call_id="native"):
        return ledger.scoped("knowledge").call("desk_analyst", REQUEST, call_id=call_id)

    if code:
        with pytest.raises(ProviderCompletionError) as error:
            invoke()
        assert error.value.code == code and "private-" not in str(error.value)
        with pytest.raises(CostGateClosed, match="call_outcome_unknown"):
            invoke()
        with pytest.raises(CostGateClosed, match="previous_usage_unresolved_or_above_bound"):
            invoke("later")
    else:
        result = invoke()
        assert result.output == {"recorded": True}
        assert (result.usage.tokens.input_tokens, result.usage.tokens.output_tokens) == (10, 2)
        assert invoke() == result
    assert deadlines == [1800]


def test_provider_wait_obeys_remaining_temporal_activity_deadline():
    from spe_runtime.v2.provider_routing import subscription_timeout

    route = config().providers["codex"].model_copy(update={"reasoning_effort": "xhigh"})
    env = ActivityEnvironment()
    now = datetime.now(UTC)
    env.info = replace(env.info, started_time=now - timedelta(seconds=40), scheduled_time=now - timedelta(seconds=50),
                       start_to_close_timeout=timedelta(seconds=150), schedule_to_close_timeout=timedelta(seconds=200))
    assert 105 < env.run(subscription_timeout, route) <= 110
    env.info = replace(env.info, start_to_close_timeout=timedelta(seconds=15))
    with pytest.raises(ProviderCompletionError, match="activity deadline expired"):
        env.run(subscription_timeout, route)
    # Third of three serialized scouts: two siblings already used their entire turns.
    env.info = replace(env.info, started_time=now - timedelta(seconds=3660),
                       scheduled_time=now - timedelta(seconds=3660),
                       start_to_close_timeout=timedelta(seconds=5490),
                       schedule_to_close_timeout=timedelta(seconds=5640))
    assert env.run(subscription_timeout, route) == 1800


def test_qualified_model_deadlines_follow_the_work_in_each_activity(monkeypatch):
    from spe_runtime.v2 import native_workflow as native

    operation = native.WorkloadRun(
        native.RunInput("opportunity", "fixture", {}, metadata={"qualified_report": True}),
        native.Gates(), named_activities=True,
    )
    operation.values["shortlist"] = ["one", "two", "three"]
    monkeypatch.setattr(native.workflow, "patched", lambda patch: True)
    monkeypatch.setattr(native.workflow, "start_activity", lambda *args, **kwargs: kwargs)
    for name, attempt in {
        "plan_writer": 1830, "reviewer": 1830, "reviewer_again": 1830, "synthesis_editor": 1830,
        "challenger": 5490, "triage": 5490, "desk/livepeer": 7320,
        "admit": 150, "final_review": 150, "commit_edition": 30,
    }.items():
        command = operation.activity(name, desk=name.startswith("desk/"))
        assert command["start_to_close_timeout"] == timedelta(seconds=attempt)
        total = attempt + 150 if attempt >= 1800 else attempt * 4
        assert command["schedule_to_close_timeout"] == timedelta(seconds=total)


@pytest.mark.parametrize("stage", ["opportunity", "knowledge"])
def test_qualified_fanout_runs_independent_models_together(tmp_path, monkeypatch, stage):
    from conftest import TEMPORAL
    from support import local_server

    from spe_runtime.v2.native_worker import make_worker, start_workload
    from spe_runtime.v2.opportunity_scouts import SCOUT_ROLES, SHORTLIST_NODE
    from spe_runtime.v2.routes import DayRoute
    from spe_runtime.v2.skeleton import DESKS

    if not TEMPORAL.is_file():
        pytest.skip("The local Temporal server is required")
    routes = config().model_dump(mode="json")
    routes["providers"]["codex"]["reasoning_effort"] = "xhigh"
    routes["roles"].update({role: {"primary": "codex"} for role in SCOUT_ROLES})
    members = SCOUT_ROLES if stage == "opportunity" else DESKS
    broker = ProviderLedger(tmp_path / "provider.db", RoutedAdapter(ModelRouting.model_validate(routes), enabled=True),
                            Budget(stage_tokens=2000, monthly_tokens=2000))
    fixture = tmp_path / "codex"
    tape = "\n".join(json.dumps(event) for event in NATIVE_TURN)
    fixture.write_text(f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
root = Path({str(tmp_path)!r})
member = json.loads(sys.stdin.read().splitlines()[-1])["member"]
started = time.monotonic()
(root / (member + ".started")).touch()
while len(list(root.glob("*.started"))) < {len(members)} and time.monotonic() < started + 1.0:
    time.sleep(.01)
time.sleep(.2)
(root / (member + ".result")).write_text(json.dumps([started, time.monotonic(), os.getcwd()]))
print({tape!r}, flush=True)
""")
    fixture.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    native_run = subprocess.run
    deadlines = []

    def scaled_run(args, **kwargs):
        if args[0] == "codex":
            # The released 150s Activity clips the process to .15s on this clock.
            deadlines.append(kwargs["timeout"])
            kwargs["timeout"] /= 1000
        return native_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", scaled_run)

    def analyze(member):
        def run(state):
            role = member if stage == "opportunity" else "desk_analyst"
            request = {**REQUEST, "member": member}
            if stage == "knowledge":
                request["desk"] = member
            result = broker.scoped(stage).call(role, request, call_id=member)
            assert result.output == {"recorded": True}
            return {}
        return run

    if stage == "opportunity":
        steps = {role: analyze(role) for role in members}
        steps[SHORTLIST_NODE] = lambda state: {}
        kind = "shortlist"
    else:
        steps = {"desk/" + member: analyze(member) for member in members}
        steps.update(route_day=lambda state: {"day_route": DayRoute.REPORT}, join_desks=lambda state: {})
        kind = "desks"
    workload = Workload(kind, dict, steps, metadata={"stage": stage, "qualified_report": True})
    handler = ActivityWorker(ActivityJournal(tmp_path / "activity.db"), {"fixture": workload},
                             report=lambda request, runtime: None)

    async def exercise():
        async with local_server(tmp_path) as env, make_worker(env.client, "scouts", handler):
            handle = await start_workload(env.client, "scouts", "scout-deadlines", "fixture", workload,
                                          {"bundle": {}, "world_digest": "a" * 64})
            await asyncio.wait_for(handle.result(), timeout=15)
            history = await handle.fetch_history()
            for event in history.events:
                if event.HasField("activity_task_scheduled_event_attributes"):
                    scheduled = event.activity_task_scheduled_event_attributes
                    name = scheduled.activity_type.name.split(".")[-1]
                    if name in (*members, SHORTLIST_NODE):
                        attempt = 1830 * len(members) if name in members else 1830
                        assert scheduled.start_to_close_timeout.seconds == attempt
                        assert scheduled.schedule_to_close_timeout.seconds == attempt + 150

    asyncio.run(exercise())
    assert deadlines == [1800] * len(members)
    intervals = [json.loads((tmp_path / (member + ".result")).read_text()) for member in members]
    overlap = sum(start <= max(row[0] for row in intervals) < end for start, end, _ in intervals)
    assert overlap == len(members)
    assert len({cwd for _, _, cwd in intervals}) == len(members)


@pytest.mark.parametrize("case", ["enough_after_settlement", "full_after_settlement", "orphan"])
def test_multiprocess_scout_reservations_hold_caps_and_deduplicate(tmp_path, case):
    routes = config().model_dump(mode="json")
    roles = ["buyer_scout", "capability_scout", "market_transfer_scout"]
    routes["roles"].update({role: {"primary": "codex"} for role in roles})
    encoded = json.dumps(routes)
    budget = Budget(stage_tokens=700, edition_tokens=600, monthly_tokens=650)
    ProviderLedger(tmp_path / "ledger.db", RoutedAdapter(ModelRouting.model_validate(routes)), budget)
    program = tmp_path / "attempt.py"
    program.write_text("""
import json,sys,time
from datetime import UTC,datetime
from pathlib import Path
from spe_runtime.v2.model_port import CostGateClosed, ModelReply
from spe_runtime.v2.provider_ledger import Budget, ProviderLedger
from spe_runtime.v2.provider_routing import ModelRouting, RoutedAdapter, usage_for
root=Path(__file__).parent
role,ident,month,tag,measured,routes,budget=sys.argv[1:]
import spe_runtime.v2.provider_ledger as storage
wait_for_capacity=storage.wait_for_provider
def observed_wait(*args):
    (root/(tag+'.waiting')).write_text('waiting')
    return wait_for_capacity(*args)
storage.wait_for_provider=observed_wait
class Offline(RoutedAdapter):
    def invoke_route(self, call, route, prompt):
        with (root / (ident + '.sends')).open('a') as f:
            print('sent', file=f)
        deadline=time.monotonic()+12
        while not (root / (ident + '.release')).exists():
            if time.monotonic()>deadline: raise TimeoutError()
            time.sleep(.02)
        return ModelReply(output={'recorded':True}, usage=usage_for(call,route,(int(measured),2)))
adapter=Offline(ModelRouting.model_validate_json(routes),enabled=True)
ledger=ProviderLedger(root/'ledger.db',adapter,Budget.model_validate_json(budget),
                      clock=lambda: datetime(2027,int(month),1,tzinfo=UTC))
try:
    ledger.for_edition(('knowledge','opportunity','plan')).scoped('opportunity').call(role,{},call_id=ident)
    status='measured'
except CostGateClosed as err:
    status=err.codes[0]
(root / (tag+'.status')).write_text(status)
""")
    processes = []
    actual = 10 if case == "enough_after_settlement" else 250

    def start(role, ident, tag, month=2):
        proc = subprocess.Popen([sys.executable, str(program), role, ident, str(month), tag,
                                 str(actual), encoded, budget.model_dump_json()],
                                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})
        processes.append(proc)
        return proc

    def wait_file(name):
        path = tmp_path / name
        deadline = time.monotonic() + 8
        while not path.exists() or not path.stat().st_size:
            assert time.monotonic() < deadline, name
            time.sleep(.02)
        return path.read_text()

    try:
        first = start(roles[0], "first", "original")
        assert wait_file("first.sends") == "sent\n"
        duplicate = start(roles[0], "first", "duplicate")
        if case == "orphan":
            start(roles[1], "second", "second")
            assert wait_file("second.sends") == "sent\n"
            assert wait_file("duplicate.waiting") == "waiting"
            first.kill()
            first.wait(timeout=5)
            assert wait_file("duplicate.status") == "call_outcome_unknown"
            start(roles[2], "third", "unrelated")
            assert wait_file("unrelated.status") == "previous_usage_unresolved_or_above_bound"
            (tmp_path / "second.release").touch()
            assert wait_file("second.status") == "measured"
            start(roles[2], "third", "next-month", month=3)
            assert wait_file("next-month.status") == "previous_usage_unresolved_or_above_bound"
            assert not (tmp_path / "third.sends").exists()
        else:
            start(roles[1], "second", "second")
            assert wait_file("second.sends") == "sent\n"  # 544 of 600 tokens reserved.
            start(roles[2], "third", "third")
            assert wait_file("third.waiting") == "waiting"
            # A third full 272-token reservation cannot fit before one peer settles.
            with sqlite3.connect(tmp_path / "ledger.db") as db:
                assert db.execute("SELECT SUM(tokens) FROM provider_reservations").fetchone() == (544,)
            (tmp_path / "first.release").touch()
            assert wait_file("duplicate.status") == "measured"
            (tmp_path / "second.release").touch()
            if case == "enough_after_settlement":
                assert wait_file("third.sends") == "sent\n"
                (tmp_path / "third.release").touch()
                assert wait_file("third.status") == "measured"
            else:
                assert wait_file("third.status") == "projected_usage_above_ceiling"
                assert not (tmp_path / "third.sends").exists()
        duplicate.wait(timeout=4)
        assert (tmp_path / "first.sends").read_text() == "sent\n"
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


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


def test_activity_deadline_stops_wait_for_a_live_physical_reservation(tmp_path):
    from spe_runtime.v2.provider_concurrency import new_provider_lease

    ledger = ProviderLedger(tmp_path / "ledger.db", RecordedMeterAdapter(),
                            Budget(stage_tokens=1000, monthly_tokens=1000))
    env = ActivityEnvironment()
    env.info = replace(env.info, started_time=datetime.now(UTC) - timedelta(seconds=3),
                       start_to_close_timeout=timedelta(seconds=1))
    with new_provider_lease(ledger.path) as physical, closing(ledger.connect()) as db:
        db.execute("INSERT INTO provider_calls VALUES ('another','open','2027-01',?,'tokens',NULL,NULL,NULL)",
                   ("a" * 64,))
        db.execute("INSERT INTO provider_reservations VALUES ('another','open',272,?,'scout:buyer_scout')",
                   (physical,))
        with pytest.raises(asyncio.CancelledError, match="before provider dispatch"):
            env.run(call, ledger, "stage", "queued")
        assert db.execute("SELECT id FROM provider_calls").fetchall() == [("open",)]
    assert not ledger.adapter.sent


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


@pytest.fixture
def lost_discovery(tmp_path, monkeypatch):
    from spe_runtime.v2.source_discovery import _ask

    stage, cycle = "knowledge", "fixture-cycle"
    original = digest(cycle) + ":choose_discovery_searches"
    adapter = RecordedMeterAdapter()
    clock = lambda: datetime(2027, 2, 1, tzinfo=UTC)
    budget = Budget(stage_tokens=1064, monthly_tokens=1168)
    ledger = ProviderLedger(tmp_path / "ledger.db", adapter, budget, clock=clock)
    for i in range(5):
        call(ledger, stage, f"confirmed-{i}")

    def discover(active=ledger, **changes):
        return _ask(active.scoped(stage), cycle, "choose_discovery_searches", **changes)

    with monkeypatch.context() as patch:
        def lost(*args):
            raise AdapterNotConfigured("provider_cli_timeout")
        patch.setattr(adapter, "invoke_route", lost)
        with pytest.raises(AdapterNotConfigured, match="provider_cli_timeout"):
            discover()
    with closing(ledger.connect()) as db:
        old = db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall()
    assert len(old) == 6 and old[-1][1] == original and old[-1][5:] == (None, None, None)
    terms = (stage, original, old[-1][3], "2027-02", 272)
    return ledger, adapter, discover, old, terms


def test_operator_replaces_only_bound_research_once_and_carries_full_reserve(lost_discovery):
    ledger, adapter, discover, old, terms = lost_discovery
    stage, original, fingerprint, month, reserve = terms
    with pytest.raises(CostGateClosed, match="call_outcome_unknown"):
        discover()
    for bad in [(stage, original, "a" * 64, month, reserve), ("other", *terms[1:]),
                (stage, original, fingerprint, "2027-01", reserve), (*terms[:-1], reserve - 1),
                (stage, "confirmed-0", fingerprint, month, reserve)]:
        with pytest.raises(ValueError):
            ledger.authorize_research_replacement(*bad)
    replacement = ledger.authorize_research_replacement(*terms)
    assert replacement != original
    with pytest.raises(CallIdConflict):
        discover(changed=True)
    with pytest.raises(ValueError, match="reserved"):
        call(ledger, stage, replacement)
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved"):
        call(ledger, "another", "cannot-go-first")
    # Identical run after a restart: five confirmed inputs are served locally.
    ledger = ProviderLedger(ledger.path, adapter, ledger.budget, clock=ledger.clock)
    for i in range(5):
        call(ledger, stage, f"confirmed-{i}")
    for _ in range(2):
        assert ledger.authorize_research_replacement(*terms) == replacement
        assert discover(ledger) == {"recorded": True}
    assert adapter.sent == [*(f"confirmed-{i}" for i in range(5)), replacement]
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, stage, "held-in-stage")
    call(ledger, "another", "monthly-fits")
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, "third", "monthly-full")
    with closing(ledger.connect()) as db:
        rows = db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall()
        assert rows[:6] == old and rows[6][1] == replacement
        assert json.loads(rows[6][5])["invocation_id"] == replacement
        assert db.execute("SELECT * FROM research_replacements").fetchall() == [(*terms, replacement)]
    ledger.clock = lambda: datetime(2027, 3, 1, tzinfo=UTC)
    assert discover(ledger) == {"recorded": True}
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(ledger, stage, "same-stage-next-month")
    call(ledger, "third", "new-month")


def test_prewarm_never_dispatches_a_fresh_original_or_reuses_a_different_reply(lost_discovery):
    ledger, adapter, _, _, terms = lost_discovery
    scope, original, fingerprint, month, reserve = terms
    replacement = ledger.authorize_research_replacement(*terms)
    kwargs = {"slot": "primary", "require_replacement": fingerprint}
    request = {"task": "choose_discovery_searches"}
    for call_id, body in [("missing", request), ("confirmed-0", request), (original, {"changed": True})]:
        with pytest.raises(CostGateClosed, match="expected_original_uncertainty_missing"):
            ledger.call(scope, "desk_analyst", body, call_id=call_id, **kwargs)
    # A scout cannot obtain a discovery grant simply by supplying a syntactically valid ID.
    with pytest.raises(ValueError, match="supported subscription research call"):
        ledger.authorize_research_replacement(scope, "s13a:" + digest("other"), fingerprint, month, reserve)
    answer = ledger.call(scope, "desk_analyst", request, call_id=original, **kwargs)
    assert answer.call.call_id == replacement and len(adapter.sent) == 6


def test_authorized_replacement_never_redispatches_after_a_second_lost_reply(lost_discovery, monkeypatch):
    ledger, adapter, discover, old, terms = lost_discovery
    replacement = ledger.authorize_research_replacement(*terms)

    def lost(model_call, route, prompt):
        adapter.sent.append(model_call.call_id)
        raise AdapterNotConfigured("provider_completion_unconfirmed")
    monkeypatch.setattr(adapter, "invoke_route", lost)
    with pytest.raises(AdapterNotConfigured):
        discover()
    assert ledger.authorize_research_replacement(*terms) == replacement
    with pytest.raises(CostGateClosed, match="replacement_outcome_unknown"):
        discover()
    ledger.clock = lambda: datetime(2027, 3, 1, tzinfo=UTC)
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved"):
        call(ledger, "next", "hold")
    with closing(ledger.connect()) as db:
        rows = db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall()
        assert rows[:6] == old and rows[-1][1] == replacement and rows[-1][5:] == (None, None, None)
    assert adapter.sent.count(replacement) == 1


@pytest.mark.parametrize("guard", ["lower_stage_cap", "lower_month_cap", "month_ended", "other_unknown", "other_refusal"])
def test_other_guards_survive_research_replacement(lost_discovery, guard):
    ledger, adapter, discover, old, terms = lost_discovery
    ledger.authorize_research_replacement(*terms)
    if guard == "month_ended":
        ledger.clock = lambda: datetime(2027, 3, 1, tzinfo=UTC)
    elif guard in {"lower_stage_cap", "lower_month_cap"}:
        field = "stage_tokens" if guard == "lower_stage_cap" else "monthly_tokens"
        ledger.budget = ledger.budget.model_copy(update={field: 1063})
    else:
        with closing(ledger.connect()) as db:
            db.execute("INSERT INTO provider_calls VALUES (?,?,?,?,?,NULL,NULL,?)",
                       ("other", "unrelated", "2027-01", "a" * 64, "tokens",
                        "provider_usage_above_bound" if guard == "other_refusal" else None))
    with pytest.raises(CostGateClosed):
        discover()
    assert len(adapter.sent) == 5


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


def test_shared_edition_charges_intake_and_all_stages_across_months(tmp_path):
    from spe_runtime.v2.live_inputs import knowledge_context
    from spe_runtime.v2.qualified_worker import edition_budget_port

    path = tmp_path / "historical.db"
    adapter = RecordedMeterAdapter()
    clock = [datetime(2025, 4, 30, tzinfo=UTC)]
    policy = Budget(stage_tokens=479, edition_tokens=479, monthly_tokens=583)

    def port(cycle, kind, *, legacy=False):
        settings = Budget(stage_tokens=479, monthly_tokens=583) if legacy else policy
        ledger = ProviderLedger(path, adapter, settings, clock=lambda: clock[0])
        context = knowledge_context(cycle, clock[0]).model_copy(update={"operation_id": f"{cycle}-{kind}"})
        return edition_budget_port(ledger, "default", kind, context, cycle)

    # Same stage and ledger as the product's pre-admission source review.
    port("alpha", "knowledge", legacy=True).call("reviewer", REQUEST, call_id="intake")
    port("alpha", "opportunity").call("reviewer", REQUEST, call_id="scout")
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        port("alpha", "plan").call("reviewer", REQUEST, call_id="over-edition")
    port("beta", "plan").call("reviewer", REQUEST, call_id="plan")
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        port("beta", "knowledge").call("reviewer", REQUEST, call_id="over-month")
    clock[0] += timedelta(days=1)
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        port("alpha", "plan").call("reviewer", REQUEST, call_id="still-over-edition")
    port("beta", "plan").call("reviewer", REQUEST, call_id="second-month")
    with pytest.raises(CostGateClosed, match="edition_requires_bound_token_route"):
        call(ProviderLedger(path, adapter, policy), "unbound", "extra")
    assert adapter.sent == ["intake", "scout", "plan", "second-month"]


def test_concurrent_stage_attempts_share_one_edition_headroom(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    adapter = RecordedMeterAdapter()
    path = tmp_path / "calls.db"
    budget = Budget(edition_tokens=375, stage_tokens=700, monthly_tokens=900)
    scopes = ("knowledge", "opportunity", "plan")
    ledgers = [ProviderLedger(path, adapter, budget).for_edition(scopes) for _ in range(2)]
    ready = Barrier(2)
    def attempt(pair):
        ledger, stage = pair
        ready.wait(2)
        try:
            call(ledger, stage, stage)
        except CostGateClosed as error:
            return error.codes
        return []
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, zip(ledgers, scopes[:2], strict=True)))
    assert sum(not codes for codes in outcomes) == 1
    assert len(adapter.sent) == 1
    # Other callers may configure a tighter stage cap as an additional guard.
    narrower = Budget(edition_tokens=600, stage_tokens=375, monthly_tokens=900)
    same = ProviderLedger(path, adapter, narrower).for_edition(scopes)
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(same, adapter.sent[0], "stage-full")


@pytest.fixture
def measured_output_edition(private_knowledge_config, monkeypatch):
    from unittest.mock import AsyncMock

    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_inputs import knowledge_context
    from spe_runtime.v2.qualified_worker import Runtime

    settings, base = private_knowledge_config
    current = {"cycle": "fictional-metered-run", "started": datetime.now(UTC).isoformat()}
    cycle = current["cycle"]
    context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
    base_runtime = Runtime(settings)
    manifest = base_runtime.admissions[base].model_copy(update={"cycle_id": cycle, "context": context})
    config_data = json.loads(settings.read_bytes())
    pin = admit(settings.parent, config_data, current, manifest)
    adapter = RecordedMeterAdapter(counts=(105, 20))
    routes = {**adapter.routing.model_dump(mode="json"), "shared_provider": "codex"}
    adapter.routing = ModelRouting.model_validate_json(json.dumps(routes))
    config_data.update(admissions=[pin], models=routes, budget={"stage_tokens": 1700, "edition_tokens": 1700,
                                                               "monthly_tokens": 4100})
    settings.write_text(json.dumps(config_data))
    runtime = Runtime(settings, adapter=adapter)
    asyncio.run(runtime.start(SimpleNamespace(start_workflow=AsyncMock()), pin))
    port = runtime.budget_port(manifest)
    original = digest(cycle) + ":choose_discovery_searches"
    request = {"task": "choose_discovery_searches"}
    def repeat():
        return port.call("desk_analyst", request, call_id=original)
    with monkeypatch.context() as patch:
        def lost(*_):
            raise AdapterNotConfigured("lost fixture reply")
        patch.setattr(adapter, "invoke_route", lost)
        with pytest.raises(AdapterNotConfigured):
            repeat()
    with closing(port.ledger.connect()) as db:
        fingerprint, month = db.execute("SELECT fingerprint,month FROM provider_calls").fetchone()
    replacement = port.ledger.authorize_research_replacement(port.scope, original, fingerprint, month, 272)
    with pytest.raises(CostGateClosed, match="provider_usage_above_bound"):
        repeat()
    return SimpleNamespace(ledger=port.ledger, scope=port.scope, original_id=original, replacement_id=replacement,
                           config_path=settings, cycle=cycle, state=runtime.state, repeat=repeat, adapter=adapter)


def test_edition_output_rule_recovers_saved_reply_and_charges_it_once(measured_output_edition):
    from spe_runtime.v2.edition_budget import accept_measured_output, token_status
    from spe_runtime.v2.provider_ledger import accepted_measured_output

    f = measured_output_edition
    sibling = f.ledger.edition_scopes[1]
    with pytest.raises(CostGateClosed, match="provider_usage_above_bound"):
        f.repeat()
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved_or_above_bound"):
        call(f.ledger, sibling, "sibling")
    with closing(f.ledger.connect()) as db:
        original = db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall()
    for _ in range(2):
        assert accept_measured_output(f.config_path, f.cycle)["provider_calls"] == 0
        assert f.repeat().call.call_id == f.replacement_id
    assert f.adapter.sent == [f.replacement_id]
    with closing(f.ledger.connect()) as db:
        assert db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall() == original
        assert not accepted_measured_output(db, f.scope, f.replacement_id, requesting_scope=sibling)
        assert not accepted_measured_output(db, f.scope, f.original_id, requesting_scope=f.scope)
    # A different physical call in the enrolled edition follows the same rule.
    assert call(f.ledger, sibling, "sibling").usage.tokens.output_tokens == 20
    usage = token_status(f.config_path, f.cycle)
    assert usage["edition"]["measured"] == 250
    assert usage["edition"]["held"] == 272
    assert usage["edition"]["remaining"] == 1178

    # A future edition can spend normally. Its own excess does not inherit the earlier permission.
    other = ProviderLedger(f.ledger.path, f.adapter, f.ledger.budget).for_edition(("other", "other-op", "other-plan"))
    f.adapter.counts = (90, 10)
    call(other, "other", "ordinary")
    f.adapter.counts = (105, 20)
    with pytest.raises(CostGateClosed, match="provider_usage_above_bound"):
        call(other, "other", "outside")
    with pytest.raises(CostGateClosed, match="previous_usage_unresolved_or_above_bound"):
        call(f.ledger, sibling, "blocked-on-unrelated-refusal")
    assert f.adapter.sent == [f.replacement_id, "sibling", "ordinary", "outside"]


@pytest.mark.parametrize("counts", [(257, 1), (255, 18), None])
def test_edition_output_rule_preserves_input_total_and_measurement_guards(measured_output_edition, counts):
    from spe_runtime.v2.edition_budget import accept_measured_output
    from spe_runtime.v2.provider_ledger import accepted_measured_output

    f = measured_output_edition
    accept_measured_output(f.config_path, f.cycle)
    f.adapter.counts = counts
    for _ in range(2):
        with pytest.raises(CostGateClosed, match="provider_usage"):
            call(f.ledger, f.scope, "invalid-usage")
    with closing(f.ledger.connect()) as db:
        assert not accepted_measured_output(db, f.scope, "invalid-usage", requesting_scope=f.scope)
    assert f.adapter.sent == [f.replacement_id, "invalid-usage"]


def test_edition_output_rule_requires_original_route_usage_and_policy(measured_output_edition):
    from spe_runtime.v2.edition_budget import accept_measured_output
    from spe_runtime.v2.provider_ledger import accepted_measured_output

    f = measured_output_edition
    config_data = json.loads(f.config_path.read_bytes())
    changed = f.config_path.with_name("changed.json")
    changed.write_text(json.dumps({**config_data, "models": {**config_data["models"], "shared_provider": "openai"}}))
    with pytest.raises(ValueError, match="shared subscription"):
        accept_measured_output(changed, f.cycle)
    changed.write_text(json.dumps({**config_data, "budget": {**config_data["budget"], "stage_tokens": 1900}}))
    with pytest.raises(ValueError, match="qualified model"):
        accept_measured_output(changed, f.cycle)
    with pytest.raises(ValueError, match="current edition"):
        accept_measured_output(f.config_path, "different-cycle")
    accept_measured_output(f.config_path, f.cycle)
    with closing(f.ledger.connect()) as db:
        for wrong in ("unit='currency:USD'", "fingerprint='different'", "usage=NULL",
                      "usage=json_set(usage,'$.tokens.output_tokens',33)", "reply=NULL"):
            db.execute("BEGIN")
            db.execute(f"UPDATE provider_calls SET {wrong} WHERE scope=? AND id=?", (f.scope, f.replacement_id))
            assert not accepted_measured_output(db, f.scope, f.replacement_id, requesting_scope=f.scope)
            db.rollback()
        db.execute("BEGIN")
        db.execute("UPDATE research_replacements SET reserved_tokens=300 WHERE scope=?", (f.scope,))
        assert not accepted_measured_output(db, f.scope, f.replacement_id, requesting_scope=f.scope)
        db.rollback()


def test_accepted_debit_and_original_hold_still_close_edition_at_cap(measured_output_edition):
    from spe_runtime.v2.edition_budget import accept_measured_output, token_status

    f = measured_output_edition
    accept_measured_output(f.config_path, f.cycle)
    f.adapter.counts = (250, 16)
    for i in range(4):
        call(f.ledger, f.ledger.edition_scopes[1], f"bounded-{i}")
    with pytest.raises(CostGateClosed, match="projected_usage_above_ceiling"):
        call(f.ledger, f.ledger.edition_scopes[2], "over-shared-pool")
    status = token_status(f.config_path, f.cycle)
    assert status["edition"]["remaining"] == 239
    assert status["month"]["remaining"] == 2639
    assert f.adapter.sent == [f.replacement_id, "bounded-0", "bounded-1", "bounded-2", "bounded-3"]


@pytest.fixture
def standing_edition(private_knowledge_config):
    from unittest.mock import AsyncMock

    from spe_runtime.v2.edition_budget import decide_supervision, enroll_supervisor
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_inputs import knowledge_context, opportunity, pin
    from spe_runtime.v2.qualified_worker import Runtime, edition_policy
    from spe_runtime.v2.routes import FinalReviewOutcome

    settings, base = private_knowledge_config
    base_runtime = Runtime(settings)
    adapter = RecordedMeterAdapter(counts=(95, 6))
    routes = adapter.routing.model_dump(mode="json")
    routes["shared_provider"] = "codex"
    routes["providers"]["codex"].update(max_input_bytes=160, max_input_tokens=360, max_output_tokens=24)
    routes["roles"].update({r: {"primary": "codex"} for r in ("synthesis_editor", "buyer_scout", "market_transfer_scout")})
    adapter.routing = ModelRouting.model_validate_json(json.dumps(routes))
    cfg = json.loads(settings.read_bytes())
    cfg.update(models=routes, budget={"stage_tokens": 1100, "edition_tokens": 1100, "monthly_tokens": 4000})
    def make(cycle):
        started = datetime.now(UTC)
        current = {"cycle": cycle, "started": started.isoformat()}
        k = base_runtime.admissions[base].model_copy(update={"cycle_id": cycle, "context": knowledge_context(cycle, started)})
        parent = k.prior_edition
        decision = SimpleNamespace(artifact=SimpleNamespace(pin=parent, review=pin("review", "fixture")),
                                   decision=FinalReviewOutcome.APPROVE, approved_digest=parent.sha256)
        o = opportunity(base_runtime.content, k, {"edition_decision": decision}, {})
        pins = [admit(settings.parent, cfg, current, m) for m in (k, o)]
        settings.write_text(json.dumps({**cfg, "admissions": pins}))
        runtime = Runtime(settings, adapter=adapter)
        for key in pins:
            asyncio.run(runtime.start(SimpleNamespace(start_workflow=AsyncMock()), key))
        editor = runtime.budget_port(o)
        binding = dict(scope=editor.scope, admission=pins[1], run_id=cycle + "-run", activity_id="editor-activity",
                       stage="opportunity", step="synthesis_editor", cycle=cycle, policy=edition_policy(runtime.config))
        def decide(proposal):
            native = {key: val for key, val in binding.items() if key not in {"policy", "cycle"}}
            return decide_supervision(runtime, proposal, **native)
        return SimpleNamespace(config_path=settings, state=runtime.state, runtime=runtime, editor=editor,
                               scope=editor.scope, cycle=cycle, binding=binding, decide=decide,
                               prompt={"question": "z" * 145}, call_id="fictional-editor", adapter=adapter, make=make)
    f = make("first-synthetic-edition")
    assert enroll_supervisor(settings, f.cycle)["provider_calls"] == 0
    return f


def test_standing_supervisor_issues_one_exact_soft_retry_and_handles_future_measured_reply(standing_edition):
    from spe_runtime.v2.edition_budget import enroll_supervisor
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    assert len(prompt_for(f.prompt).encode()) > 160
    # A plain model role cannot propose or grant itself the larger prompt.
    with pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    with closing(f.runtime.ledger.connect()) as db:
        assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (0,)
    first = f.decide(proposal)
    assert first == f.decide(proposal)
    assert (first["status"], first["kind"], first["input_bytes"]) == ("approved", "soft_input", len(prompt_for(f.prompt).encode()))
    with capture_supervision(**f.binding, resume_proposal=proposal):
        for ident, prompt in ((f.call_id, {"question": "x"}), ("substitute", f.prompt)):
            with pytest.raises(CostGateClosed, match="supervisor_resume_mismatch"):
                f.editor.call("synthesis_editor", prompt, call_id=ident)
        first_reply = f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
        assert f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id) == first_reply
    assert f.adapter.sent == [f.call_id]

    # Same installation, freshly qualified later edition, ordinary stored refusal, no repeat send.
    later = f.make("another-synthetic-edition")
    later.adapter.counts = (100, 30)
    with capture_supervision(**later.binding) as notices, pytest.raises(CostGateClosed, match="provider_usage_above_bound"):
        later.editor.call("synthesis_editor", REQUEST, call_id="measured")
    measured, = notices
    decision = later.decide(measured)
    assert (decision["status"], decision["kind"], decision["measured_output"]) == ("approved", "measured_output", 30)
    with capture_supervision(**later.binding, resume_proposal=measured):
        assert later.editor.call("synthesis_editor", REQUEST, call_id="measured").usage.tokens.output_tokens == 30
        with pytest.raises(CostGateClosed, match="supervisor_resume_mismatch"):
            later.editor.call("synthesis_editor", REQUEST, call_id="other")
    assert later.adapter.sent == [f.call_id, "measured"]
    with closing(later.runtime.ledger.connect()) as db:
        assert db.execute("SELECT count(*) FROM supervisor_decisions").fetchone() == (2,)
        assert db.execute("SELECT refusal FROM provider_calls WHERE id='measured'").fetchone() == ("provider_usage_above_bound",)
    assert enroll_supervisor(later.config_path, later.cycle)["standing_supervisor"]


def test_standing_supervisor_denies_hard_bounds_and_unresolved_holds(standing_edition, monkeypatch):
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", {"oversized": "x" * 400}, call_id="too-big")
    assert not notices
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    def lose(*_):
        raise AdapterNotConfigured("lost fixture reply")
    monkeypatch.setattr(f.adapter, "invoke_route", lose)
    with pytest.raises(AdapterNotConfigured):
        f.editor.call("buyer_scout", REQUEST, call_id="unknown")
    decision = f.decide(proposal)
    assert (decision["status"], decision["reason"]) == ("denied", "unresolved_usage")
    with capture_supervision(**f.binding, resume_proposal=proposal), pytest.raises(CostGateClosed, match="supervisor_resume_mismatch"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)


def test_standing_supervisor_never_spends_against_new_or_changed_authority(standing_edition):
    from spe_runtime.v2.edition_budget import decide_supervision
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    native = {key: val for key, val in f.binding.items() if key not in {"policy", "cycle"}}
    with pytest.raises(ValueError, match="different qualified activity"):
        decide_supervision(f.runtime, proposal, **{**native, "admission": "unrelated"})
    f.make("other-current-edition")
    assert f.decide(proposal)["reason"] == "authority_mismatch"
    assert not f.adapter.sent


@pytest.mark.parametrize("wait_for_capacity", [False, True])
def test_standing_supervisor_counts_live_sibling_lease_before_deciding(standing_edition, monkeypatch, wait_for_capacity):
    from concurrent.futures import ThreadPoolExecutor

    from spe_runtime.v2 import edition_budget
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    if wait_for_capacity:
        f.adapter.counts = (340, 10)
        f.editor.call("synthesis_editor", REQUEST, call_id="measured-before")
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    physical, release, waiting = Event(), Event(), Event()
    actual_provider = f.adapter.invoke_route
    actual_wait = edition_budget.wait_for_provider
    def hold_seat(*args):
        physical.set()
        assert release.wait(4)
        return actual_provider(*args)
    def observe_wait(*args):
        waiting.set()
        return actual_wait(*args)
    monkeypatch.setattr(f.adapter, "invoke_route", hold_seat)
    monkeypatch.setattr(edition_budget, "wait_for_provider", observe_wait)
    f.adapter.counts = (95, 6)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(f.editor.call, "buyer_scout", REQUEST, call_id="active-scout")
        try:
            assert physical.wait(2)
            decision = pool.submit(f.decide, proposal)
            if wait_for_capacity:
                assert waiting.wait(2)
                with closing(f.runtime.ledger.connect()) as db:
                    assert db.execute("SELECT count(*) FROM supervisor_decisions").fetchone() == (0,)
            else:
                assert decision.result(2)["status"] == "approved"
                assert not waiting.is_set()
        finally:
            release.set()
        running.result(2)
        assert decision.result(2)["status"] == "approved"


@pytest.mark.parametrize("cap", ["edition", "month"])
def test_standing_supervisor_refuses_new_exposure_above_ordinary_ceiling(standing_edition, cap):
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    f.adapter.counts = (290, 10)
    if cap == "month":
        # Leave 400 tokens in the UTC month. Each earlier edition individually stayed below 1,100.
        for i in range(4):
            previous = f.make(f"earlier-fixture-{i}")
            for j in range(3):
                previous.editor.call("synthesis_editor", REQUEST, call_id=f"past-{j}")
        f = f.make("last-fixture")
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    for i in range(1 if cap == "month" else 3):
        f.editor.call("synthesis_editor", REQUEST, call_id=f"settled-{i}")
    assert f.decide(proposal)["reason"] == "budget_ceiling"
    assert f.call_id not in f.adapter.sent


def test_supervised_retry_keeps_a_lost_physical_outcome_blocked(standing_edition, monkeypatch):
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed, match="input_above_configured_bound"):
        f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    proposal, = notices
    assert f.decide(proposal)["status"] == "approved"
    attempts = []
    def lost(call, *args):
        attempts.append(call.call_id)
        raise AdapterNotConfigured("unconfirmed physical reply")
    monkeypatch.setattr(f.adapter, "invoke_route", lost)
    with capture_supervision(**f.binding, resume_proposal=proposal):
        with pytest.raises(AdapterNotConfigured):
            f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
        with pytest.raises(CostGateClosed, match="call_outcome_unknown"):
            f.editor.call("synthesis_editor", f.prompt, call_id=f.call_id)
    assert attempts == [f.call_id]
