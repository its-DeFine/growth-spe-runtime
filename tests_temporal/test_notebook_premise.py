"""Owner foreground handoff through the native operator receipt and next desk input."""

import json
import os
import pty
import select
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from tempfile import TemporaryFile

import pytest
from conftest import CLONE
from test_factbook_form import authority, book, private_knowledge_config  # noqa: F401

from spe_runtime.v2.factbook_intake import FormError
from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
from spe_runtime.v2.knowledge_edition import TRUTH_CATALOGUE, EditionDraft, EditionSealNode
from spe_runtime.v2.knowledge_intake import OperatorIntakeNode
from spe_runtime.v2.knowledge_spe import SPEDeskNode
from spe_runtime.v2.operator_intake import Fact, OperatorRegistry, StatementInbox
from spe_runtime.v2.qualified_worker import edition_content
from spe_runtime.v2.research_notebook import Notebook
from spe_runtime.v2.truth_loop import scope_of


def terminal(config, note, answer="sign", *, source=None, args=()):
    command = [str(CLONE / "scripts/review.sh"), "sign-note", note, "--notebook-config", str(source or config), *args]
    return owner_terminal(command, [("Type sign ", answer)], env={"SPE_RUNTIME_CONFIG": str(config)}, stdout_file=True)


def owner_terminal(command, answers, *, env=None, stdout_file=False, timeout=15):
    """Only this test PTY receives answers. Owner and proof use the same foreground commands."""
    with TemporaryFile() as stdout:
        master, slave = pty.openpty()
        # Acquire the PTY in a fresh process; the disposable Temporal client has background threads.
        attach = ("import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                  "os.execv(sys.argv[1], sys.argv[1:])")
        with os.fdopen(slave, "rb") as terminal:
            child = subprocess.Popen([sys.executable, "-c", attach, *command], start_new_session=True,
                                     stdin=terminal, stdout=stdout if stdout_file else terminal, stderr=terminal,
                                     env={**os.environ, **(env or {})})
        try:
            screen = bytearray()
            offset = 0
            answers = iter(answers)
            next_answer = next(answers, None)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        data = os.read(master, 8192)
                    except OSError:  # Linux reports EIO at terminal closure.
                        data = b""
                    if not data:
                        break
                    screen.extend(data)
                if next_answer:
                    prompt, answer = next_answer
                    found = screen.find(prompt.encode(), offset)
                    if found >= 0:
                        offset = found + len(prompt.encode())
                        os.write(master, (answer + "\n").encode())
                        next_answer = next(answers, None)
            else:
                os.killpg(child.pid, signal.SIGKILL)
                pytest.fail(f"Terminal did not finish: {screen.decode()}")
        finally:
            os.close(master)
            child.wait()
        stdout.seek(0)
        return child.returncode, stdout.read().decode(), screen.decode()


def test_signed_note_reaches_native_desk_as_owner_premise(book, private_knowledge_config, tmp_path):  # noqa: F811
    config, _ = private_knowledge_config
    settings = json.loads(config.read_bytes())
    calls = tmp_path / "fixture-signer-invocations"
    sign = list(book.command)
    sign[2] += f"\nwith open({str(calls)!r}, 'a') as marker: marker.write('call\\n')"
    settings["truth"] = {"inbox": str(book.inbox), "operator": book.operator, "key_id": book.key_id, "sign_with": sign}
    config.write_text(json.dumps(settings))
    source = tmp_path / "preview" / "runtime.json"
    source.parent.mkdir()
    source.write_text(json.dumps({**settings, "state_dir": "unsigned-state"}))
    scope = scope_of(settings["server"]["namespace"], book.admission.context)
    notebook = Notebook(source.parent / "unsigned-state", scope)
    hidden = notebook.save_note(0, scope="spe", text="Private planning.")
    verify = notebook.save_note(1, scope="market", mode="hypothesis", text="Check relative growth.")
    texts = {"market": "Assume two buyers may take part.", "livepeer": "Assume one operator has capacity.",
             "spe": "Assume a ceiling of $99 for discussion."}
    ids = {view: notebook.save_note(2 + i, scope=view, mode="premise", text=words)
           for i, (view, words) in enumerate(texts.items())}
    for key in (hidden, verify):
        code, _, screen = terminal(config, key, source=source)
        assert code and "owner signing" in screen and "Private planning" not in screen and "Check relative" not in screen
    code, _, screen = terminal(config, ids["market"], "cancel", source=source)
    assert code and texts["market"] in screen and not calls.exists() and not list(book.inbox.iterdir())
    refs = {}
    for view, key in ids.items():
        code, out, screen = terminal(config, key, source=source)
        assert code == 0, screen
        assert texts[view] in screen and book.operator in screen and settings["trust"]["audience"] in screen
        refs[view] = out.strip().splitlines()[-1]
        assert notebook.read()["notes"][key]["receipt_key"] == refs[view]
        assert terminal(config, key, source=source)[:2] == (0, out)
    assert calls.read_text().splitlines() == ["call"] * 3
    with pytest.raises(ValueError):
        notebook.save_note(notebook.read()["revision"], scope="spe", text="Changed.", note_id=ids["spe"])
    ordinary = book.preview({"view": "world", "kind": "truth", "statement": "Ordinary owner input."}, datetime.now(UTC))
    book.submit(ordinary, datetime.now(UTC))
    snapshots = OfflineKnowledgeInbox(tmp_path / "snapshots")
    inputs = snapshots.admit({"prior_edition": book.admission.prior_edition}, inbox=book.inbox)
    content = edition_content(tmp_path / settings["state_dir"])
    now = datetime.now(UTC)
    context = book.admission.context.model_copy(update={"cutoff": now, "learned_cutoff": now})
    intake = OperatorIntakeNode(snapshots.resolve, content.accept, OperatorRegistry(operators=(book.operator,)),
                                book.verifier(), TRUTH_CATALOGUE.slots)
    inputs.update(intake(inputs, context=context, model_port=None))
    assert all(row.read_back_ref for row in inputs["statements"]), inputs["statements"]
    edition = EditionSealNode(content, book.admission.rights, lambda _: ())(inputs, context=context)["artifact"].pin
    request, _ = SPEDeskNode(content, lambda _: ()).request({"prior_edition": edition}, context=context)
    rows = {r["fact_id"]: r for r in request["operator_statements_as_data"]}
    for subject, ref in refs.items():
        row = rows[ref]
        assert (row["basis"], row["author"], row["statement"], row["view"]) == (
            "owner_premise", book.operator, texts[subject], "world" if subject == "market" else subject)
    assert "basis" not in rows[ordinary.statement_id + "#0"]
    facts = [content.get(p, Fact) for p in content.get(edition, EditionDraft).facts]
    assert all(f.provenance == "operator_stated" and f.slot.endswith(".truth") and f.treasury is None for f in facts)
    assert all("available_owner" not in f.value for f in facts)
    assert len(tuple(StatementInbox(book.inbox).raw_entries())) == len(rows) == 4


def test_native_premise_is_free_text_only(book):  # noqa: F811
    now = datetime.now(UTC)
    draft = book.draft({"view": "spe", "kind": "truth", "statement": "Assume a test offer."}, now)
    draft["claims"][0]["value"]["basis"] = "owner_premise"
    assert book.sign_draft(draft, now, channel="local_command").mark.kind == "signed"
    draft["claims"][0]["value"].update(available_owner="Test", total_usd="5", expires_at="2027-12-15T00:00:00Z")
    with pytest.raises(FormError, match="field's type"):
        book.sign_draft(draft, now, channel="local_command")


@pytest.mark.parametrize("after_submit", [False, True])
def test_interrupted_handoff_resumes_exact_prepared_receipt(book, tmp_path, monkeypatch, after_submit):  # noqa: F811
    from dataclasses import replace

    from spe_runtime.v2.factbook_intake import FactBookForm
    from spe_runtime.v2.notebook_premise import submit_note

    notebook = Notebook(tmp_path / "notes", scope_of("test", book.admission.context))
    key = notebook.save_note(0, scope="market", mode="premise", text="One test buyer.")
    original_submit = FactBookForm.submit

    def interrupted(self, record, now):
        if after_submit:
            original_submit(self, record, now)
        raise OSError("simulated process interruption")

    with monkeypatch.context() as patch:
        patch.setattr(FactBookForm, "submit", interrupted)
        with pytest.raises(OSError):
            submit_note(notebook, key, book, confirm=lambda _: None)
    assert notebook.read()["notes"][key]["submission_pending"]
    with pytest.raises(ValueError, match="signed"):
        notebook.delete_note(notebook.read()["revision"], key)
    with notebook.signing_note(key) as (note, _, _):
        signed_json = json.loads(note["prepared_statement"])
    assert "receipt_key" not in notebook.read()["notes"][key]
    ref = submit_note(notebook, key, replace(book, command=("unavailable-test-signer",)),
                      confirm=lambda _: pytest.fail("a prepared note must not be re-signed"))
    stored = StatementInbox(book.inbox).get(ref.removesuffix("#0"))
    assert stored.mark.receipt_id == signed_json["mark"]["receipt_id"]
    assert stored.mark.statement_digest == signed_json["mark"]["statement_digest"]
    assert notebook.read()["notes"][key]["receipt_key"] == ref


def test_first_cycle_premise_and_retraction(book, private_knowledge_config, tmp_path):  # noqa: F811
    from spe_runtime.v2.live_inputs import knowledge
    from spe_runtime.v2.truth_cli import main as truth

    config, _ = private_knowledge_config
    settings = json.loads(config.read_bytes())
    settings.update(admissions=[], state_dir="fresh-enrolled-state")
    settings["server"] = {"address": "127.0.0.1:7233", "namespace": "test", "task_queue": "local", "auth": "local-dev"}
    settings["truth"] = {"inbox": str(book.inbox), "operator": book.operator, "key_id": book.key_id,
                         "sign_with": book.command}
    config.write_text(json.dumps(settings))
    source = tmp_path / "collected" / "runtime.json"
    source.parent.mkdir()
    source.write_text(json.dumps({**settings, "state_dir": "state"}))
    state = source.parent / "state"
    state.mkdir(mode=0o700)
    manifest = knowledge(state, "collected", (), ())
    notebook = Notebook(state, scope_of("test", manifest.context))
    key = notebook.save_note(0, scope="spe", mode="premise", text="Two test users.")
    code, _, screen = terminal(source, key)
    assert code and "No current enrolled operator" in screen
    assert "receipt_key" not in notebook.read()["notes"][key] and not list(book.inbox.iterdir())
    code, out, screen = terminal(config, key, source=source, args=("--expires", "7d"))
    assert code == 0, screen
    ref = out.strip().splitlines()[-1]
    assert truth(["--config", str(config), "retract", ref]) == 0
    records = [entry.statement for entry in StatementInbox(book.inbox).raw_entries()]
    premise, = [record for record in records if record.kind == "fact"]
    assert "expires_at" in premise.claims[0].value
    retraction, = [record for record in records if record.kind == "correction"]
    assert retraction.claims[0].value == {"retract": ref} and retraction.mark.kind == "signed"


def test_changed_recovered_note_fails_before_native_submission(book, tmp_path, monkeypatch):  # noqa: F811
    from spe_runtime.v2.factbook_intake import FactBookForm
    from spe_runtime.v2.notebook_premise import submit_note

    notebook = Notebook(tmp_path / "notes", scope_of("test", book.admission.context))
    key = notebook.save_note(0, scope="spe", mode="premise", text="Original owner words.")
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("Stopped after preparing.")
        patch.setattr(FactBookForm, "submit", interrupted)
        with pytest.raises(OSError):
            submit_note(notebook, key, book, confirm=lambda _: None)
    # Simulate an inconsistent restored notebook. Its signed body is still authentic.
    data = json.loads(notebook.path.read_bytes())
    data["notes"][key]["text"] = "Different restored words."
    notebook.path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="does not match"):
        submit_note(notebook, key, book, confirm=lambda _: pytest.fail("signed again"))
    assert not list(book.inbox.iterdir())


def test_continue_keeps_private_notes_and_resumes_signed_premises(tmp_path, authority):  # noqa: F811
    from datetime import timedelta

    from test_goals_budget import configure_first_cycle

    from spe_runtime.v2.live_cycle import load_cycle, runner_lease
    from spe_runtime.v2.live_inputs import knowledge_context
    from spe_runtime.v2.qualified_worker import private_dir
    from spe_runtime.v2.review_continue import has_enrolled_signer

    enrolled = configure_first_cycle(tmp_path, authority)
    config = json.loads(enrolled.read_bytes())
    state = private_dir(enrolled.parent / config["state_dir"])
    preview = tmp_path / "reviewed.json"
    preview.write_text(json.dumps({**config, "state_dir": str(state), "review_signer": None}))
    now = datetime.now(UTC)
    current = load_cycle(state)
    cycle = current["cycle"]
    notebook = Notebook(state, scope_of(config["server"]["namespace"], knowledge_context(cycle, now)))
    local = notebook.save_note(0, scope="market", text="Private fixture sentence.")
    premise = notebook.save_note(1, scope="spe", mode="premise", text="Test one buyer.")
    notebook.save_note(2, scope="market", mode="premise", text="Test a second premise.")
    command = [str(CLONE / "scripts/review.sh"), "continue", "--config", str(preview), "--cycle", cycle,
               "--signing-config", str(enrolled)]
    assert not has_enrolled_signer(preview) and has_enrolled_signer(enrolled)
    other_signer = subprocess.run([*command, "--artifact-click"], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, check=False)
    assert other_signer.returncode and "local software signer" in other_signer.stderr
    assert not (state / "artifact-review.json").exists()
    assert not json.loads((state / "current.json").read_bytes()).get("stages")
    assert "Complete the owner signing-key setup" in owner_terminal([*command[:-1], str(preview)], [])[2]
    wrong_key = tmp_path / "wrong-key.json"
    wrong_key.write_text(json.dumps({**config, "review_signer": {**config["review_signer"], "key_id": "missing"}}))
    assert not has_enrolled_signer(wrong_key)
    mismatch = tmp_path / "other.json"
    mismatch.write_text(json.dumps({**config, "state_dir": "different-state"}))
    assert "this preview's state" in owner_terminal([*command[:3], str(mismatch), *command[4:]], [])[2]

    with runner_lease(state):
        assert "existing runner" in owner_terminal(command, [])[2]
    assert not (enrolled.parent / "operator-inbox").exists()
    assert "Cancelled" in owner_terminal(command, [("Type sign ", "cancel")])[2]
    assert not list((enrolled.parent / "operator-inbox").glob("*.json"))
    code, _, screen = owner_terminal(command, [("Type sign ", "sign"), ("Type sign ", "cancel")])
    assert code and "Owner premises to sign: 2" in screen and "Test one buyer" in screen
    assert "Private fixture sentence" not in screen
    saved = notebook.read()["notes"]
    assert saved[local]["mode"] == "local" and "receipt_key" not in saved[local] and saved[premise]["receipt_key"]
    assert len(list((enrolled.parent / "operator-inbox").glob("*.json"))) == 1
    code, _, screen = owner_terminal(command, [("Type sign ", "cancel")])
    assert code and "Owner premises to sign: 1" in screen and "Test one buyer" not in screen
    assert len(list((enrolled.parent / "operator-inbox").glob("*.json"))) == 1
    assert not json.loads((state / "current.json").read_bytes()).get("stages")
    (state / "current.json").write_text(json.dumps({**current, "started": (now - timedelta(days=2)).isoformat()}))
    assert "expired" in owner_terminal(command, [])[2]
    assert json.loads((state / "current.json").read_bytes())["cycle"] == cycle


@pytest.mark.parametrize("mode", ["terminal", "artifact", "reject", "empty"])
def test_continue_signs_saved_knowledge_and_reaches_opportunity(tmp_path, authority, mode):  # noqa: F811
    import asyncio
    import shutil
    import sys

    from support import local_server
    from test_goals_budget import configure_first_cycle, first_cycle_inputs
    from test_live_source_review import saved_public_intake

    from spe_runtime.v2.live_cycle import load_cycle
    from spe_runtime.v2.live_inputs import knowledge_context
    from spe_runtime.v2.qualified_worker import private_dir

    if not shutil.which("temporal"):
        pytest.skip("The local Temporal CLI is required for the signed continuation")
    enrolled = configure_first_cycle(tmp_path, authority)
    config = json.loads(enrolled.read_bytes())
    state = private_dir(enrolled.parent / config["state_dir"])
    artifact_click = mode != "terminal"
    child_env = dict(os.environ)
    if mode == "empty":
        child_env["SPE_TEST_EMPTY"] = "1"
    if artifact_click:
        from datetime import timedelta

        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

        # Use only the disposable fixture identity for the actual software signer.
        local_key = tmp_path / "software-fixture.pem"
        local_key.write_bytes(authority[1].private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        local_key.chmod(0o600)
        config["review_signer"]["sign_with"] = [str(CLONE / "scripts/sign_local.sh")]
        child_env["SPE_LOCAL_KEY"] = str(local_key)
        _, child_env["SPE_TEST_OFFER"] = first_cycle_inputs(enrolled, (authority[0] + timedelta(days=2)).isoformat())
        browser = tmp_path / "browser"
        browser.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" >> \"$SPE_TEST_OPENED\"\n")
        browser.chmod(0o700)
        child_env["SPE_TEST_DUE"] = (authority[0] + timedelta(days=1)).isoformat()
        child_env.update(SPE_TEST_BROWSER=str(browser), SPE_TEST_OPENED=str(tmp_path / "opened"))
    current = load_cycle(state)
    cycle = current["cycle"]
    saved_public_intake(state, cycle, current["started"])
    context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
    notes = Notebook(state, scope_of(config["server"]["namespace"], context))
    hidden = notes.save_note(0, scope="market", text="Only visible in the private fixture.")
    premise = notes.save_note(1, scope="spe", mode="premise", text="Assume one buyer for this fixture.")
    context_note = notes.save_note(2, scope="spe", mode="context", text="Shared fixture background.")
    if artifact_click:
        original_preview, research_rows = saved_desk_feedback(enrolled, state, cycle, previous=mode == "reject")
        child_env["SPE_TEST_RESEARCH_PROMPTS"] = str(tmp_path / "research-prompts.jsonl")
    # Replace only model calls, telemetry and the desktop. Use the real owner CLI, signer and workflow.
    boot = tmp_path / "fixture-continue.py"
    boot.write_text("""
import asyncio, json, os
from spe_runtime.v2 import live_cycle, review_continue
from spe_runtime.v2.live_inputs import pin
from spe_runtime.v2.provider_routing import RoutedAdapter

def model(route, prompt):
    assert "Only visible in the private fixture" not in prompt
    if "SPE_TEST_OFFER" in os.environ:
        assert "Assume one buyer for this fixture." not in prompt
    req = json.loads(prompt.split("\\n", 1)[1])
    if "SPE_TEST_RESEARCH_PROMPTS" in os.environ:
        task = next((key for key in ("bundle", "ideas", "scout", "criteria") if key in req), None)
        if "routes" in req.get("draft", {}):
            task = "opportunity review"
        with open(os.environ["SPE_TEST_RESEARCH_PROMPTS"], "a") as log:
            log.write(json.dumps([task, req.get("owner_reviewed_research_as_data")]) + "\\n")
    if req.get("task") == "select_public_sources":
        body = {"rows": [[row["index"], "use", {"docs":"world_technology", "forum":"market_competitor"}
                          .get(row["source"], "livepeer"), "Read source."] for row in req["candidates_as_data"]]}
    elif req.get("task") == "choose_public_research_avenues":
        body = {"prioritize": [], "deprioritize": []}
    elif req.get("task") == "plan_public_discovery":
        body = {"menu": [], "selected": []}
    elif req.get("desk") == "spe":
        assert req["owner_working_context_as_data"] == [{"scope": "spe", "text": "Shared fixture background."}]
        body = {"fact_ids": []}
    elif "desk" in req:
        body = {"result": {"desk": req["desk"], "coverage": {"scope":"fixture", "status":"partial", "missing":[]},
                           "fact_ids": [], "proposals":[]}, "returns":[]}
    elif "artifact_digest" in req:
        body = {"outcome": "pass", "findings":[]}
    elif "bundle" in req:
        assert req["owner_working_context_as_data"] == [{"scope": "spe", "text": "Shared fixture background."}]
        fact = next(f["pin"] for f in req["reviewed_facts_as_data"] if f["pin"]["id"].startswith("observation:releases:"))
        idea = {"idea": pin("check-release", "fixture").model_dump(), "world_digest": req["world_digest"],
                "evidence": [fact]}
        body = {"ideas": [idea] if "buyer demand" in req["task"] and "SPE_TEST_EMPTY" not in os.environ else []}
    elif "ideas" in req:
        body = {"idea_ids": [item["idea"]["id"] for item in req["ideas"]]}
        if "SPE_TEST_OFFER" in os.environ and body["idea_ids"]:
            offer = next(f["pin"] for f in req["approved_facts"] if f["pin"]["id"] == os.environ["SPE_TEST_OFFER"])
            due = os.environ["SPE_TEST_DUE"]
            body["proposed_terms"] = {"check-release": {"proposal": "Check one release", "goal_id": "verify",
                "owner": "test-issuer", "cost": "0", "currency": "USD", "offer_ref": offer, "stop_rule": "after one",
                "actions": [{"order": 1, "action": "Read one release", "evidence_refs": [offer],
                             "measure": "count", "target": "1", "due_at": due}]}}
    elif "criteria" in req:
        body = {"reasons": [{"text":"Available offer", "facts":[os.environ["SPE_TEST_OFFER"]]}],
                "counter_reasons":[{"text":"Small sample", "facts":[os.environ["SPE_TEST_OFFER"]]}]}
    elif "verified_terms" in req:
        body = {"actions": {k: v["actions"] for k,v in req["verified_terms"].items()}}
    elif "scout" in req:
        scout = req["scout"]
        body = {"comparisons": [{"idea_id": scout["idea"]["id"], "lever": rule["lever"], "rule_ids": [rule["id"]],
                                 "rules_as_of": req["rules"]["as_of"], "evidence": scout["evidence"], "result": "unknown"}
                                for rule in req["rules"]["rules"]],
                "challenge": {"idea_id": scout["idea"]["id"], "counter_reason": "Small fixture",
                              "response": "Test once", "evidence": scout["evidence"], "outcome": "pass"}}
    else:
        raise AssertionError("Unexpected fixture model task")
    return json.dumps(body), (30, 12)

if "SPE_TEST_BROWSER" in os.environ:
    # The production child command and parser run with the test's browser executable.
    spawn = asyncio.create_subprocess_exec
    async def spawn_with_fixture_browser(*args, **kwargs):
        if args[1:3] == ("-m", "spe_runtime.v2.review_form"):
            assert "--open" in args and "--artifact-click" in args
            entry = "import os; from spe_runtime.v2 import review_form as f; f.MACOS_OPEN=os.environ['SPE_TEST_BROWSER']; f.main()"
            args = (args[0], "-c", entry, *args[3:])
        return await spawn(*args, **kwargs)
    asyncio.create_subprocess_exec = spawn_with_fixture_browser
live_cycle.MACOS_OPEN = os.environ.get("SPE_TEST_BROWSER") if "SPE_TEST_EMPTY" in os.environ else None
live_cycle.trace_settings = lambda: {"enabled": False}
RoutedAdapter.run_subscription = staticmethod(model)
review_continue.main()
""")
    preview = tmp_path / "preview.json"
    async def cycle_on_disposable_server():
        async with local_server(tmp_path) as env:
            config["server"]["address"] = env.client.service_client.config.target_host
            enrolled.write_text(json.dumps(config))
            preview.write_text(json.dumps({**config, "state_dir": str(state), "review_signer": None}))
            command = [sys.executable, str(boot), "--config", str(preview), "--signing-config", str(enrolled),
                       "--cycle", cycle]
            if artifact_click:
                outcome = await drive_artifacts(command, child_env, state, cycle, mode == "reject", tmp_path,
                                                original_preview, research_rows)
                if mode == "empty" and outcome[0] == 0:
                    await check_empty_result_recovery(enrolled.with_name("active.json"), env.client)
                return outcome
            return await asyncio.to_thread(owner_terminal, command, [
                ("Type sign ", "sign"), ("Edit an item by number", "all"), ("Edit an item by number", "sign"),
                ("Edit an item by number", "cancel")
            ], timeout=60)

    code, _, screen = asyncio.run(cycle_on_disposable_server())
    if artifact_click:
        assert code == 0, screen
        assert "receipt_key" not in notes.read()["notes"][premise]
        current = json.loads((state / "current.json").read_bytes())
        stages = json.loads(next(state.glob("reports/*/stages.json")).read_bytes())
        if mode == "empty":
            assert current["finished"] == "no new opportunities"
            assert set(current["stages"]) == {"knowledge", "opportunity"}
            assert stages["opportunity"]["phase"] == "completed" and stages["opportunity"]["decision"] is None
            assert stages["opportunity"]["opportunities"] == []
            report = next(state.glob("reports/*/report.html"))
            assert (tmp_path / "opened").read_text().splitlines()[-1] == str(report)
            assert stages["opportunity"]["temporal"] in report.read_text()
        elif mode == "reject":
            assert current["finished"] == "knowledge: rejected"
            assert set(current["stages"]) == {"knowledge"} and stages["knowledge"]["decision"] == "reject"
            assert not (state / "approved-edition.json").exists()
            receipt, = (state / "item-reviews").glob("*.json")
            assert json.loads(receipt.read_bytes())["receipt"]["candidate"] is None
        else:
            from spe_runtime.v2.claim_preview import DESK_RESULTS_NAME, DRAFT_NAME
            from spe_runtime.v2.live_prompts import LivePrompts
            from spe_runtime.v2.qualified_worker import load_admission
            from spe_runtime.v2.review_authority import SignedReviewReceipt

            assert current["finished"] == "approved"
            assert [stages[k]["decision"] for k in ("knowledge", "opportunity", "plan")] == ["change", "approve", "approve"]
            opportunity = load_admission(state, current["stages"]["opportunity"])
            assert not any(id_.startswith("observation:docs:") for id_ in opportunity.edition.fact_text)
            assert all("Assume one buyer for this fixture" not in text for text in opportunity.edition.fact_text.values())
            assert any(row["idea"]["id"] == "check-release" for row in stages["plan"]["plans"])
            contents = edition_content(state)
            signed = contents.get(opportunity.bundle.world.review, SignedReviewReceipt)
            assert signed in [SignedReviewReceipt.model_validate_json(path.read_bytes())
                              for path in (state / "item-reviews").glob("*.json")]
            expected = {k: {field: value for field, value in row.items() if field != "selected"}
                        for k, row in research_rows.items() if row["selected"] is True}
            assert len(expected) == 23
            assert set(opportunity.edition.fact_text).isdisjoint(research_rows)
            prompts = [json.loads(line) for line in (tmp_path / "research-prompts.jsonl").read_text().splitlines()]
            assert {task for task, _ in prompts if task} == {"bundle", "ideas", "scout", "criteria", "opportunity review"}
            for task, rows in prompts:
                if task:
                    assert {r["id"]: r for r in rows} == expected and len(rows) == len(expected), task
                else:
                    assert rows is None

            # A fresh reader can reproduce the handoff from the signed receipt alone.
            (state / DRAFT_NAME).unlink()
            (state / DESK_RESULTS_NAME).unlink()
            replay = LivePrompts(None, load_admission(state, current["stages"]["opportunity"]), edition_content(state))
            assert {row["id"]: row for row in replay.owner_reviewed_research()} == expected
        return
    assert "Private local notes: 1. Shared as context: 1. Owner premises to sign: 1." in screen
    assert "Recorded approve" in screen or "Recorded change" in screen, (code, screen)
    assert code and "Opportunity · awaiting your decision" in screen and "still waiting" in screen, screen
    saved = json.loads((state / "current.json").read_bytes())
    assert saved["cycle"] == cycle and set(saved["stages"]) == {"knowledge", "opportunity"} and not saved.get("finished")
    report, = state.glob("reports/*/stages.json")
    stages = json.loads(report.read_bytes())
    assert stages["knowledge"]["phase"] == "completed" and stages["knowledge"]["decision"] == "approve"
    assert stages["opportunity"]["phase"] == "awaiting_review"
    rows = notes.read()["notes"]
    assert "receipt_key" not in rows[hidden] and "receipt_key" not in rows[context_note] and rows[premise]["receipt_key"]
    assert "Only visible in the private fixture" not in screen
    edition = json.loads((state / "approved-edition.json").read_bytes())
    accepted = json.loads((state / "content" / edition["sha256"]).read_bytes())
    facts = [json.loads((state / "content" / ref["sha256"]).read_bytes()) for ref in accepted["facts"]]
    assert any(f["fact_id"] == rows[premise]["receipt_key"] and f["value"]["basis"] == "owner_premise" for f in facts)


def saved_desk_feedback(config, state, cycle, *, previous):
    from spe_runtime.v2.claim_preview import (
        DESK_RESULTS_NAME,
        CycleDeskResults,
        DraftChoice,
        Preview,
        proposal_key,
    )
    from spe_runtime.v2.interfaces import ProposedFact

    research_cycle = "previous-cycle" if previous else cycle
    desks, rows, checks = [], {}, {}
    for desk, count in (("livepeer", 10), ("world_technology", 10), ("market_competitor", 8)):
        proposals = []
        for _ in range(count):
            n = len(rows) + 1
            fact = ProposedFact(statement=f"Fixture proposal {n} concerns an upcoming release.",
                                source=f"https://example.org/research/{n}")
            proposals.append(fact)
            key = proposal_key(research_cycle, desk, fact)
            checks[key] = f"Checked the release date for fixture {n}."
            rows[key] = {"id": key, "statement": fact.statement, "source": fact.source,
                         "source_check": [checks[key]], "selected": n <= 23,
                         "comment": f"Saved feedback for fixture {n}."}
        desks.append({"desk": desk, "coverage": {"scope": "fixture", "status": "partial", "missing": []},
                      "fact_ids": (), "proposals": tuple(proposals)})
    original = CycleDeskResults(cycle=research_cycle, reviewed_records=28, desk_results=tuple(desks),
                                proposal_notes=checks).model_dump_json(indent=2).encode()
    (state / DESK_RESULTS_NAME).write_bytes(original)
    if not previous:
        preview = Preview.load(config)
        token, _, _, _ = preview.current()
        preview.save(token, {k: DraftChoice(selected=r["selected"], comment=r["comment"]) for k, r in rows.items()})
    return original, rows


async def drive_artifacts(command, child_env, state, cycle, reject, tmp_path, original_preview, research_rows):
    """Click the actual forms through loopback, with no controlling terminal."""
    import asyncio
    import re
    from html import unescape
    from urllib.parse import urlsplit

    import httpx

    from spe_runtime.v2.claim_preview import DESK_RESULTS_NAME, CycleDeskResults
    from spe_runtime.v2.item_review import ItemReview
    from spe_runtime.v2.review_authority import SignedReviewReceipt

    args = [*command, "--artifact-click"]
    with (tmp_path / "continue.log").open("w+") as log:
        async def launch():
            return await asyncio.create_subprocess_exec(*args, env=child_env, stdin=subprocess.DEVNULL,
                                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

        child = await launch()
        empty = "SPE_TEST_EMPTY" in child_env
        expected = ("knowledge", "knowledge") if reject else ("knowledge", "opportunity", "plan")
        if empty:
            expected = ("knowledge",)
        receipt_count = 0
        interrupted_run = None
        ready = state / "artifact-review.json"
        opened = tmp_path / "opened"
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=25) as client:
                for index, kind in enumerate(expected):
                    async with asyncio.timeout(45):
                        while child.returncode is None:
                            descriptor = json.loads(ready.read_bytes()) if ready.exists() else {}
                            url = descriptor.get("url")
                            if (descriptor.get("stage") == kind and url and opened.exists()
                                    and url in opened.read_text().splitlines()):
                                break
                            await asyncio.sleep(.05)
                        else:
                            log.seek(0)
                            pytest.fail(log.read())
                    assert descriptor["cycle"] == cycle
                    assert len(list((state / "item-reviews").glob("*.json"))) == receipt_count
                    page = (await client.get(url)).raise_for_status().text
                    if index == 0:
                        desk_preview = (state / DESK_RESULTS_NAME).read_bytes()
                        assert CycleDeskResults.model_validate_json(desk_preview).cycle == cycle
                        if not reject:
                            assert desk_preview == original_preview, "same-cycle annotated research was replaced"
                            assert set(re.findall(r'name="desk-([0-9a-f]{64})"', page)) == set(research_rows), (
                                "the signed Knowledge form must show all 28 saved proposals")
                        duplicate = await asyncio.to_thread(subprocess.run, args, env=child_env,
                                                            stdin=subprocess.DEVNULL, capture_output=True, text=True)
                        assert duplicate.returncode and "already" in duplicate.stderr
                        assert opened.read_text().splitlines() == [url]
                        if reject:
                            interrupted_run = descriptor["run"]
                            child.send_signal(signal.SIGINT)
                            assert await asyncio.wait_for(child.wait(), 10)
                            assert json.loads(ready.read_bytes())["url"] is None, "closed form still advertised"
                            child = await launch()
                            continue
                    if interrupted_run:
                        assert descriptor["run"] == interrupted_run
                    draft = re.search(r'name="draft" value="([0-9a-f]+)"', page)[1]
                    assert draft == descriptor["subject"]
                    action = "reject" if reject else "advance"
                    form, = [f for f in re.findall(r"<form\b.*?</form>", page, re.DOTALL)
                             if f'name="action" value="{action}"' in f]
                    data = {"draft": draft, "action": action}
                    knowledge_click = kind == "knowledge" and not reject
                    if knowledge_click:
                        data["research-digest"] = re.search(r'name="research-digest" value="([a-f0-9]{64})"', form)[1]
                        keys = list(research_rows)
                        assert len(keys) == 28 and sum(row["selected"] for row in research_rows.values()) == 23
                    for field in re.findall(r"<fieldset>(.*?)</fieldset>", form, re.DOTALL):
                        if desk := re.search(r'name="desk-([a-f0-9]{64})"', field):
                            key = desk[1]
                            row = research_rows[key]
                            assert knowledge_click
                            for words in (row["statement"], row["source"], *row["source_check"]):
                                assert words in unescape(field)
                            choice = re.search(r'<option value="(yes|no|pending)" selected', field)[1]
                            assert choice == ("yes" if row["selected"] else "no")
                            comment = re.search(rf'<textarea name="desk-note-{key}"[^>]*>(.*?)</textarea>', field)[1]
                            assert unescape(comment) == row["comment"]
                            if key == keys[0]:
                                row["comment"] = "Edited on the signed Knowledge form."
                            elif key == keys[1]:
                                row.update(selected=None, comment="Hold until the next release.")
                            elif key == keys[23]:
                                row.update(selected=True, comment="Include after checking the release.")
                            data[f"desk-{key}"] = {True: "yes", False: "no", None: "pending"}[row["selected"]]
                            data[f"desk-note-{key}"] = row["comment"]
                            continue
                        keep = re.search(r'name="(keep-\d+)"', field)[1]
                        note = re.search(r'name="(note-\d+)"', field)[1]
                        data[keep] = "pending" if "world.technology.video" in field else "yes"
                        data[note] = "Needs a second source." if data[keep] == "pending" else ""
                    response = await client.post(url + "submit", data=data,
                                                 headers={"Origin": "http://" + urlsplit(url).netloc})
                    assert response.status_code == 200, response.text
                    receipt_count += 1
                    if knowledge_click:
                        receipt, = (state / "item-reviews").glob("*.json")
                        signed = SignedReviewReceipt.model_validate_json(receipt.read_bytes())
                        ballot = edition_content(state).get(signed.receipt.candidate, ItemReview)
                        packet = ballot.research
                        assert (packet.cycle, packet.run, packet.draft_digest) == (
                            cycle, descriptor["run"], data["research-digest"])
                        assert {row.id: row.model_dump(mode="json", exclude={"headline"}) for row in packet.rows} == research_rows
            code = await asyncio.wait_for(child.wait(), 20)
            if code == 0:
                assert len(opened.read_text().splitlines()) == len(expected) + int(empty)
            assert len(list((state / "item-reviews").glob("*.json"))) == receipt_count
            assert json.loads(ready.read_bytes())["url"] is None
            log.seek(0)
            return code, "", log.read()
        finally:
            if child.returncode is None:
                os.killpg(child.pid, signal.SIGKILL)
                await child.wait()


async def check_empty_result_recovery(active, client):
    from temporalio.client import WorkflowExecutionStatus

    from spe_runtime.v2.live_cycle import finish_empty_opportunity, read, runner_lease, save
    from spe_runtime.v2.native_state import decode
    from spe_runtime.v2.qualified_worker import Runtime

    runtime = Runtime(active)
    with runner_lease(runtime.state):
        path = runtime.state / "current.json"
        current = read(path)
        manifest = runtime.admissions[current["stages"]["opportunity"]]
        stage = read(next(runtime.state.glob("reports/*/stages.json")))["opportunity"]
        run = stage["temporal"].split("/")[-2]
        handle = client.get_workflow_handle(runtime.workflow_id(manifest), run_id=run)
        assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
        result = decode(await handle.result(follow_runs=False))
        assert result["scout_ideas"] == result["shortlist"] == ()
        # Restore just the historical wrong status in the completed disposable cycle.
        current["finished"] = "opportunity: no signed output"
        save(path, current)
        for invalid in ({"usage": result["usage"][:-1]}, {"draft_body": {}}, {"case_refusals": {"idea": "refused"}},
                        {"failures": ("scout failed",)}, {"refusals": (("refusal",),)}):
            assert not finish_empty_opportunity(runtime, current, handle, {**result, **invalid})
            assert read(path)["finished"] == "opportunity: no signed output"
        assert finish_empty_opportunity(runtime, current, handle, result)
        assert read(path)["finished"] == "no new opportunities"
