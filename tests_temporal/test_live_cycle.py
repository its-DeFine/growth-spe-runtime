"""The live runner's input and review boundaries, without provider calls."""

import json
from datetime import UTC, datetime

from test_qualified_worker import authority  # noqa: F401

from spe_runtime.public_sources import ENDPOINTS
from spe_runtime.v2.live_inputs import knowledge, opportunity
from spe_runtime.v2.qualified_worker import edition_content, private_dir


def snapshot(source, when):
    return {
        "source": source,
        "retrieved_at": when.isoformat(),
        "response_sha256": "a" * 64,
        "records": [
            {"record_id": "42", "url": ENDPOINTS[source], "text": "Source date: unknown. Public text."}
        ],
        "provenance": [{"id": "42", "source_updated_at": None}],
    }


def test_seven_pinned_observations_and_no_invented_authority(tmp_path):
    import pytest

    state = private_dir(tmp_path / "state")
    now = datetime.now(UTC)
    manifest = knowledge(state, "live-test", [snapshot(k, now) for k in ENDPOINTS], ("reviewer",))
    assert [b.source_id for b in manifest.batches] == list(ENDPOINTS)
    assert all(b.coverage.status == "partial" for b in manifest.batches)
    for batch in manifest.batches:
        (record,) = batch.records
        assert json.loads((state / record.content.private_path).read_bytes())["record"]["text"].endswith(
            "Public text."
        )
    assert {f.source_pin for f in manifest.source_facts} <= {
        b.records[0].content.pin.sha256 for b in manifest.batches
    }
    assert all(f.slot not in {"spe.budget.approved", "spe.charter.goal"} for f in manifest.source_facts)
    with pytest.raises(ValueError, match="signed edition approval"):
        opportunity(edition_content(state), manifest, {}, {})


async def submit_item_form(command, exclude):
    """Drive the owner's actual launcher and form using only its rendered controls."""
    import asyncio
    import re
    from urllib.parse import urlsplit

    import httpx

    proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        url = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode().strip()
        assert url.startswith("http://127.0.0.1:"), (await proc.stderr.read()).decode()
        origin = "http://" + urlsplit(url).netloc
        async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
            html = (await client.get(url)).raise_for_status().text
            data = {"draft": re.search(r'name="draft" value="([0-9a-f]+)"', html)[1]}
            fields = re.findall(r"<fieldset>(.*?)</fieldset>", html, re.DOTALL)
            assert any(exclude in field for field in fields)
            for field in fields:
                keep = re.search(r'name="(keep-\d+)"', field)[1]
                comment = re.search(r'name="(note-\d+)"', field)[1]
                data[comment] = ""
                if exclude not in field:
                    data[keep] = "yes"
                    if "livepeer.network.protocol_version" in field:
                        data[comment] = "Keep the release date."
            invalid = await client.post(url + "submit", headers={"Origin": origin}, data=data)
            assert invalid.status_code == 400 and "Give a reason" in invalid.text
            for field in fields:
                if exclude in field:
                    data[re.search(r'name="(note-\d+)"', field)[1]] = "Wait for stronger evidence."
            forbidden = await client.post(url + "submit", headers={"Origin": "http://example.invalid"}, data=data)
            assert forbidden.status_code == 403
            confirmed = await client.post(url + "submit", headers={"Origin": origin}, data=data)
            assert confirmed.status_code == 200 and "Recorded change" in confirmed.text, confirmed.text
        assert await asyncio.wait_for(proc.wait(), 5) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def test_isolated_temporal_cycle_waits_for_three_signatures(tmp_path, authority, monkeypatch):  # noqa: F811
    """Exercise the normal runner on a disposable server, with synthetic source, model and identity inputs."""
    import asyncio
    import shutil
    import subprocess
    import sys
    from datetime import timedelta

    import pytest
    from conftest import CLONE
    from temporalio.testing import WorkflowEnvironment
    from test_factbook_form import TEST_SIGN

    from spe_runtime.v2 import live_cycle
    from spe_runtime.v2.factbook_intake import LocalSigner
    from spe_runtime.v2.knowledge_intake import StatementReceiptAdapter
    from spe_runtime.v2.live_inputs import POLICY, pin
    from spe_runtime.v2.native_workflow import SPEWorkflow
    from spe_runtime.v2.operator_intake import make_statement, write_statement
    from spe_runtime.v2.provider_routing import RoutedAdapter
    from spe_runtime.v2.receipt_verifier import OPERATOR_ROLE, ConsumptionLedger
    from spe_runtime.v2.runtime_config import Trust

    binary = shutil.which("temporal")
    if not binary:
        pytest.skip("The installed Temporal CLI is required for the isolated live-runner test")
    now, signer, registry = authority
    state = private_dir(tmp_path / "state")
    trust = Trust(audience="test-audience", registry=registry.name, revocations="revocations.json")
    config = json.loads((CLONE / "deploy/local-live/runtime.json").read_text())
    config.pop("truth", None)  # the truth loop has its own tests; this one covers the three signed stages
    config["trust"] = trust.model_dump()
    key = tmp_path / "ephemeral-test-key"
    key.write_bytes(signer.private_bytes_raw())
    operator = LocalSigner(
        (sys.executable, "-c", TEST_SIGN, str(key)),
        "test-public-key",
        StatementReceiptAdapter(trust.verifier(tmp_path, ConsumptionLedger(), role=OPERATOR_ROLE), POLICY),
    )
    for ident, kind, slot, value in (
        (
            "goal",
            "goal_or_limit",
            "spe.charter.goal",
            {"id": "verify", "words": "Check one release", "success_measure": "count"},
        ),
        ("cap", "fact", "spe.budget.approved", "0"),
    ):
        item = make_statement(
            {
                "statement_id": ident,
                "operator": "test-issuer",
                "kind": kind,
                "text": "Fixture " + ident,
                "claims": [{"model": "spe", "slot": slot, "value": value, "as_of": now.isoformat()}],
            },
            channel="local_command",
            said_at=now,
            signer=operator,
        )
        write_statement(state / "inbox", item)

    snapshots = [snapshot(k, now - timedelta(seconds=30)) for k in ENDPOINTS]
    base = knowledge(state, "fixture", snapshots, ("test-issuer",))
    assert base.context.cutoff >= now  # The signed owner statement arrived after public intake.
    fact = next(f for f in base.source_facts if f.fact_id.startswith("observation:releases:"))
    ref = edition_content(state).put("fact", fact).model_copy(update={"id": fact.fact_id}).model_dump()
    due = (now + timedelta(days=1)).isoformat()
    assessment = {"verdict": "pass", "evidence": [ref]}
    planning = {
        "budget_fact_id": "cap#0",
        "budget_currency": "USD",
        "ideas": {
            "check-release": {
                "proposal": "Check one release",
                "goal_id": "verify",
                "goal_fit": assessment,
                "cost": "0",
                "currency": "USD",
                "resources": assessment,
                "measure": "count",
                "due_at": due,
                "stop_rule": "stop after one",
                "owner": "test-issuer",
                "limit_checks": {},
                "revisit_trigger": "new release",
                "questions": {},
            }
        },
        "actions": {
            "check-release": [
                {
                    "order": 1,
                    "action": "Read one release",
                    "evidence_refs": [ref],
                    "measure": "count",
                    "target": "1",
                    "due_at": due,
                }
            ]
        },
    }
    monkeypatch.setattr(live_cycle, "collect", lambda *_: snapshots)
    monkeypatch.setattr(live_cycle, "trace_settings", lambda: {"enabled": False})

    desk_feedback = []

    def recorded_model(route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        if "desk" in req and "owner_item_feedback_as_data" in req:
            desk_feedback.append(req["owner_item_feedback_as_data"])
        if "desk" in req and req["desk"] != "spe":
            assert {row["source"] for row in req["source_excerpts_as_data"]} == set(ENDPOINTS)
        if req.get("desk") == "spe":
            body = {"fact_ids": []}
        elif "desk" in req:
            body = {
                "result": {
                    "desk": req["desk"],
                    "coverage": {"scope": "fixture", "status": "partial", "missing": ["history"]},
                    "fact_ids": [],
                },
                "returns": [],
            }
        elif "artifact_digest" in req:
            body = {"outcome": "pass", "findings": []}
        elif "bundle" in req:
            ideas = [
                {
                    "idea": pin("check-release", "fixture").model_dump(),
                    "world_digest": req["world_digest"],
                    "evidence": [ref],
                }
            ]
            ideas.append({**ideas[0], "idea": pin("park-release", "other fixture").model_dump()})
            body = {"ideas": ideas if "buyer demand" in req["task"] else []}
        elif "ideas" in req:
            body = {"idea_ids": [item["idea"]["id"] for item in req["ideas"]]}
        elif "scout" in req:
            rows = [
                {
                    "idea_id": req["scout"]["idea"]["id"],
                    "lever": r["lever"],
                    "rule_ids": [r["id"]],
                    "rules_as_of": req["rules"]["as_of"],
                    "evidence": [ref],
                    "result": "unknown",
                }
                for r in req["rules"]["rules"]
            ]
            body = {
                "comparisons": rows,
                "challenge": {
                    "idea_id": req["scout"]["idea"]["id"],
                    "counter_reason": "limited scope",
                    "response": "Limit to one release",
                    "evidence": [ref],
                    "outcome": "pass",
                },
            }
        elif "criteria" in req:
            body = {
                "reasons": [{"text": "The record is available", "facts": [ref["id"]]}],
                "counter_reasons": [{"text": "One record cannot establish demand", "facts": [ref["id"]]}],
            }
        else:
            body = {"actions": {k: v["actions"] for k, v in req["verified_terms"].items()}}
        return json.dumps(body), (30, 12)

    monkeypatch.setattr(RoutedAdapter, "run_subscription", staticmethod(recorded_model))
    template = tmp_path / "runtime.json"

    async def scenario():
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=binary, ip="127.0.0.1"
        ) as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            template.write_text(json.dumps(config))
            running = asyncio.create_task(live_cycle.run_cycle(template))
            seen = set()
            resumed_run = None
            try:
                while not running.done():
                    await asyncio.wait({running}, timeout=0.05)
                    for path in state.glob("reports/*/pending-review.json"):
                        pending = json.loads(path.read_text())
                        if pending["run"] in seen:
                            continue
                        if not seen and resumed_run is None:
                            resumed_run = pending["run"]
                            running.cancel()
                            await asyncio.gather(running, return_exceptions=True)
                            # The file is only a notification. Temporal holds the actual review gate.
                            path.unlink()
                            running = asyncio.create_task(live_cycle.run_cycle(template))
                            continue
                        if not seen:
                            assert pending["run"] == resumed_run
                            (state / "planning.json").write_text(json.dumps(planning))
                        seen.add(pending["run"])
                        handle = env.client.get_workflow_handle(pending["workflow"], run_id=pending["run"])
                        assert (await handle.query(SPEWorkflow.pending)).channel == "human_approval"
                        active = str(tmp_path / "active.json")
                        envelope = str(tmp_path / f"{pending['run']}.signed.json")
                        if pending["binding"]["kind"] in ("ecosystem_report", "opportunities"):
                            exclude = ("world.technology.video" if pending["binding"]["kind"] == "ecosystem_report"
                                       else "park-release")
                            await submit_item_form([
                                str(CLONE / "scripts/review.sh"), "items", "--config", active, "--pending", str(path),
                                "--issuer", "test-issuer", "--key-id", "test-public-key",
                                "--sign-with", sys.executable, "-c", TEST_SIGN, str(key),
                            ], exclude)
                            continue
                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                sys.executable,
                                "-m",
                                "spe_runtime.v2.live_review",
                                "--config",
                                active,
                                "--pending",
                                str(path),
                                "--issuer",
                                "test-issuer",
                                "--key-id",
                                "test-public-key",
                                "--decision",
                                "approve",
                                "--out",
                                envelope,
                                "--sign-with",
                                sys.executable,
                                "-c",
                                TEST_SIGN,
                                str(key),
                            ],
                            input="approve\n",
                            text=True,
                            check=True,
                            capture_output=True,
                            timeout=15,
                        )
                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                sys.executable,
                                "-m",
                                "spe_runtime.v2.qualified_worker",
                                "--config",
                                active,
                                "review",
                                pending["admission"],
                                pending["run"],
                                "approve",
                                envelope,
                            ],
                            check=True,
                            capture_output=True,
                            timeout=15,
                        )
                await running
                assert len(seen) == 3
                assert json.loads((state / "current.json").read_text())["finished"] == "approved"
                (report,) = state.glob("reports/*/report.html")
                assert "Read one release" in report.read_text()
                sections = json.loads(report.with_name("stages.json").read_bytes())
                assert [sections[k]["decision"] for k in ("knowledge", "opportunity", "plan")] == [
                    "change", "change", "approve"]
                assert "world_technology" not in sections["knowledge"]["facts"]
                assert [r["idea_id"] for r in sections["opportunity"]["opportunities"]] == ["check-release"]
                assert [r["idea"]["id"] for r in sections["plan"]["plans"]] == ["check-release"]
                receipts = list((state / "item-reviews").glob("*.json"))
                assert len(receipts) == 2
                for path in receipts:
                    receipt = json.loads(path.read_bytes())["receipt"]
                    assert receipt["approved_output"] != receipt["subject"]
                    assert receipt["decision"] == "supersede"
                    if receipt["subject"]["id"] == "knowledge-edition":
                        assert json.loads((state / "approved-edition.json").read_bytes()) == receipt["approved_output"]
                # Fetch the same records with a new cursor. The model still suggests BOTH old ideas.
                # The real scout boundary must suppress them before they reach the next report.
                for snap in snapshots:
                    snap["records"][0]["cursor"] = 2
                first_report = report
                running = asyncio.create_task(live_cycle.run_cycle(template))
                while not running.done():
                    await asyncio.wait({running}, timeout=0.05)
                    for path in state.glob("reports/*/pending-review.json"):
                        pending = json.loads(path.read_bytes())
                        if pending["run"] in seen:
                            continue
                        seen.add(pending["run"])
                        assert pending["binding"]["kind"] == "ecosystem_report"
                        report = path.with_name("report.html")
                        assert report != first_report
                        text = report.read_text()
                        assert "0 new and 0 changed" in text and "Your earlier comments" in text
                        assert "Wait for stronger evidence." in text and "Keep the release date." in text
                        proc = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "items", "--cli", "--config", active,
                            "--issuer", "test-issuer", "--key-id", "test-public-key",
                            "--sign-with", sys.executable, "-c", TEST_SIGN, str(key),
                        ], input="sign\n", text=True, capture_output=True, timeout=20)
                        assert proc.returncode == 0 and "Recorded approve. Kept 0 of 0" in proc.stdout, proc
                await running
                assert len(seen) == 4
                assert json.loads((state / "current.json").read_bytes())["finished"] == "no new opportunities"
                assert not json.loads(report.with_name("stages.json").read_bytes())["opportunity"]["opportunities"]
                assert {r["note"] for r in desk_feedback[0]} == {"Keep the release date.", "Wait for stronger evidence."}
                assert len(list((state / "item-reviews").glob("*.json"))) == 3
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), timeout=105))


def test_checked_in_local_config_is_valid_before_first_source_fetch():
    import pytest
    from conftest import CLONE
    from pydantic import ValidationError

    from spe_runtime.v2.runtime_config import RuntimeConfig

    raw = (CLONE / "deploy/local-live/runtime.json").read_bytes()
    config = RuntimeConfig.model_validate_json(raw)
    assert config.admissions == () and config.live_models
    assert config.models.route("desk_analyst", "primary").transport == "codex"
    remote = json.loads(raw)
    remote["server"].update(auth="api_key", api_key_ref="TEST_REF", address="temporal.example:7233")
    with pytest.raises(ValidationError, match="unique admitted"):
        RuntimeConfig.model_validate_json(json.dumps(remote))


def test_new_cycle_requires_closed_predecessor(tmp_path):
    import pytest

    from spe_runtime.v2.live_cycle import load_cycle, save

    state = private_dir(tmp_path / "state")
    previous = load_cycle(state)
    with pytest.raises(ValueError, match="still active"):
        load_cycle(state, new=True)
    previous["finished"] = "plan: no signed output"
    save(state / "current.json", previous)
    with pytest.raises(ValueError, match="last cycle stopped"):
        load_cycle(state)
    assert load_cycle(state, new=True)["cycle"] != previous["cycle"]


def test_worker_checks_exact_selection_before_consuming_signature(tmp_path, authority):
    import base64

    from conftest import CLONE

    from spe_runtime.v2.execution import ActivityContext
    from spe_runtime.v2.interfaces import ReviewerResult
    from spe_runtime.v2.item_review import REVIEW_PIN, Choice, ItemReview, review_items, selection
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_review import unsigned_review
    from spe_runtime.v2.qualified_worker import Runtime
    from spe_runtime.v2.review_authority import signed_message
    from spe_runtime.v2.routes import ReviewerOutcome

    now, signer, registry = authority
    state = private_dir(tmp_path / "state")
    manifest = knowledge(state, "one", [snapshot(source, now) for source in ("docs", "releases")], ())
    config = json.loads((CLONE / "deploy/local-live/runtime.json").read_bytes())
    config.pop("truth", None)
    config["trust"] = {"audience": "test-audience", "registry": registry.name, "revocations": "revocations.json"}
    key = admit(tmp_path, config, {}, manifest)
    path = tmp_path / "active.json"
    path.write_text(json.dumps({**config, "admissions": [key]}))
    runtime = Runtime(path)
    workflow = runtime.workflow_id(manifest)
    graph = runtime.workload(manifest, workflow)
    context = ActivityContext(manifest.context, workflow, "test-run", "test-step")
    values = {**manifest.state(), "desk_targets": (), "desk_results": (), "intake": manifest.batches}
    values.update(graph.steps["seal_edition"](values, context))
    values["reviewer_result"] = ReviewerResult(outcome=ReviewerOutcome.PASS, findings=())
    values.update(graph.steps["prepare_review"](values, context))
    subject = values["artifact"].pin
    pending = {"workflow": workflow, "run": "test-run", "admission": key, "subject": subject.model_dump(),
               **values["interrupt_payload"].model_dump(mode="json")}
    rows = review_items(runtime.content, manifest, values)
    choices = {k: Choice(selected=row.slot != "world.technology.video", comment="Owner note") for k, row in rows.items()}
    ballot = ItemReview(subject=subject, choices=choices)
    candidate = runtime.content.put(REVIEW_PIN, ballot)
    decision, output, _, _ = selection(runtime.content, manifest, values, ballot)
    assert decision == "change" and output != subject
    # A real signature on another edition is still the wrong selection.
    bad, _ = unsigned_review(path, pending, "test-issuer", "test-public-key", decision,
                             candidate=candidate, approved_output=manifest.prior_edition)
    signature = base64.urlsafe_b64encode(signer.sign(signed_message(bad))).decode().rstrip("=")
    bad = bad.model_copy(update={"signature": signature})
    from dataclasses import replace
    response = {"decision": decision, "envelope": bad.model_dump_json(by_alias=True)}
    result = graph.steps["final_review"](values, replace(context, response=response))
    assert result["decision"] is None and result["refusals"] == (("selection_mismatch",),)
    assert runtime.journal.receipt_ledger(workflow + "/review").records() == ()
    from contextlib import closing
    with closing(runtime.journal.connect()) as db:
        assert db.execute("SELECT count(*) FROM review_history").fetchone() == (0,)
