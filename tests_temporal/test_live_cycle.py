"""The live runner's input and review boundaries, without provider calls."""

import json
import pytest
from datetime import UTC, datetime

from test_qualified_worker import authority  # noqa: F401

from spe_runtime.public_sources import ENDPOINTS
from spe_runtime.v2.live_inputs import knowledge, opportunity
from spe_runtime.v2.live_prompts import LivePrompts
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
    assert all(f.slot != "livepeer.network.demand" for f in manifest.source_facts)
    excerpts = LivePrompts(None, manifest, edition_content(state)).source_excerpts()
    historical = [row["source"] for row in excerpts if "proposal documents suggested work" in row.get("context", "")]
    assert historical == ["forum-demand"]
    with pytest.raises(ValueError, match="signed edition approval"):
        opportunity(edition_content(state), manifest, {}, {})


async def submit_item_form(command, exclude, *, defer=False):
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
            if exclude == "world.technology.video":
                assert "Proposed claim:" in html and "Awaiting your decision" in html
            assert all('<option value="pending" selected>' in field for field in fields)
            assert any('href="https://' in field for field in fields)
            origin_header = {"Origin": origin}
            for field in fields:
                keep = re.search(r'name="(keep-\d+)"', field)[1]
                comment = re.search(r'name="(note-\d+)"', field)[1]
                data[keep] = "pending"
                data[comment] = "Keep the release date." if "livepeer.network.protocol_version" in field else ""
            invalid = await client.post(url + "submit", headers=origin_header, data={**data, "action": "sign"})
            assert invalid.status_code == 400 and f"{len(fields)} pending" in invalid.text
            for action, value in (("none", "no"), ("all", "yes")):
                changed = await client.post(url + "submit", headers=origin_header, data={**data, "action": action})
                assert changed.status_code == 200
                assert changed.text.count(f'<option value="{value}" selected>') == len(fields)
                assert "Sign and submit this selection" in changed.text
                if "Keep the release date." in data.values():
                    assert "Keep the release date." in changed.text
            for field in fields:
                decision = "pending" if defer else "no"
                data[re.search(r'name="(keep-\d+)"', field)[1]] = decision if exclude in field else "yes"
                if exclude == "world.technology.video" and exclude in field:
                    data[re.search(r'name="(note-\d+)"', field)[1]] = "Wait for stronger evidence."
            data["action"] = "sign"
            forbidden = await client.post(url + "submit", headers={"Origin": "http://example.invalid"}, data=data)
            assert forbidden.status_code == 403
            confirmed = await client.post(url + "submit", headers=origin_header, data=data)
            assert confirmed.status_code == 200 and "Recorded change" in confirmed.text, confirmed.text
            assert f"{int(defer)} pending." in confirmed.text
        assert await asyncio.wait_for(proc.wait(), 5) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.parametrize(("draft_terms", "with_offer"), [(False, True), (True, True), (True, False)],
                         ids=["explicit-terms", "agent-drafts", "agent-no-offer"])
def test_isolated_temporal_cycle_waits_for_three_signatures(tmp_path, authority, monkeypatch, draft_terms, with_offer):  # noqa: F811
    """Exercise the normal runner on a disposable server, with synthetic source, model and identity inputs."""
    import asyncio
    import shutil
    import subprocess
    import sys
    from datetime import timedelta

    import pytest
    from conftest import CLONE
    from temporalio.testing import WorkflowEnvironment
    from test_goals_budget import configure_first_cycle, first_cycle_inputs

    from spe_runtime.v2 import live_cycle
    from spe_runtime.v2.live_inputs import pin
    from spe_runtime.v2.native_state import decode
    from spe_runtime.v2.native_workflow import SPEWorkflow
    from spe_runtime.v2.provider_routing import RoutedAdapter

    binary = shutil.which("temporal")
    if not binary:
        pytest.skip("The installed Temporal CLI is required for the isolated live-runner test")
    now = authority[0]
    template = configure_first_cycle(tmp_path, authority)
    state = private_dir(template.parent / "state")
    # Substitute the desktop only. The private report, binding, runner and gates are real.
    opener = tmp_path / "open-review"
    opened = tmp_path / "opened.jsonl"
    opener.write_text(f"""#!{sys.executable}
import json, shlex, sys
from html import unescape
from pathlib import Path
report, = map(Path, sys.argv[1:])
pending = json.loads(report.with_name("pending-review.json").read_bytes())
assert report.name == "report.html" and report.is_absolute()
assert f"Decision reference: {{pending['binding_digest']}}" in report.read_text()
if pending["binding"]["kind"] == "ecosystem_report":
    state = Path({str(state)!r})
    results = json.loads((state / "claim-review-desk-results.json").read_bytes())
    assert results["cycle"] == json.loads((state / "current.json").read_bytes())["cycle"]
    assert sum(len(row.get("proposals", [])) for row in results["desk_results"]) == 3
    assert "3 desk suggestions" in report.read_text()
    command = shlex.join(["scripts/review.sh", "preview", "--config", {str(template)!r}])
    assert command in unescape(report.read_text())
    assert "separate operator approval for a later edition" in report.read_text()
with Path({str(opened)!r}).open("a") as log:
    print(json.dumps([str(report), pending["run"]]), file=log)
""")
    opener.chmod(0o700)
    monkeypatch.setattr(live_cycle, "MACOS_OPEN", str(opener), raising=False)
    monkeypatch.setenv("SPE_RUNTIME_CONFIG", str(template))
    config = json.loads(template.read_bytes())
    guest_plan_review = "private_context_file" in config
    budget, world_fact = first_cycle_inputs(template, (now + timedelta(days=2)).isoformat(), with_offer=with_offer)

    if draft_terms:
        snapshots = [snapshot(k, now - timedelta(seconds=30)) for k in ENDPOINTS]
    else:
        from test_live_source_review import saved_public_intake
        from spe_runtime.public_sources import saved_snapshots

        first = live_cycle.load_cycle(state)
        saved_public_intake(state, first["cycle"], (now - timedelta(seconds=30)).isoformat())
        snapshots = saved_snapshots(state, first["cycle"])
    base = knowledge(state, "fixture", snapshots, ("test-issuer",))
    assert base.context.cutoff >= now  # The signed owner statement arrived after public intake.
    fact = next(f for f in base.source_facts if f.fact_id.startswith("observation:releases:"))
    ref = edition_content(state).put("fact", fact).model_copy(update={"id": fact.fact_id}).model_dump()
    due = (now + timedelta(days=1)).isoformat()
    assessment = {"verdict": "pass", "evidence": [ref]}
    planning = {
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
    source_reviews = []
    editor_replies = []
    signed_shortlists = []
    background = {"scope": "market", "text": "Check how buyers compare published release dates."}
    contextual_scouts = set()
    contextual_plans = []

    def recorded_model(route, prompt):
        req = json.loads(prompt.split("\n", 1)[1])
        if "owner_working_context_as_data" in req:
            assert req["owner_working_context_as_data"] == [background]
            assert background["text"] not in json.dumps({k: v for k, v in req.items()
                                                        if k != "owner_working_context_as_data"})
            if "bundle" in req:
                contextual_scouts.add(req["task"])
            if "verified_terms" in req:
                contextual_plans.append(req["world_digest"])
        if req.get("task") in ("select_public_sources", "plan_public_discovery"):
            assert background["text"] not in prompt
        if "desk" in req and "owner_item_feedback_as_data" in req:
            desk_feedback.append(req["owner_item_feedback_as_data"])
        if "desk" in req and req["desk"] != "spe":
            assert all(row["desk"] == req["desk"] for row in req["source_excerpts_as_data"])
        if req.get("task") == "select_public_sources":
            source_reviews.append(req["cycle"])
            assigned = {"docs": "world_technology", "releases": "livepeer", "forum": "market_competitor"}
            body = {"rows": [[row["index"], "use", assigned.get(row["source"], "livepeer"), "Read this record."]
                             for row in req["candidates_as_data"]]}
        elif req.get("task") == "choose_public_research_avenues":
            body = {"prioritize": [], "deprioritize": []}
        elif req.get("task") == "plan_public_discovery":
            body = {"menu": [], "selected": []}
        elif req.get("desk") == "spe":
            body = {"fact_ids": []}
        elif "desk" in req:
            direct = next(r for r in req["source_excerpts_as_data"] if r["decision"] == "use")
            body = {
                "result": {
                    "desk": req["desk"],
                    "coverage": {"scope": "fixture", "status": "partial", "missing": ["history"]},
                    "fact_ids": [],
                    "proposals": [{"statement": f"{req['desk']} found a public record.", "source": direct["url"]}],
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
            if draft_terms and body["idea_ids"]:
                offer = next(f["pin"] for f in req["approved_facts"] if f["pin"]["id"] == world_fact)
                terms = {"proposal": "Check one release", "goal_id": "verify", "owner": "test-issuer",
                         "cost": "0", "currency": "USD", "offer_ref": offer,
                         "stop_rule": "stop after one", "actions": planning["actions"]["check-release"]}
                body["proposed_terms"] = {
                    "check-release": terms, "park-release": {**terms, "proposal": "A different check",
                                                             "offer_ref": ref},
                }
                editor_replies.append(body)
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
    async def scenario():
        async with await WorkflowEnvironment.start_local(
            dev_server_existing_path=binary, ip="127.0.0.1"
        ) as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            template.write_text(json.dumps(config))
            if not draft_terms:
                await live_cycle.run_cycle(template, select_sources_only=True)
                unsigned = json.loads((state / "source-selection.json").read_bytes())
                assert source_reviews == [first["cycle"]] and not live_cycle.read(state / "current.json").get("stages")
                book = live_cycle.Notebook(state, live_cycle.scope_of(config["server"]["namespace"], base.context))
                note = book.save_note(0, **background)
                book.save_note(1, note_id=note, mode="context", **background)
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
                        opens = [json.loads(line) for line in opened.read_text().splitlines()] if opened.exists() else []
                        assert len(opens) == len(seen) + 1, opens
                        assert opens[-1] == [str(path.with_name("report.html")), pending["run"]]
                        if not seen and resumed_run is None:
                            resumed_run = pending["run"]
                            if not draft_terms:
                                # Future admissions see the withdrawal. The interrupted cycle retains its pin.
                                book.save_note(2, note_id=note, mode="local", **background)
                            # A different gate must never open this persisted report.
                            live_cycle.open_review_report(state, {}, path.with_name("report.html"), "knowledge",
                                                          resumed_run, "0" * 64)
                            assert len(opened.read_text().splitlines()) == 1
                            running.cancel()
                            await asyncio.gather(running, return_exceptions=True)
                            # The file is only a notification. Temporal holds the actual review gate.
                            path.unlink()
                            running = asyncio.create_task(live_cycle.run_cycle(template))
                            continue
                        if not seen:
                            assert pending["run"] == resumed_run
                            if not draft_terms:
                                (state / "planning.json").write_text(json.dumps(planning))
                        seen.add(pending["run"])
                        handle = env.client.get_workflow_handle(pending["workflow"], run_id=pending["run"])
                        assert (await handle.query(SPEWorkflow.pending)).channel == "human_approval"
                        if pending["binding"]["kind"] == "ecosystem_report":
                            if not draft_terms:
                                manifest = live_cycle.load_admission(state, pending["admission"])
                                assert manifest.source_selection.sha256 == live_cycle.digest(unsigned)
                                discovery = json.loads((state / "source-discovery.json").read_bytes())
                                assert discovery["cycle"] == first["cycle"] and discovery["searches"] == []
                                assert source_reviews == [first["cycle"]]
                            desk_results = decode(await handle.query(SPEWorkflow.state))["desk_results"]
                            exported = json.loads((state / "claim-review-desk-results.json").read_bytes())
                            assert exported["desk_results"] == [desk.model_dump(mode="json") for desk in desk_results]
                            assert exported["source_check"]["records"] == sum(len(s["records"]) for s in snapshots)
                            assert exported["source_check"]["exact_duplicate_rows"] == 0
                        active = str(template.with_name("active.json"))
                        if draft_terms and pending["binding"]["kind"] == "opportunities":
                            draft = decode(await handle.query(SPEWorkflow.state))["draft_body"]
                            assert draft["routes"]["check-release"] == ("good" if with_offer else "needs_research")
                            assert draft["routes"]["park-release"] == "needs_research"
                            from spe_runtime.v2.interfaces import ProposedTerms
                            expected = {k: ProposedTerms.model_validate_json(json.dumps(v)).model_dump(mode="json")
                                        for k, v in editor_replies[0]["proposed_terms"].items()}
                            assert draft["proposed_terms"] == expected
                            if with_offer:
                                assert "test-issuer is available" in path.with_name("report.html").read_text()
                        if pending["binding"]["kind"] in ("ecosystem_report", "opportunities"):
                            exclude = ("world.technology.video" if pending["binding"]["kind"] == "ecosystem_report"
                                       else "park-release")
                            await submit_item_form([
                                str(CLONE / "scripts/review.sh"), "items", "--config", active, "--pending", str(path),
                            ], exclude, defer=draft_terms and exclude == "world.technology.video")
                            if draft_terms and pending["binding"]["kind"] == "opportunities":
                                signed_shortlists.append(decode(await handle.result()))
                            continue
                        shown = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "show", "--config", active, "--pending", str(path), "--cli",
                        ], capture_output=True, text=True, timeout=15)
                        assert shown.returncode == 0 and "Plan" in shown.stdout, shown
                        assert fact.fact_id in shown.stdout and "Reviewed evidence" in shown.stdout
                        if guest_plan_review:
                            from test_artifact_click import exercise_guest_gate
                            await asyncio.to_thread(exercise_guest_gate, template, pending, monkeypatch)
                            continue
                        submitted = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "approve", "--config", active,
                            "--pending", str(path), "--cli",
                        ], input="approve\n", capture_output=True, text=True, timeout=20)
                        assert submitted.returncode == 0 and "Recorded approve" in submitted.stdout, submitted
                await running
                if not with_offer:
                    current = json.loads((state / "current.json").read_bytes())
                    assert current["finished"] == "no actionable opportunities"
                    assert set(current["stages"]) == {"knowledge", "opportunity"} and len(seen) == 2
                    assert not signed_shortlists[0]["cases"] and signed_shortlists[0]["gaps"]
                    assert not (state / "planning.json").exists()
                    return
                assert len(seen) == 3
                assert len(editor_replies) == int(draft_terms)
                assert json.loads((state / "current.json").read_text())["finished"] == "approved"
                assert (state / "planning.json").exists() == (not draft_terms)
                (report,) = state.glob("reports/*/report.html")
                assert "Read one release" in report.read_text()
                from spe_runtime.v2.qualified_worker import load_admission
                admission = load_admission(state, json.loads((state / "current.json").read_bytes())["stages"]["opportunity"])
                if not draft_terms:
                    stages = live_cycle.read(state / "current.json")["stages"]
                    assert admission.working_context is not None
                    assert all(load_admission(state, key).working_context == admission.working_context
                               for key in stages.values())
                    assert len(contextual_scouts) == 3 and contextual_plans == [admission.edition.edition.sha256]
                    assert background["text"] not in json.dumps(admission.edition.fact_text)
                assert admission.edition.budget_ref.id == budget
                assert admission.edition.budget == 0 and admission.edition.budget_currency == "USD"
                assert admission.edition.goal_ids == ("verify",)
                assert world_fact in admission.edition.fact_text
                assert fact.fact_id in admission.edition.fact_text
                assert not any(id_.startswith("observation:docs:") for id_ in admission.edition.fact_text)
                if draft_terms:
                    from spe_runtime.v2.interfaces import ProposedTerms
                    from spe_runtime.v2.item_review import check_proposed_selection
                    from spe_runtime.v2.opportunity_triage import assess_proposed_terms
                    from spe_runtime.v2.plan_writer import bind_reviewed_w2_recommendations
                    checked, = signed_shortlists
                    body = checked["draft_body"]
                    assert set(body["proposed_terms"]) == {"check-release"}
                    scout, = checked["shortlist"]
                    proposed = ProposedTerms.model_validate_json(json.dumps(body["proposed_terms"]["check-release"]))
                    for wrong in ({"cost": "1"}, {"owner": "other"}, {"offer_ref": scout.evidence[0].model_dump()}):
                        inputs = {**proposed.model_dump(mode="json"), **wrong}
                        changed_terms = ProposedTerms.model_validate_json(json.dumps(inputs))
                        assert assess_proposed_terms(changed_terms, scout, admission.edition,
                                                     admission.context).resources.verdict == "unknown"
                    # A free-text fact that mentions the price/owner cannot replace the signed offer.
                    plain = admission.edition.model_copy(update={"offer_evidence": {}})
                    assert assess_proposed_terms(proposed, scout, plain, admission.context).resources.verdict == "unknown"
                    forged = {**body, "routes": {**body["routes"], "second": "good"},
                              "proposed_terms": {**body["proposed_terms"], "second": body["proposed_terms"]["check-release"]}}
                    with pytest.raises(ValueError, match="same signed offer"):
                        check_proposed_selection(admission, forged, forged["proposed_terms"])
                    plan_key = json.loads((state / "current.json").read_bytes())["stages"]["plan"]
                    plan_source = load_admission(state, plan_key).source.completed()
                    changed = tuple(a.model_copy(update={"action": "Unreviewed edit"}) for a in proposed.actions)
                    with pytest.raises(ValueError, match="actions differ from the signed"):
                        bind_reviewed_w2_recommendations(edition_content(state), plan_source,
                            approved_digest=checked["committed_digest"], reviewed_body=body, actions={"check-release": changed})

                sections = json.loads(report.with_name("stages.json").read_bytes())
                assert [sections[k]["decision"] for k in ("knowledge", "opportunity", "plan")] == [
                    "change", "change", "approve"]
                assert all(row["slot"] != "world.technology.video" for row in sections["knowledge"]["facts"].get("world_technology", []))
                assert [r["idea_id"] for r in sections["opportunity"]["opportunities"]] == ["check-release"]
                assert [r["idea"]["id"] for r in sections["plan"]["plans"]] == ["check-release"]
                receipts = list((state / "item-reviews").glob("*.json"))
                assert len(receipts) == 3
                for path in receipts:
                    receipt = json.loads(path.read_bytes())["receipt"]
                    if receipt["decision"] == "accept":
                        assert receipt["approved_output"] == receipt["subject"]
                        continue
                    assert receipt["approved_output"] != receipt["subject"]
                    assert receipt["decision"] == "supersede"
                    if receipt["subject"]["id"] == "knowledge-edition":
                        assert json.loads((state / "approved-edition.json").read_bytes()) == receipt["approved_output"]
                        signed_choices = json.loads((state / "content" / receipt["candidate"]["sha256"]).read_bytes())["choices"]
                        docs_choice, = (c for k, c in signed_choices.items() if k.startswith("observation:docs:"))
                        assert docs_choice["selected"] is (None if draft_terms else False)
                        assert docs_choice["comment"] == "Wait for stronger evidence."
                # Fetch the same records with a new cursor. The model still suggests BOTH old ideas.
                # The real scout boundary must suppress them before they reach the next report.
                for snap in snapshots:
                    snap["records"][0]["cursor"] = 2
                first_report = report
                # A headless runner can still use the printed paths and sign the next cycle.
                monkeypatch.setattr(live_cycle, "MACOS_OPEN", str(tmp_path / "unavailable"))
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
                        assert f"{int(draft_terms)} new and 0 changed" in text and "Your earlier comments" in text
                        assert "Wait for stronger evidence." in text and "Keep the release date." in text
                        proc = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "items", "--cli", "--config", active,
                        ], input="none\nsign\n" if draft_terms else "sign\n", text=True, capture_output=True, timeout=20)
                        expected = "Recorded change. Kept 0 of 1" if draft_terms else "Recorded approve. Kept 0 of 0"
                        assert proc.returncode == 0 and expected in proc.stdout, proc
                await running
                assert len(seen) == 4
                assert len(opened.read_text().splitlines()) == 3
                assert json.loads((state / "current.json").read_bytes())["finished"] == "no new opportunities"
                assert not json.loads(report.with_name("stages.json").read_bytes())["opportunity"]["opportunities"]
                expected_feedback = {
                    ("knowledge", "livepeer.network.protocol_version", True, "Keep the release date."),
                    ("knowledge", "world.technology.video", None if draft_terms else False, "Wait for stronger evidence."),
                    ("opportunity", "park-release", False, ""),
                }
                if guest_plan_review:
                    expected_feedback.add(("plan", "check-release", True, "Checked this fixture item."))
                assert {(r["stage"], r["slot"], r["selected"], r["note"]) for r in desk_feedback[0]} == expected_feedback
                assert len(list((state / "item-reviews").glob("*.json"))) == 4
                # A whole-stage rejection records the exact receipt and stops dependent stages.
                previous = (state / "approved-edition.json").read_bytes()
                running = asyncio.create_task(live_cycle.run_cycle(template))
                while not running.done():
                    await asyncio.wait({running}, timeout=0.05)
                    for path in state.glob("reports/*/pending-review.json"):
                        pending = json.loads(path.read_bytes())
                        if pending["run"] in seen:
                            continue
                        seen.add(pending["run"])
                        stale = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "reject", "--pending",
                            str(first_report.with_name("pending-review.json")), "--cli",
                        ], input="reject\n", capture_output=True, text=True, timeout=12)
                        assert stale.returncode and "differs from the current cycle" in stale.stderr
                        bad = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "reject", "--key-id", "owner-local-1", "--cli",
                        ], input="reject\n", capture_output=True, text=True, timeout=12)
                        assert bad.returncode and "configured review signer" in bad.stderr
                        result = await asyncio.to_thread(subprocess.run, [
                            str(CLONE / "scripts/review.sh"), "reject", "--cli",
                        ], input="reject\n", capture_output=True, text=True, timeout=20)
                        assert result.returncode == 0 and "Recorded reject for knowledge" in result.stdout, result
                with pytest.raises(ValueError, match="knowledge: no signed output"):
                    await running
                assert (state / "approved-edition.json").read_bytes() == previous
                assert len(list((state / "item-reviews").glob("*.json"))) == 5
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
    assert config.models.shared_provider == "subscription"
    for role in config.models.roles:
        route = config.models.route(role, "primary")
        assert (route.transport, route.model, route.reasoning_effort, route.service_tier) == (
            "codex", "gpt-6.2-astra", "xhigh", "priority",
        )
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


def test_worker_checks_exact_selection_before_consuming_signature(tmp_path, authority, monkeypatch, capsys):
    import base64

    from conftest import CLONE

    from spe_runtime.v2.claim_preview import Draft, DraftChoice, matching_key
    from spe_runtime.v2.execution import ActivityContext
    from spe_runtime.v2.interfaces import ReviewerResult
    from spe_runtime.v2.item_review import REVIEW_PIN, Choice, ItemReview, review_items, selection
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_review import unsigned_review
    from spe_runtime.v2.qualified_worker import Runtime
    from spe_runtime.v2.review_authority import signed_message
    from spe_runtime.v2.review_form import PendingReview, read_choices, review_page, terminal
    from spe_runtime.v2.routes import ReviewerOutcome
    from spe_runtime.v2.truth_loop import scope_of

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
    book = PendingReview(path, runtime, pending, "test-issuer", "test-public-key", ())
    book.items, book.state, book.subject = rows, values, subject
    html = review_page(book)
    assert html.count('<option value="pending" selected>') == len(rows)
    assert 'href="https://' in html
    form = {"draft": subject.sha256}
    for n in range(len(rows)):
        form[f"keep-{n}"] = "pending"
        form[f"note-{n}"] = ""
    with pytest.raises(ValueError, match=rf"{len(rows)} pending"):
        read_choices(book, form)
    first, second = rows.values()
    form.update({"keep-0": "yes", "note-1": "Review later"})
    mixed = read_choices(book, form)
    assert mixed[first.id].selected is True and mixed[second.id].selected is None
    assert mixed[second.id].comment == "Review later"
    form["note-1"] = ""
    for n in range(len(rows)):
        form[f"keep-{n}"] = "no"
    assert all(c.selected is False and not c.comment for c in read_choices(book, form).values())
    draft_path = tmp_path / "unsigned-review.json"
    draft = Draft(scope=scope_of(runtime.config.server.namespace, manifest.context), cycle="earlier", choices={
        matching_key(first): DraftChoice(selected=False),
        matching_key(second): DraftChoice(comment="Check the posted date"),
        "f" * 64: DraftChoice(selected=True, comment="Stale claim"),
    })
    draft_path.write_text(draft.model_dump_json())
    book.load_draft(draft_path)
    html = review_page(book)
    assert "2 matching choices or notes, 1 unmatched" in html
    assert html.count('<option value="no" selected>') == html.count('<option value="pending" selected>') == 1
    assert "Check the posted date" in html and "Stale claim" not in html
    answers = iter(("1", "pending", "", "sign", "all", "none", "1", "yes", "Keep with this note", "cancel"))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    terminal(book)
    screen = capsys.readouterr().out
    assert "2 pending" in screen and "https://" in screen and "Keep with this note" in screen
    assert not (runtime.state / "item-reviews").exists()
    assert "Keep with this note" not in draft_path.read_text()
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
