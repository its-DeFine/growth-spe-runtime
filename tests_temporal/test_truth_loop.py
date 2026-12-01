"""Truth enters the same signed inbox and pinned edition as structured operator facts."""

import json
import re
from datetime import UTC, datetime, timedelta
from html import unescape

import pytest
from test_factbook_form import book, running_form  # noqa: F401
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401

from spe_runtime.v2.factbook_intake import FormError
from spe_runtime.v2.knowledge_edition import TRUTH_CATALOGUE, EditionDraft, EditionSealNode
from spe_runtime.v2.knowledge_intake import OperatorIntakeNode
from spe_runtime.v2.knowledge_spe import operator_data
from spe_runtime.v2.operator_intake import Fact, OperatorRegistry, OperatorStatement
from spe_runtime.v2.qualified_worker import edition_content


def test_free_text_form_enters_edition_and_leaves_context_at_exact_expiry(book, private_knowledge_config):  # noqa: F811
    config, admitted = private_knowledge_config
    state = config.parent / json.loads(config.read_text())["state_dir"]
    content = edition_content(state)
    words = "The owner can review pilot results on Friday."
    fields = {"view": "spe", "kind": "truth", "statement": words, "expires": "7d"}
    with running_form(config, admitted, book) as request:
        status, page = request("compose?kind=truth&view=spe")
        assert status == 200 and 'name="statement"' in page and 'name="expires"' in page
        status, page = request("preview", fields)
        assert status == 200
        signed = OperatorStatement.model_validate_json(unescape(re.search(r"<pre>(.*?)</pre>", page, re.DOTALL)[1]))
        assert "Saved to the inbox" in request("submit", {"preview": signed.statement_id})[1]

    from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
    snapshots = OfflineKnowledgeInbox(state / "inbox-snapshots")
    initial = snapshots.admit({"prior_edition": book.admission.prior_edition}, inbox=book.inbox)
    now = datetime.now(UTC)
    context = book.admission.context.model_copy(update={"cutoff": now, "learned_cutoff": now})
    ingest = OperatorIntakeNode(snapshots.resolve, content.accept, OperatorRegistry(operators=(book.operator,)),
                                book.verifier(), TRUTH_CATALOGUE.slots)
    checked = ingest(initial, context=context, model_port=None)
    seal_node = EditionSealNode(content, book.admission.rights, lambda _: ())
    edition = seal_node({**initial, **checked}, context=context)["artifact"].pin
    fact, = [content.get(pin, Fact) for pin in content.get(edition, EditionDraft).facts]
    expiry = signed.said_at + timedelta(days=7)
    assert fact.value == {"statement": words, "expires_at": expiry.isoformat()}
    existing = {"prior_edition": edition}
    row, = operator_data(content, existing, expiry - timedelta(microseconds=1))
    assert (row["status"], row["author"], row["statement"]) == ("true", book.operator, words)
    assert operator_data(content, existing, expiry) == []
    later = seal_node(existing, context=context.model_copy(update={"cutoff": expiry}))["artifact"].pin
    assert content.get(content.get(later, EditionDraft).facts[0], Fact).status == "expired"
    assert content.get(content.get(edition, EditionDraft).facts[0], Fact).status == "supported"


@pytest.mark.parametrize("term", ["0d", "-1d", "7", "1.5d"])
def test_truth_rejects_invalid_expiry_before_signing(book, term):  # noqa: F811
    with pytest.raises(FormError, match="expiry in days"):
        book.preview({"view": "world", "kind": "truth", "statement": "Sample.", "expires": term}, datetime.now(UTC))


def test_cli_decisions_and_scores_are_durable_and_freeze_once(book, private_knowledge_config, capsys):  # noqa: F811
    from contextlib import closing

    from spe_runtime.v2.contracts import Coverage
    from spe_runtime.v2.interfaces import DeskResult, ProposedFact
    from spe_runtime.v2.qualified_worker import Runtime
    from spe_runtime.v2.truth_cli import main
    from spe_runtime.v2.truth_loop import scope_of

    config, admitted = private_knowledge_config
    settings = json.loads(config.read_text())
    settings["truth"] = {"inbox": str(book.inbox), "operator": book.operator, "key_id": book.key_id, "sign_with": book.command}
    config.write_text(json.dumps(settings))
    run = Runtime(config)
    admission = run.admissions[admitted]
    scope = scope_of(run.config.server.namespace, admission.context)

    def cli(*args):
        assert main(["--config", str(config), *args]) == 0
        return capsys.readouterr().out.strip()

    withdrawn = set()
    for view in ("world", "livepeer", "spe"):
        key = cli("add", f"{view} sample.", "--view", view, "--source", "meeting", "--expires", "7d")
        assert cli("retract", key) == key
        withdrawn.add(key)
    claims = tuple(ProposedFact(statement=word, source="recorded example") for word in ("First.", "Second."))
    desk = DeskResult(desk="livepeer", coverage=Coverage(status="complete", scope="fixture", missing=[]),
                      fact_ids=(), proposals=claims)
    scores = [{"criterion": "evidence_present", "result": "fail"}, {"criterion": "evidence_identified", "result": "pass"}]
    run.truth.record(scope, "run-one", "knowledge", (desk,), scores, "1" * 32)
    first, second = json.loads(cli("proposals"))
    assert first["view"] == "livepeer" and second["source"] == claims[1].source
    approved = cli("approve", first["id"])
    assert cli("approve", first["id"]) == approved
    cli("reject", second["id"], "--reason", "Evidence is incomplete.")
    with pytest.raises(SystemExit):
        cli("approve", second["id"])
    run.truth.record(scope, "run-one", "knowledge", (desk,), scores, "2" * 32)
    assert json.loads(cli("proposals")) == []
    assert cli("retract", approved) == approved
    withdrawn.add(approved)
    with closing(run.journal.connect()) as db:
        snapshot = run.inbox.admit({"prior_edition": admission.prior_edition}, inbox=book.inbox,
                                   approved=run.truth.approved(db, scope))
    now = datetime.now(UTC)
    cycle = admission.context.model_copy(update={"cutoff": now, "learned_cutoff": now})
    intake = OperatorIntakeNode(run.inbox.resolve, run.content.accept, OperatorRegistry(operators=(book.operator,)),
                                book.verifier(), TRUTH_CATALOGUE.slots)
    inputs = {**snapshot, **intake(snapshot, context=cycle, model_port=None)}
    assert not operator_data(run.content, inputs, now)
    edition = EditionSealNode(run.content, admission.rights, lambda _: ())(inputs, context=cycle)["artifact"].pin
    facts = [run.content.get(ref, Fact) for ref in run.content.get(edition, EditionDraft).facts]
    assert {f.fact_id for f in facts if "statement" in f.value and f.status == "retracted"} == withdrawn

    result = json.loads(cli("eval", "set", "run-one", "--score", "0", "--note", "Add a date."))
    assert result == json.loads(cli("eval", "show", "run-one"))
    assert (result["automatic"], result["effective"], result["trace_id"]) == (50, 0, "1" * 32)

    with closing(run.journal.connect()) as db, db:
        assert len(run.truth.approved(db, scope)) == 1
        assert json.loads(run.truth.approved(db, scope)[0])["mark"]["kind"] == "signed"
        assert db.execute("SELECT reason FROM fact_proposals WHERE id=?", (second["id"],)).fetchone() == (
            "Evidence is incomplete.",)
        run.truth.freeze(db, "next", scope, None)
        run.truth.freeze(db, "other", "different-scope", None)
    run.truth.record(scope, "newer-run", "knowledge", (), scores, None)
    cli("eval", "set", "run-one", "--score", "90", "--note", "Later edit.")
    with closing(run.journal.connect()) as db, db:
        run.truth.freeze(db, "next", scope, None)
    assert run.truth.feedback("next")[0]["note"] == "Add a date."
    assert run.truth.feedback("other") == []
    with closing(run.journal.connect()) as db, db:
        run.truth.freeze(db, "after-edit", scope, None)
    assert run.truth.feedback("after-edit")[0]["note"] == "Later edit."


def test_demo_two_native_cycles(tmp_path):
    import asyncio
    from pathlib import Path

    from conftest import CLONE, TEMPORAL
    from temporalio.testing import WorkflowEnvironment

    from spe_runtime.v2.knowledge_edition import EditionDraft
    from spe_runtime.v2.qualified_worker import Runtime

    if not TEMPORAL.is_file():
        pytest.skip("Set SPE_AB_TEMPORAL to a local Temporal CLI for the two-cycle demo.")

    async def scenario():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=str(TEMPORAL), ip="127.0.0.1") as env:
            port = env.client.service_client.config.target_host.split(":")[-1]
            proc = await asyncio.create_subprocess_exec(
                str(CLONE / "scripts/demo_truth_loop.sh"), "--port", port, "--output", str(tmp_path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
            assert proc.returncode == 0, output.decode()
            root, = tmp_path.glob("truth-demo-*")
            runtime = Runtime(root / "runtime.json")
            manifest, = runtime.admissions.values()
            assert not list(root.rglob("disposable-demo-signer"))
            links = re.findall(r"^http://localhost:8233/namespaces/default/workflows/(.+?)/([\w-]+)/history$",
                               output.decode(), re.MULTILINE)
            from urllib.parse import unquote
            assert len(links) == 2
            for workflow, run in links:
                handle = env.client.get_workflow_handle(unquote(workflow), run_id=run)
                assert (await handle.describe()).status.name == "COMPLETED"
                assert runtime.truth.evaluation(run)["trace_id"] is None
            assert runtime.truth.evaluation(links[0][1])["effective"] == 75
            parent = runtime.content.get(manifest.prior_edition, EditionDraft)
            assert not parent.facts and not any(desk.proposals for desk in parent.desk_results)
            handle = env.client.get_workflow_handle(unquote(links[1][0]), run_id=links[1][1])
            from spe_runtime.v2.native_state import decode
            latest = decode(await handle.result())["edition_decision"]
            edition = runtime.content.get(latest.artifact.pin, EditionDraft)
            assert edition.parent == manifest.prior_edition and len(edition.facts) == 2
            assert all(runtime.content.get(ref, Fact).status == "supported" for ref in edition.facts)
            report = Path(re.search(r"^Cycle 2 report: (.*)$", output.decode(), re.MULTILINE)[1])
            for path in (report, report.with_suffix(".html")):
                body = path.read_text()
                assert "Approved proposal" in body and "Owner truth" in body and "Feedback applied" in body
                assert "Give the date beside each source." in body

    asyncio.run(scenario())


def test_delayed_intake_uses_verified_submission_and_refuses_unsubmitted_or_revoked_receipts(
    book, private_knowledge_config,  # noqa: F811
):
    from spe_runtime.v2.operator_intake import write_statement
    from spe_runtime.v2.qualified_worker import Runtime

    config, admitted = private_knowledge_config
    path = book.config_root / book.trust.revocations
    revocations = json.loads(path.read_text())
    now = datetime.now(UTC)
    later = now + timedelta(days=1)
    revocations["next_update"] = (later + timedelta(hours=1)).isoformat()
    path.write_text(json.dumps(revocations))
    data = {"view": "world", "kind": "truth", "statement": "The pilot lasts seven days.", "expires": "7d"}
    accepted = book.preview(data, now)
    book.submit(accepted, now)
    other = book.preview({**data, "statement": "Unsubmitted preview."}, now)
    write_statement(book.inbox, other)
    assert accepted.mark.expires < later

    run = Runtime(config)
    manifest = run.admissions[admitted]
    context = manifest.context.model_copy(update={"cutoff": later, "learned_cutoff": later})
    state = run.inbox.admit({"prior_edition": manifest.prior_edition}, inbox=book.inbox)
    workload = run.workload(manifest, run.workflow_id(manifest))
    from spe_runtime.v2.execution import ActivityContext
    activity = ActivityContext(context, "fixture-workflow", "fixture-run", "fixture-step")

    def dispositions():
        result = workload.steps["operator_intake"](state, activity)
        return {row.statement_id: row for row in result["statements"]}

    rows = dispositions()
    assert rows[accepted.statement_id].read_back_ref
    assert rows[other.statement_id].refusal_code == "receipt_expired"
    revocations["receipts"] = [accepted.mark.receipt_id]
    path.write_text(json.dumps(revocations))
    workload = run.workload(manifest, run.workflow_id(manifest))
    assert dispositions()[accepted.statement_id].refusal_code == "actor_revoked"


def test_worker_evaluation_keeps_the_report_trace(private_knowledge_config, tmp_path):  # noqa: F811
    import asyncio

    from conftest import TEMPORAL
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from support import local_server

    from spe_runtime.v2.native_worker import make_worker
    from spe_runtime.v2.qualified_worker import Runtime

    if not TEMPORAL.is_file():
        pytest.skip("Local Temporal CLI is not installed.")
    config, admitted = private_knowledge_config
    settings = json.loads(config.read_text())
    settings["trace"] = {"enabled": True, "endpoint": "http://127.0.0.1:9/v1/traces"}
    config.write_text(json.dumps(settings))
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    run = Runtime(config, tracer=provider.get_tracer("fixture"))

    async def scenario():
        async with (
            local_server(tmp_path) as env,
            make_worker(env.client, run.config.server.task_queue, run.handler()),
        ):
            handle = await run.start(env.client, admitted)
            await asyncio.wait_for(handle.result(), timeout=20)
            return run.truth.evaluation(handle.result_run_id)
    try:
        evaluation = asyncio.run(scenario())
        report_span, = [span for span in spans.get_finished_spans() if span.name == "spe.publish_report"]
        assert evaluation["trace_id"] == f"{report_span.context.trace_id:032x}"
        assert evaluation["automatic"] is None and evaluation["criteria"] == []
    finally:
        provider.shutdown()


def test_leaving_out_an_owner_truth_preserves_its_signed_intake_without_replaying_it(book, private_knowledge_config):
    from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
    from spe_runtime.v2.knowledge_edition import narrow_edition
    from spe_runtime.v2.knowledge_spe import load_and_fetch

    config, _ = private_knowledge_config
    state_root = config.parent / json.loads(config.read_text())["state_dir"]
    content = edition_content(state_root)
    snapshots = OfflineKnowledgeInbox(state_root / "inbox-snapshots")
    now = datetime.now(UTC)
    record = book.preview({"view": "world", "kind": "truth", "statement": "An unconfirmed date."}, now)
    book.submit(record, now)
    admitted = snapshots.admit({"prior_edition": book.admission.prior_edition}, inbox=book.inbox)
    context = book.admission.context.model_copy(update={"cutoff": now, "learned_cutoff": now})
    intake = OperatorIntakeNode(snapshots.resolve, content.accept, OperatorRegistry(operators=(book.operator,)),
                                book.verifier(), TRUTH_CATALOGUE.slots)
    proposed = {**admitted, **intake(admitted, context=context, model_port=None)}
    seal = EditionSealNode(content, book.admission.rights, lambda _: ())
    draft = content.get(seal(proposed, context=context)["artifact"].pin, EditionDraft)
    official = narrow_edition(content, draft, set(), now)
    assert not official.facts and official.accepted == draft.accepted
    next_run = {**admitted, "prior_edition": content.put("knowledge-edition", official)}
    assert operator_data(content, next_run, now) == []
    loaded = load_and_fetch(next_run, context=context, content=content, fetch=lambda _: ())
    assert not intake({**next_run, **loaded}, context=context, model_port=None)["statements"]
