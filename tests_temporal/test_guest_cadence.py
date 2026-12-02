"""A disposable native Schedule, the guest service executable and the ordinary stage worker."""

import asyncio
import json
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec
from temporalio.testing import WorkflowEnvironment
from test_goals_budget import configure_first_cycle, first_cycle_inputs
from test_live_cycle import snapshot
from test_providers import lost_discovery, measured_output_edition, standing_edition  # noqa: F401 - interrupted provider ledger fixture
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401

from spe_runtime.public_sources import ENDPOINTS
from spe_runtime.v2 import guest_cadence as clock
from spe_runtime.v2 import live_cycle
from spe_runtime.v2.contracts import Pin


async def timeline(client, tick):
    messages = []
    for event in (await tick.fetch_history()).events:
        signal = event.workflow_execution_signaled_event_attributes
        if signal.signal_name == "spe.edition-update.v2":
            message, = await client.data_converter.decode(signal.input.payloads)
            messages.append(message)
    return messages


async def scheduled_progress(client, queue, workflow_id):
    anchor = datetime.now(UTC) - timedelta(seconds=1)
    schedule = await client.create_schedule(workflow_id + "-schedule", Schedule(
        action=ScheduleActionStartWorkflow(clock.EditionClock.run, anchor.isoformat(), id=workflow_id, task_queue=queue),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=3))])))
    await schedule.trigger()
    async with asyncio.timeout(15):
        while not (actions := (await schedule.describe()).info.recent_actions):
            await asyncio.sleep(.05)
        action = actions[-1].action
        handle = client.get_workflow_handle(action.workflow_id, run_id=action.first_execution_run_id)
        outcome = await handle.result()
    return outcome["progress"]["calls"], await timeline(client, handle)


def reserve_next(driver, previous_window):
    next_slot = previous_window + timedelta(days=3)

    class FixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return next_slot.astimezone(tz)

    with patch.object(clock, "datetime", FixtureDateTime), patch.object(live_cycle, "datetime", FixtureDateTime):
        return driver.reserve(next_slot, next_slot)


def test_retained_cycle_and_duplicate_edition_window(tmp_path):
    template = tmp_path / "runtime.json"
    template.write_text(json.dumps({"state_dir": "state"}))
    driver = clock.EditionDriver(template)
    now = datetime.now(UTC)
    path = driver.state / "current.json"
    live_cycle.save(path, {"cycle": "held-fixture", "started": (now - timedelta(days=2)).isoformat()})
    assert driver.reserve(now, now) == "held-fixture"
    assert live_cycle.read(path)["cycle"] == "held-fixture"
    live_cycle.save(path, {**live_cycle.read(path), "finished": "approved"})
    saved = {"sha256": "a" * 64}
    live_cycle.save(driver.state / "approved-edition.json", saved)
    assert driver.reserve(now, now) == "held-fixture"
    assert driver.reserve(now - timedelta(days=3), now - timedelta(days=3)) is None
    next_cycle = reserve_next(driver, now)
    assert next_cycle != "held-fixture" and live_cycle.read(path)["cycle"] == next_cycle
    assert driver.reserve(now, now) == "held-fixture"
    assert live_cycle.read(driver.state / "approved-edition.json") == saved
    for unresolved in ("knowledge: no signed output", "knowledge: rejected"):
        live_cycle.save(path, {**live_cycle.read(path), "finished": unresolved})
        with pytest.raises(ValueError, match="requires inspection"):
            reserve_next(driver, now + timedelta(days=3))
        assert live_cycle.read(path)["cycle"] == next_cycle


def fixture_model(tmp, *, stall_scout=False):
    # All model subprocesses in this isolated guest use this local synthetic executable.
    folder = tmp / "bin"
    folder.mkdir()
    binary = folder / "codex"
    binary.write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
req=json.loads(sys.stdin.read().split("\\n",1)[1])
if req.get("desk") == "spe":
    body = {{"fact_ids":[]}}
elif "desk" in req:
    body = {{"result": {{"desk":req["desk"],"coverage":{{"scope":"fixture","status":"partial","missing":["history"]}},
             "fact_ids":[],"proposals":[]}}, "returns":[]}}
elif "artifact_digest" in req:
    body = {{"outcome":"pass","findings":[]}}
elif "bundle" in req:
    if {stall_scout!r}:
        import time
        time.sleep(30)
    body = {{"ideas":[]}}
elif "ideas" in req:
    body = {{"idea_ids":[]}}
else:
    raise ValueError("unexpected fixture call")
with Path({str(tmp / 'calls')!r}).open("a") as f:
    print(req.get("desk") or req.get("task") or "review",file=f)
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":json.dumps(body)}}}}))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":30,"output_tokens":12}}}}))
""")
    binary.chmod(0o700)
    return folder


def prepare_research_fixture(template, state, current, monkeypatch):
    """Freeze the ordinary source review and ballot with local publisher and model responses."""
    import httpx
    from test_source_catalog import catalog_http

    from spe_runtime.v2 import public_search
    from spe_runtime.v2.provider_routing import RoutedAdapter
    from spe_runtime.v2.research_notebook import Notebook
    from spe_runtime.v2.truth_loop import scope_of

    def article(source):
        body = f"Fictional {source} published its measurements."
        if source in ("arxiv-serving", "arxiv-video-serving"):
            suffix = "11111" if source == "arxiv-serving" else "22222"
            row = {"id": f"10.48550/arxiv.2611.{suffix}", "attributes": {
                "url": f"https://arxiv.org/abs/2611.{suffix}", "titles": [{"title": source}],
                "dates": [{"date": "2026-11-28T12:00:00Z", "dateType": "Submitted"}],
                "descriptions": [{"description": body, "descriptionType": "Abstract"}]}}
            return httpx.Response(200, json={"data": [row]})
        if source in ("coreweave", "together", "amd-news"):
            return httpx.Response(200, text=f"<rss><channel><item><title>{source}</title>"
               f"<link>https://example.org/{source}</link><pubDate>Sat, 28 Nov 2026 12:00:00 GMT</pubDate>"
               f"<description>{body}</description></item></channel></rss>")

    def model(route, prompt):
        req = json.loads(prompt.partition("\n")[2])
        task = req["task"]
        if task == "select_public_sources":
            reply = {"rows": [[r["index"], "context", "livepeer", "Fixture background."] for r in req["candidates_as_data"]]}
        elif task == "choose_public_research_avenues":
            reply = {"prioritize": [], "deprioritize": []}
        elif task == "plan_public_discovery":
            reply = {"menu": [{"engine": e, "query": q, "gap": "Evidence", "why": "Check counts."}
                              for e, q in (("github","builds"), ("hn","red video"), ("hn","green video"), ("hn","blue video"))],
                     "selected": [0]}
        elif task == "choose_discovery_searches":
            reply = {"selected": [1, 2, 3]}
        elif task == "assess_discovery_leads":
            reply = {"keep": [[i, "Read the source."] for i in (0, 1, 3, 5)]}
        else:
            assert task == "select_world_research"
            reply = {"items": [{"index": r["index"], "event": r["source"], "claim": r["excerpt"].splitlines()[-1],
                               "quote": r["excerpt"].splitlines()[-1], "limitation": "Single report.",
                               "relevance": "Review the measurements.", "repeat_of": None}
                              for r in req["candidates_as_data"]
                              if r["source"] in ("arxiv-serving","arxiv-video-serving","coreweave","together","amd-news")]}
        return json.dumps(reply), (30, 12)

    def lookup(engine, query):
        assert engine == "hn"
        return [{"url": f"https://example.org/{query.split()[0]}-{i}", "title": "Fixture lead", "snippet": ""}
                for i in range(3 if query == "red video" else 2)]

    started = datetime.fromisoformat(current["started"])
    context = live_cycle.knowledge_context(current["cycle"], started)
    with monkeypatch.context() as mp:
        _, unavailable = catalog_http(mp, article)
        unavailable["hpcwire-gpu"] = 403
        mp.setattr(RoutedAdapter, "run_subscription", staticmethod(model))
        mp.setattr(public_search, "search_public", lookup)
        snapshots = live_cycle.collect(state, current["cycle"], started, current["source_catalog"])
        Notebook(state, scope_of("default", context)).save_source_update(0, text="Fixture guidance.", share=True)
        selected = live_cycle.prepare_source_review(template, state, current, snapshots)
        live_cycle.prepare_source_review(template, state, current, snapshots, discovery=True)
        ballot = live_cycle.prepare_world_research(template, state, current, snapshots, selected, context)
        assert len(ballot.items) == 5


@pytest.mark.skipif(not shutil.which("temporal"), reason="requires the installed Temporal CLI")
@pytest.mark.parametrize("decision", ["approve", "reject", "scout_timeout"])
def test_native_tick_preserves_real_pending_review_across_guest_worker_restart(tmp_path, authority, decision, monkeypatch):  # noqa: F811
    cli = shutil.which("temporal")
    template = configure_first_cycle(tmp_path, authority)
    state = live_cycle.private_dir(template.parent / "state")
    config = live_cycle.read(template)
    config.update(source_catalog="gpu-market-v1" if decision == "approve" else "livepeer-7", private_context_file="context.json")
    packet = template.parent / "context.json"
    packet.write_text(json.dumps({"context_id":"synthetic", "context_version":"1", "classification":"private",
                                  "sources":[{"id":"fixture"}], "premises":["Use the fixture inputs."]}))
    packet.chmod(0o600)
    folder = fixture_model(tmp_path, stall_scout=decision == "scout_timeout")
    service_env = {**os.environ, "PATH": str(folder) + ":/usr/bin:/bin"}
    if decision == "scout_timeout":
        # Shorten the real subprocess deadline in this disposable worker. The sleeping CLI must actually time out.
        (folder / "sitecustomize.py").write_text(
            "from spe_runtime.v2 import provider_routing as routing\n"
            "routing.subscription_timeout = lambda route: 4\n")
        service_env["PYTHONPATH"] = os.pathsep.join((str(folder), os.environ.get("PYTHONPATH", "")))
    first_cycle_inputs(template, (authority[0] + timedelta(days=2)).isoformat())
    live_cycle.save(template, config)
    current = live_cycle.load_cycle(state, private_v1=True, source_catalog=config["source_catalog"])
    live_cycle.bind_cycle_context(template, config, state, current)
    manifest = live_cycle.knowledge(state, current["cycle"],
                                    [snapshot(k, authority[0]) for k in ENDPOINTS], ("test-issuer",),
                                    private_context=Pin.model_validate(current["private_context"]))
    if decision == "approve":
        prepare_research_fixture(template, state, current, monkeypatch)
    else:
        live_cycle.admit(template.parent, config, current, manifest)
    live_cycle.save(state / "approved-edition.json", manifest.prior_edition.model_dump())

    async def run():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli, ip="127.0.0.1") as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            live_cycle.save(template, config)
            name = config["server"]["task_queue"] + "-cadence-v1"
            service = None
            private_log = tmp_path / "service.log"

            async def start():
                with private_log.open("a") as output:
                    return await asyncio.create_subprocess_exec(sys.executable, "-m", "spe_runtime.v2.guest_cadence",
                                "--config", str(template), env=service_env, stdout=output, stderr=output)

            async def until(check, seconds=45):
                async with asyncio.timeout(seconds):
                    while True:
                        if service.returncode is not None:
                            pytest.fail(private_log.read_text())
                        value = await check()
                        if value:
                            return value
                        await asyncio.sleep(.15)

            async def registered():
                return name in private_log.read_text()

            async def pending():
                return next(state.glob("reports/*/pending-review.json"), None)

            async def overlapped():
                return (await rehearsal.describe()).info.num_actions_skipped_overlap

            try:
                service = await start()
                await until(registered)
                installed = await env.client.get_schedule_handle(name).describe()
                assert installed.schedule.state.paused and installed.info.next_action_times
                # Only this disposable schedule compresses days into seconds. Leave the installed policy intact.
                anchor = datetime.now(UTC) - timedelta(seconds=1)
                rehearsal = await env.client.create_schedule("rehearsal-clock", Schedule(
                    action=ScheduleActionStartWorkflow(clock.EditionClock.run, anchor.isoformat(),
                                                       id="rehearsal-tick", task_queue=name),
                    spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=2))]),
                    policy=installed.schedule.policy,
                ))
                path = await until(pending)
                held = live_cycle.read(path)
                await until(overlapped)
                action, = (await rehearsal.describe()).info.running_actions
                from temporalio.api.sdk.v1 import WorkflowMetadata
                tick = env.client.get_workflow_handle(action.workflow_id, run_id=action.first_execution_run_id)
                ready_message = "Knowledge is ready for your review. The edition is waiting for your decision."

                async def current_review():
                    metadata = await tick.query("__temporal_workflow_metadata", result_type=WorkflowMetadata)
                    return metadata.current_details == ready_message

                await until(current_review)
                assert (await timeline(env.client, tick)).count(ready_message) == 1
                calls_before = (tmp_path / "calls").read_text()
                service.terminate()
                await asyncio.wait_for(service.wait(), 15)
                path.unlink()
                service = await start()
                await until(pending, 65)
                assert live_cycle.read(path) == held
                assert (await rehearsal.describe()).info.running_actions == [action]
                assert live_cycle.read(state / "current.json")["cycle"] == current["cycle"]
                assert (tmp_path / "calls").read_text() == calls_before
                await rehearsal.pause(note="Fixture complete")
                assert (await rehearsal.describe()).schedule.state.paused
                # The disposable signer represents an explicit fixture reviewer at the recovered gate.
                choice = "approve" if decision == "scout_timeout" else decision
                review = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "spe_runtime.v2.review_form", "--action", choice,
                    "--config", str(template.with_name("active.json")), "--pending", str(path), "--cli",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                output, _ = await asyncio.wait_for(review.communicate((choice + "\n").encode()), 25)
                assert review.returncode == 0, output.decode()
                tick = env.client.get_workflow_handle(action.workflow_id, run_id=action.first_execution_run_id)
                if decision == "scout_timeout":
                    from temporalio.client import WorkflowFailureError
                    with pytest.raises(WorkflowFailureError) as stopped:
                        await asyncio.wait_for(tick.result(), 30)
                    failed, = stopped.value.cause.cause.details
                    assert failed["reason"] == "provider_cli_timeout" and failed["no_shortlist"]
                    role = failed["agent_role"]
                    assert role in live_cycle.SCOUT_ROLES
                    assert failed["calls"] == {"received": 0, "in_flight": 0, "uncertain": 3}
                    messages = await timeline(env.client, tick)
                    assert messages.count("Three Opportunity scouts are running at the same time.") == 1
                    assert messages[-1] == (f"The {role.replace('_', ' ')} timed out. No Opportunity replies were confirmed. "
                        "3 calls have unknown outcomes. There is no shortlist to review. Plan did not start.")
                    assert all("editor kept no opportunities" not in message for message in messages)
                    assert "plan" not in live_cycle.read(state / "current.json")["stages"]
                    return
                outcome = await asyncio.wait_for(tick.result(), 30)
                assert outcome["status"] == "completed" and outcome["cycle"] == current["cycle"]
                closed = live_cycle.read(state / "current.json")
                parent = live_cycle.read(state / "approved-edition.json")
                if decision == "reject":
                    assert closed["finished"] == "knowledge: rejected" and closed["rejection_receipt"]
                    assert set(closed["stages"]) == {"knowledge"}
                    assert parent == manifest.prior_edition.model_dump()
                else:
                    assert closed["finished"] == "no new opportunities"
                messages = await timeline(env.client, tick)
                assert messages.count("Knowledge is ready for your review. The edition is waiting for your decision.") == 1
                if decision == "reject":
                    assert messages[-1] == "You declined Knowledge. The edition ended at your decision."
                else:
                    assert ("3 public searches returned 7 results. The researcher shortlisted 4. "
                            "Of 3 pages checked, 0 could be read and 3 were unavailable. "
                            "The reader did not support 3 links. After reviewing saved guidance, the researcher changed the search route from GitHub to Hacker News.") in messages
                    assert ("World research selected 5 articles for review, including 2 research papers, "
                            "2 competitor news articles and 1 GPU market article.") in messages
                    assert any("1 unavailable source because access was denied (HTTP 403)" in message for message in messages)
                    assert "You approved Knowledge. Opportunity can now use the approved edition." in messages
                    assert messages[-1] == "The editor kept no opportunities. There was nothing to send to planning."
                driver = clock.EditionDriver(template)
                assert driver.reserve(datetime.now(UTC), anchor) == current["cycle"]
                next_cycle = reserve_next(driver, anchor)
                assert next_cycle != current["cycle"] and live_cycle.read(state / "approved-edition.json") == parent
                sys.stdout.write(f"Natural tick {action.workflow_id} / {action.first_execution_run_id}; "
                                 f"same signed-review binding after service replacement; "
                                 f"{len(calls_before.splitlines())} fixture model calls unchanged. "
                                 f"Explicit fixture {decision} closed the edition; next window retained its parent.\n")
            except Exception:
                print(private_log.read_text())
                raise
            finally:
                if service and service.returncode is None:
                    service.terminate()
                    await asyncio.wait_for(service.wait(), 15)

    asyncio.run(run())


@pytest.mark.skipif(not shutil.which("temporal"), reason="requires the installed Temporal CLI")
def test_scheduled_failure_keeps_real_provider_progress_in_temporal(tmp_path, authority, monkeypatch):  # noqa: F811
    from temporalio.client import WorkflowFailureError
    from temporalio.worker import Worker
    from test_live_source_review import saved_public_intake
    from spe_runtime.v2.live_inputs import source_rights, knowledge_context
    from spe_runtime.v2.research_notebook import Notebook
    from spe_runtime.v2.truth_loop import scope_of

    template = configure_first_cycle(tmp_path, authority)
    config = live_cycle.read(template)
    config.update(source_catalog="livepeer-7", private_context_file="context.json")
    state = live_cycle.private_dir(template.parent / "state")
    current = live_cycle.load_cycle(state, private_v1=True)
    cycle = current["cycle"]
    private = "FICTIONAL-NOTE-MUST-STAY-PRIVATE"
    packet = template.parent / "context.json"
    packet.write_text(json.dumps({"context_id": "fiction", "context_version": "1", "classification": "private",
                                 "sources": [{"id": "fixture"}], "premises": [private]}))
    packet.chmod(0o600)
    saved_public_intake(state, cycle, current["started"], policy_revision=source_rights("livepeer-7").sha256)
    book = Notebook(state, scope_of("default", knowledge_context(cycle, datetime.fromisoformat(current["started"]))))
    book.save_source_update(0, text=private, share=True)
    executable = tmp_path / "codex"
    executable.write_text(f"""#!{sys.executable}
import json,sys,time
from pathlib import Path
q=json.loads(sys.stdin.read().split("\\n",1)[1])
task=q['task']
if task=='select_public_sources':
    out={{'rows':[[r['index'],'context','livepeer','Fictional background.'] for r in q['candidates_as_data']]}}
elif task=='choose_public_research_avenues':
    out={{'prioritize':[],'deprioritize':[]}}
elif task=='plan_public_discovery':
    out={{'menu':[{{'engine':'hn','query':'video workflows','gap':'User need','why':'Inspect a public report'}}],'selected':[0]}}
elif task=='choose_discovery_searches':
    Path({str(tmp_path / 'invoked')!r}).touch()
    while not Path({str(tmp_path / 'release')!r}).exists(): time.sleep(0.05)
    sys.stderr.write({private!r})
    sys.exit(0)
else: sys.exit(1)
print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':json.dumps(out)}}}}))
print(json.dumps({{'type':'turn.completed','usage':{{'input_tokens':30,'output_tokens':12}}}}))
""")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    async def run():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal"),
                                                         ip="127.0.0.1") as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            live_cycle.save(template, config)
            driver = clock.EditionDriver(template)
            queue = "fixture-clock-progress"
            async with Worker(env.client, task_queue=queue, workflows=[clock.EditionClock], activities=[driver.advance],
                              max_heartbeat_throttle_interval=timedelta(milliseconds=100)):
                anchor = datetime.now(UTC) - timedelta(seconds=1)
                schedule = await env.client.create_schedule("fixture-progress", Schedule(
                    action=ScheduleActionStartWorkflow(clock.EditionClock.run, anchor.isoformat(),
                                                       id="fixture-first", task_queue=queue),
                    spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=3))])))
                await schedule.trigger()
                try:
                    async with asyncio.timeout(18):
                        while not (tmp_path / "invoked").exists():
                            await asyncio.sleep(.1)
                        action, = (await schedule.describe()).info.running_actions
                        tick = env.client.get_workflow_handle(action.workflow_id, run_id=action.first_execution_run_id)
                        for _ in range(70):
                            desc = await tick.describe()
                            activity_info, = desc.raw_description.pending_activities
                            details = await env.client.data_converter.decode(activity_info.heartbeat_details.payloads)
                            if details and isinstance(details[0], dict) and details[0].get("operation") == "choose_discovery_searches":
                                break
                            await asyncio.sleep(.1)
                finally:
                    (tmp_path / "release").touch()
                with pytest.raises(WorkflowFailureError) as stopped:
                    await asyncio.wait_for(tick.result(), 15)
                cause = stopped.value.cause.cause
                assert cause.details, "The failed scheduled activity discarded every detail."
                failed, = cause.details
                assert failed["stage"] == "knowledge" and failed["operation"] == "choose_discovery_searches"
                assert failed["agent_role"] == "desk_analyst"
                assert failed["calls"] == {"received": 3, "in_flight": 0, "uncertain": 1}
                assert failed["reason"] == "provider_completion_unconfirmed"
                assert details[0]["calls"] == {"received": 3, "in_flight": 1, "uncertain": 0}
                history = await tick.fetch_history()
                assert private not in history.to_json() and "video workflows" not in history.to_json()
                milestones = await timeline(env.client, tick)
                assert "Knowledge selected 0 records for analysis, kept 7 for background and skipped 0." in milestones
                assert "The model stopped while choosing public searches. Its completion was unconfirmed. 3 replies were saved. 1 call has an unknown outcome." in milestones
                visible = json.dumps([details, failed, milestones, str(cause)])
                assert all(value not in visible for value in (private, "video workflows", str(tmp_path)))

    asyncio.run(run())

@pytest.mark.parametrize("loses_reply", [False, True])
def test_progress_preserves_original_hold_and_separate_replacement_status(lost_discovery, monkeypatch, loses_reply):
    from contextlib import closing
    from spe_runtime.v2 import edition_progress
    from spe_runtime.v2.model_port import AdapterNotConfigured

    ledger, adapter, discover, _, terms = lost_discovery
    state = ledger.path.parent
    (state / "provider-ledger.db").symlink_to(ledger.path)
    assert "research_replacements" not in edition_progress.counts(state, terms[0], None)
    replacement_id = ledger.authorize_research_replacement(*terms)

    def status(active_row=None):
        summary = edition_progress.counts(state, terms[0], active_row)
        replacement, = summary["research_replacements"]
        assert replacement["original_tokens_held"] == terms[-1]
        assert replacement["original_measured_tokens"] is None
        return summary, replacement

    before, replacement = status()
    assert before["received"] == 5 and before["uncertain"] == 1
    assert replacement["status"] == "authorized" and replacement["measured_tokens"] is None
    invoke = adapter.invoke_route

    def invoke_replacement(call, route, prompt):
        with closing(ledger.connect()) as db:
            rowid, = db.execute("SELECT rowid FROM provider_calls WHERE scope=? AND id=?",
                                (terms[0], replacement_id)).fetchone()
        live, replacement = status(rowid)
        assert (live["received"], live["in_flight"], live["uncertain"]) == (5, 1, 1)
        assert replacement["status"] == "in_flight" and replacement["measured_tokens"] is None
        if loses_reply:
            raise AdapterNotConfigured("fixture lost response")
        return invoke(call, route, prompt)

    monkeypatch.setattr(adapter, "invoke_route", invoke_replacement)
    if loses_reply:
        with pytest.raises(AdapterNotConfigured, match="lost response"):
            discover()
        after, replacement = status()
        assert (after["uncertain"], replacement["status"], replacement["measured_tokens"]) == (2, "uncertain", None)
    else:
        discover()
        after, replacement = status()
        assert (after["received"], after["uncertain"], replacement["status"]) == (6, 1, "completed")
        assert replacement["measured_tokens"] == sum(adapter.counts)


@pytest.mark.skipif(not shutil.which("temporal"), reason="requires the installed Temporal CLI")
def test_native_signal_explains_accepted_measured_replacement(measured_output_edition):  # noqa: F811
    import socket
    from contextlib import closing

    from temporalio import activity
    from temporalio.worker import Worker

    from spe_runtime.v2 import edition_progress
    from spe_runtime.v2.edition_budget import accept_measured_output

    saved = measured_output_edition
    driver = clock.EditionDriver(saved.config_path)

    def physical_calls():
        with closing(saved.ledger.connect()) as db:
            return db.execute("SELECT id,usage,refusal FROM provider_calls WHERE scope=? ORDER BY rowid",
                              (saved.scope,)).fetchall()

    recorded = physical_calls()
    before = edition_progress.counts(driver.state, saved.scope, None)
    refused, = before["research_replacements"]
    assert refused["status"] == "refused"
    physical, = [row for row in recorded if row[0] == saved.replacement_id]
    tokens = json.loads(physical[1])["tokens"]
    measured = tokens["input_tokens"] + tokens["output_tokens"]
    assert physical[2] == "provider_usage_above_bound" and refused["measured_tokens"] == measured
    held = refused["original_tokens_held"]

    @activity.defn(name=clock.ADVANCE)
    async def read_stored_progress(slot: str, window: str) -> dict:
        # Exercise the native cadence publisher on the unchanged, physical provider rows.
        receiver, sender = socket.socketpair(type=socket.SOCK_DGRAM)
        with receiver, sender:
            receiver.setblocking(False)
            sender.send(json.dumps({"stage": "knowledge", "operation": "stage_workflow", "scope": saved.scope}).encode())
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
            await child.wait()
            return await driver.monitor(child, receiver, saved.cycle, slot)

    async def run():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal"),
                                                         ip="127.0.0.1") as env:
            queue = "accepted-replacement-fixture"
            async with Worker(env.client, task_queue=queue, workflows=[clock.EditionClock], activities=[read_stored_progress]):
                prior, prior_messages = await scheduled_progress(env.client, queue, "before-enrollment")
                assert prior == before and prior_messages == []
                accept_measured_output(saved.config_path, saved.cycle)
                after, messages = await scheduled_progress(env.client, queue, "after-enrollment")
                assert messages == [
                    "This edition accepted the desk analyst replacement reply. "
                    "The first check refused it for exceeding the output limit. "
                    f"It used {measured:,} measured tokens within its reservation. "
                    f"The earlier call still holds {held:,} tokens because its usage is unknown."]
                replacement, = after["research_replacements"]
                assert replacement == {**refused, "status": "accepted_measured_output",
                                       "agent_role": "desk_analyst", "recorded_refusal": physical[2]}
                assert after["received"] == before["received"] and after["uncertain"] == before["uncertain"]
                assert physical_calls() == recorded

    asyncio.run(run())


@pytest.mark.skipif(not shutil.which("temporal"), reason="requires the installed Temporal CLI")
@pytest.mark.parametrize("kind,allow", [("soft_input", True), ("soft_input", False), ("measured_output", True)],
                         ids=["approved", "denied", "reuse"])
def test_native_editor_supervisor_signal_survives_reporter_replacement(standing_edition, monkeypatch, kind, allow):  # noqa: F811
    import socket

    from temporalio import activity
    from temporalio.worker import Worker

    from spe_runtime.v2 import edition_progress
    from spe_runtime.v2.model_port import AdapterNotConfigured, CostGateClosed
    from spe_runtime.v2.provider_ledger import capture_supervision

    f = standing_edition
    prompt = f.prompt
    if kind == "measured_output":
        f.adapter.counts = (95, 30)
        prompt = {"question": "A fictional editor check."}
    with capture_supervision(**f.binding) as notices, pytest.raises(CostGateClosed):
        f.editor.call("synthesis_editor", prompt, call_id=f.call_id)
    proposal, = notices
    driver = clock.EditionDriver(f.config_path)
    decision = None
    recovered = []

    @activity.defn(name=clock.ADVANCE)
    async def report(slot: str, window: str) -> dict:
        receiver, sender = socket.socketpair(type=socket.SOCK_DGRAM)
        with receiver, sender, monkeypatch.context() as patch:
            receiver.setblocking(False)
            patch.setattr(edition_progress, "writer", sender.fileno())
            edition_progress.emit(stage="opportunity", operation="stage_workflow", scope=f.binding["scope"])
            if decision and activity.info().attempt > 1:
                # A repeated delivery has the same durable identity as the missed notice.
                edition_progress.supervisor("opportunity", "synthesis_editor", decision)
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
            await child.wait()
            result = await driver.monitor(child, receiver, f.binding["cycle"], slot)
            if decision and activity.info().attempt == 1:
                recovered.append(result["progress"].get("summary"))
                if recovered[-1]:
                    raise RuntimeError("Replace this disposable reporter after its first ledger read.")
            return result

    async def run():
        nonlocal decision
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal"),
                                                         ip="127.0.0.1") as env:
            queue = "editor-supervisor-fixture"
            async with Worker(env.client, task_queue=queue, workflows=[clock.EditionClock], activities=[report]):
                _, before = await scheduled_progress(env.client, queue, "pending-editor")
                assert before == []
                if not allow:
                    def lost(*_):
                        raise AdapterNotConfigured("Lost fixture reply")
                    monkeypatch.setattr(f.adapter, "invoke_route", lost)
                    with pytest.raises(AdapterNotConfigured):
                        f.editor.call("buyer_scout", {"question": "A fictional scout check."}, call_id="unresolved")
                decision = f.decide(proposal)
                assert decision["status"] == ("approved" if allow else "denied")
                if kind == "soft_input":
                    size = decision["input_bytes"]
                    expected = f"The editor requested {size:,} input bytes."
                if kind == "measured_output":
                    expected = ("The editor's saved reply used 125 measured tokens. "
                                f"The supervisor approved reusing it within the {decision['reserved_tokens']:,}-token limit. "
                                "The workflow can use the saved reply without sending another model request.")
                elif allow:
                    expected += (f" The supervisor approved up to {size:,} bytes for this request. "
                                 f"The {decision['reserved_tokens']:,}-token limit still applies. "
                                 "Only the editor was cleared to retry.")
                else:
                    assert decision["reason"] == "unresolved_usage"
                    expected += " The supervisor denied the request. Usage from an earlier call is still unknown."
                sends = list(f.adapter.sent)
                _, messages = await scheduled_progress(env.client, queue, "decided-editor")
                assert messages == [expected]
                assert recovered == [expected]
                assert f.adapter.sent == sends

    asyncio.run(run())


def test_monitor_counts_interleaved_desk_processes_and_lost_reply(tmp_path, monkeypatch):
    import socket

    from temporalio.client import Client
    from temporalio.testing import ActivityEnvironment
    from test_providers import config

    from spe_runtime.v2 import edition_progress
    from spe_runtime.v2.provider_ledger import Budget, ProviderLedger
    from spe_runtime.v2.provider_routing import ProviderCompletionError, RoutedAdapter

    settings = tmp_path / "runtime.json"
    settings.write_text(json.dumps({"state_dir": "."}))
    driver = clock.EditionDriver(settings)
    ledger = ProviderLedger(tmp_path / "provider-ledger.db", RoutedAdapter(config(), enabled=True),
                            Budget(stage_tokens=10000, monthly_tokens=10000))
    desks = ("spe", "livepeer", "world_technology", "market_competitor")
    executable = tmp_path / "codex"
    executable.write_text(f"""#!{sys.executable}
import json,sys,time
from pathlib import Path
folder=Path({str(tmp_path)!r})
desk=json.loads(sys.stdin.read().partition("\\n")[2])["desk"]
(folder/(desk+".running")).touch()
while not (folder/(desk+".release")).exists(): time.sleep(.02)
if desk=="spe": sys.exit(9)
print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"{{}}"}}}}))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":8,"output_tokens":3}}}}))
""")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    async def run():
        recv, send = socket.socketpair(type=socket.SOCK_DGRAM)
        with recv, send:
            recv.setblocking(False)
            monkeypatch.setattr(edition_progress, "writer", send.fileno())
            # This is the same attempt-scoped transport used by the ordinary scheduler.
            edition_progress.emit(stage="knowledge", operation="stage_workflow", scope="fixture-knowledge")
            calls = {desk: asyncio.create_task(asyncio.to_thread(
                ledger.scoped("fixture-knowledge").call, "desk_analyst", {"desk": desk}, call_id=desk)) for desk in desks}
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", "input()",
                                                         stdin=asyncio.subprocess.PIPE)
            monitor = None
            try:
                async with asyncio.timeout(8):
                    while not all((tmp_path / (desk + ".running")).exists() for desk in desks):
                        await asyncio.sleep(.03)
                (tmp_path / "spe.release").touch()
                with pytest.raises(ProviderCompletionError):
                    await calls["spe"]
                sdk = ActivityEnvironment(client=await Client.connect("127.0.0.1:1", lazy=True))
                observed = asyncio.Queue()
                sdk.on_heartbeat = observed.put_nowait
                monitor = asyncio.create_task(sdk.run(driver.monitor, child, recv, "fixture", "slot"))
                for i, desk in enumerate(desks[1:]):
                    async with asyncio.timeout(6):
                        while True:
                            beat = await observed.get()
                            if beat["calls"]["received"] == i:
                                break
                    assert beat["calls"] == {"received": i, "in_flight": 3 - i, "uncertain": 1}
                    assert {row["desk"] for row in beat["active_agents"]} == set(desks[i + 1:])
                    # A new monitor starts with no dispatch datagrams. Its read-only lease check still sees these calls.
                    recovered = edition_progress.counts(tmp_path, "fixture-knowledge", {}, include_agents=True)
                    assert recovered == {**beat["calls"], "active_agents": beat["active_agents"]}
                    assert all(row["agent_role"] == "desk_analyst" for row in beat["active_agents"])
                    (tmp_path / (desk + ".release")).touch()
                    await calls[desk]
            finally:
                for desk in desks:
                    (tmp_path / (desk + ".release")).touch()
                await asyncio.gather(*calls.values(), return_exceptions=True)
                await child.communicate(b"done\n")
                if monitor:
                    await monitor

    asyncio.run(run())


def test_private_cycle_freezes_role_grades_before_model_work(tmp_path, authority, monkeypatch):  # noqa: F811
    from spe_runtime.v2 import phoenix_grading
    from spe_runtime.v2.live_inputs import knowledge_context
    from spe_runtime.v2.model_port import ModelReply
    from spe_runtime.v2.provider_routing import usage_for
    from spe_runtime.v2.qualified_worker import Runtime, edition_budget_port

    template = configure_first_cycle(tmp_path, authority)
    config = live_cycle.read(template)
    config.update(private_context_file="context.json", phoenix_grading={
        "enabled": True, "endpoint": "http://127.0.0.1:6006", "project": "fixture",
        "grader": "human", "content": "review_text"})
    packet = template.parent / "context.json"
    packet.write_text(json.dumps({"context_id": "fixture", "context_version": "1", "classification": "private",
                                  "sources": [{"id": "fixture"}], "premises": ["Sample."]}))
    packet.chmod(0o600)
    live_cycle.save(template, config)
    rt = Runtime(template)
    rt.adapter.enabled = True
    reads, prompts, observed = [], [], []

    def previous(state, *, cycle, **kwargs):
        reads.append(cycle)
        return {"knowledge": {"desk_analyst": list(observed)}} if observed else {}

    def local_actor(call, route, prompt):
        prompts.append(json.loads(prompt.split("\n", 1)[1]))
        return ModelReply(output={"recorded": True}, usage=usage_for(call, route, (12, 4)))

    def start():
        current = live_cycle.load_cycle(rt.state, private_v1=True)
        live_cycle.bind_cycle_context(template, config, rt.state, current)
        return current

    def send(current, role, ident, *, namespace="default", stage="knowledge"):
        cycle = current["cycle"]
        context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
        if stage != "knowledge":
            context = context.model_copy(update={"operation_id": cycle + "-" + stage})
        port = edition_budget_port(rt.ledger, namespace, stage, context, cycle)
        port.call(role, {"task": "fixture"}, call_id=ident)
        return prompts[-1]

    monkeypatch.setattr(phoenix_grading, "previous_role_grades", previous)
    monkeypatch.setattr(rt.adapter, "invoke_route", local_actor)
    first = start()
    assert "previous_role_grades_as_data" not in send(first, "desk_analyst", "first")
    observed.append({"source_cycle": first["cycle"], "evaluator": "human", "criterion": "grounding",
                     "score": 0.5, "reason": "Separate assumptions from observations.",
                     "suggestion": "Cite the observation that supports each claim."})
    # A grade received after the run began cannot alter a pending or retried prompt.
    live_cycle.bind_cycle_context(template, config, rt.state, first)
    assert "previous_role_grades_as_data" not in send(first, "desk_analyst", "pending")
    live_cycle.save(rt.state / "current.json", {**first, "finished": "no new opportunities"})
    second = start()
    matching = send(second, "desk_analyst", "second")
    assert matching["previous_role_grades_as_data"] == observed
    assert all(name not in matching for name in ("decision", "approved_output", "envelope"))
    assert "previous_role_grades_as_data" not in send(second, "reviewer", "other-role")
    assert "previous_role_grades_as_data" not in send(second, "desk_analyst", "other-project", namespace="another")
    assert "previous_role_grades_as_data" not in send(second, "desk_analyst", "other-stage", stage="opportunity")
    observed.clear()
    live_cycle.bind_cycle_context(template, config, rt.state, second)
    before = len(prompts)
    send(second, "desk_analyst", "second")
    assert len(prompts) == before  # No new physical actor call after replaying the frozen prompt.
    assert send(second, "desk_analyst", "second-again") == matching
    assert reads == [first["cycle"], second["cycle"]]
