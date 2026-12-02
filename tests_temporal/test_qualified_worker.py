"""Exercise the packaged worker with pinned input and real public-key verification."""

import asyncio
import base64
import json
import os
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier

import pytest
from conftest import TEMPORAL
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from temporalio.api.failure.v1 import Failure as TemporalFailure
from temporalio.converter import FailureConverter, PayloadConverter

from spe_runtime.contracts import digest
from spe_runtime.v2.contracts import Actor, Context, Pin, ReviewReceipt
from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
from spe_runtime.v2.knowledge_edition import CATALOGUE, Charter, CoverageTable, EditionContent, EditionDraft
from spe_runtime.v2.native_state import decode
from spe_runtime.v2.native_worker import ActivityJournal, make_worker
from spe_runtime.v2.operator_intake import StatementInbox, StatementReplayed, make_statement, write_statement
from spe_runtime.v2.qualified_worker import KnowledgeAdmission, Runtime, private_dir, worker_lease
from spe_runtime.v2.receipt_verifier import FINAL_REVIEWER_ROLE, HUMAN_TO_RECEIPT, OPERATOR_ROLE
from spe_runtime.v2.review_authority import InterruptBinding, SignedReviewReceipt, signed_message
from spe_runtime.v2.routes import FinalReviewOutcome
from spe_runtime.v2.runtime_config import ED25519, Server, TLSConfig, Trust


def pin(name):
    return Pin(id=name, version="1", sha256=digest(name))


def test_inbox_snapshot_reads_only_regular_entries(tmp_path):
    inbox = private_dir(tmp_path / "inbox")
    (inbox / "ordinary.json").write_bytes(b"{}")
    sample = tmp_path / "sample.json"
    sample.write_bytes(b'{"sample":"outside inbox"}')
    (inbox / "linked.json").symlink_to(sample)
    store = OfflineKnowledgeInbox(tmp_path / "snapshots")
    admitted = store.admit({"prior_edition": pin("parent")}, inbox=inbox)
    files = dict(store.resolve(admitted["operator_inbox_ref"]).files)
    assert files == {digest("ordinary.json"): base64.b64encode(b"{}").decode(),
                     digest("linked.json"): None}
    dispositions = {name: errors for _, name, errors in StatementInbox(inbox).pending()}
    assert dispositions["linked.json"] == ["pinned_input_unavailable"]


def test_operator_inbox_publishes_one_private_statement_per_id(tmp_path):
    inbox = tmp_path / "inbox"
    now = datetime.now(UTC)
    drafts = [
        make_statement(
            {"statement_id": "sample", "kind": "fact", "text": text, "operator": "tester",
             "claims": [{"model": "spe", "slot": "spe.tools.runtime", "value": text, "as_of": now.isoformat()}]},
            channel="local_command", said_at=now, signer=None,
        )
        for text in ("first draft", "second draft", "third draft", "fourth draft")
    ]
    ready = Barrier(len(drafts))

    def publish(statement):
        ready.wait(timeout=5)
        try:
            return write_statement(inbox, statement)
        except StatementReplayed:
            return "conflict"

    mask = os.umask(0o022)
    try:
        with ThreadPoolExecutor(max_workers=len(drafts)) as writers:
            results = list(writers.map(publish, drafts))
    finally:
        os.umask(mask)
    assert sorted(results) == ["conflict", "conflict", "conflict", "written"]
    winner = drafts[results.index("written")]
    entry, = inbox.iterdir()
    assert stat.S_IMODE(inbox.stat().st_mode) == 0o700
    assert stat.S_IMODE(entry.stat().st_mode) == 0o600
    assert write_statement(inbox, winner) == "unchanged"
    assert StatementInbox(inbox).pending() == ((winner, entry.name, []),)


@pytest.fixture
def authority(tmp_path):
    now = datetime.now(UTC)
    private = Ed25519PrivateKey.generate()
    public = base64.urlsafe_b64encode(private.public_key().public_bytes_raw()).decode().rstrip("=")
    registry = {
        "schema": "spe.review.issuers.v1", "version": "test-registry",
        "issued": (now - timedelta(minutes=5)).isoformat(),
        "issuers": [{
            "issuer": "test-issuer", "roles": [FINAL_REVIEWER_ROLE, OPERATOR_ROLE],
            "audiences": ["test-audience"], "max_ttl_seconds": 3600,
            "keys": [{
                "key_id": "test-public-key", "alg": ED25519, "public_key": public,
                "not_before": (now - timedelta(minutes=10)).isoformat(),
                "not_after": (now + timedelta(hours=4)).isoformat(),
            }],
        }],
    }
    revocations = {
        "schema": "spe.review.revocations.v1", "version": "test-revocations",
        "issued": registry["issued"], "next_update": (now + timedelta(hours=1)).isoformat(),
    }
    registry_path = tmp_path / "issuers.json"
    registry_path.write_text(json.dumps(registry))
    (tmp_path / "revocations.json").write_text(json.dumps(revocations))
    return now, private, registry_path


def test_ed25519_trust_rejects_bad_signatures_and_replay_across_reopen(tmp_path, authority):
    now, signer, registry_path = authority
    trust = Trust(audience="test-audience", registry=registry_path.name, revocations="revocations.json")
    journal = tmp_path / "journal.db"
    verifier = trust.verifier(tmp_path, ActivityJournal(journal).receipt_ledger("operation"))
    artifact = pin("artifact")
    binding = InterruptBinding(
        workflow_version="n1-test", task_id="task", revision_id="rev", operation_id="approval",
        artifact_digest=artifact.sha256, kind="report", policy_digest=pin("policy").sha256,
    )
    receipt = ReviewReceipt(
        schema="spe.review.receipt.v1", request=pin("request"), subject=artifact,
        candidate=None, parent_edition=pin("parent"),
        actor=Actor(issuer="test-issuer", audience="test-audience", subject="reviewer",
                    role=FINAL_REVIEWER_ROLE, delegation=None),
        decision=HUMAN_TO_RECEIPT[FinalReviewOutcome.APPROVE], approved_output=artifact,
        issued=now - timedelta(seconds=1), expires=now + timedelta(minutes=15),
        revocation_version="test-revocations", auth_receipt="auth-1", continuation_id="cont-1",
    )
    unsigned = SignedReviewReceipt(
        schema="spe.review.envelope.v1", receipt=receipt, binding=binding,
        receipt_id="receipt-1", key_id="test-public-key", alg=ED25519, signature="unsigned",
    )
    proof = lambda data: base64.urlsafe_b64encode(data).decode().rstrip("=")
    forged = unsigned.model_copy(update={"signature": proof(Ed25519PrivateKey.generate().sign(signed_message(unsigned)))})
    envelope = unsigned.model_copy(update={"signature": proof(signer.sign(signed_message(unsigned)))})
    assert "signature_invalid" in verifier.verify(forged, binding)
    for decision, output in (("approve", artifact), ("reject", None), ("change", pin("revised"))):
        other_subject = receipt.model_copy(update={
            "subject": pin("other-draft"), "decision": HUMAN_TO_RECEIPT[decision], "approved_output": output,
        })
        inconsistent = unsigned.model_copy(update={"receipt": other_subject})
        signed = inconsistent.model_copy(update={"signature": proof(signer.sign(signed_message(inconsistent)))})
        result = verifier.accept(signed, binding, decision=decision, run_id="run")
        assert "subject_mismatch" in result.codes
        assert verifier.ledger.records() == ()
    assert verifier.accept(envelope, binding, decision="approve", run_id="run").accepted

    reopened = trust.verifier(tmp_path, ActivityJournal(journal).receipt_ledger("operation"))
    assert not reopened.accept(envelope, binding, decision="approve", run_id="run").accepted
    assert len(reopened.ledger.records()) == 1
    revocations = tmp_path / "revocations.json"
    data = json.loads(revocations.read_text())
    data["keys"] = ["test-issuer/test-public-key"]
    revocations.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="non-revoked"):
        trust.verifier(tmp_path, ActivityJournal(journal).receipt_ledger("operation"))


def test_tls_auth_never_falls_back_to_plaintext(monkeypatch, tmp_path):
    calls = []

    async def recorded_client(address, **kwargs):
        calls.append((address, kwargs))
        return object()

    monkeypatch.setattr("spe_runtime.v2.runtime_config.Client.connect", recorded_client)
    fields = {"address": "temporal.example:7233", "namespace": "spe-test", "task_queue": "spe-test"}
    with pytest.raises(ValidationError):
        Server(**fields, auth="none")
    with pytest.raises(ValidationError):
        Server(**fields, auth="api_key")
    config = Server(**fields, auth="api_key", api_key_ref="SPE_TEST_TEMPORAL_IDENTITY")
    monkeypatch.delenv("SPE_TEST_TEMPORAL_IDENTITY", raising=False)
    with pytest.raises(RuntimeError, match="not set"):
        asyncio.run(config.connect())
    assert not calls
    monkeypatch.setenv("SPE_TEST_TEMPORAL_IDENTITY", "recorded-test-identity")
    asyncio.run(config.connect())
    _, request = calls.pop()
    assert isinstance(request["tls"], TLSConfig)
    assert request["namespace"] == "spe-test" and request["api_key"] == "recorded-test-identity"  # pragma: allowlist secret - recorded test identity

    for ref, value in (("TEST_CERT_FILE", "certificate-fixture"), ("TEST_KEY_FILE", "key-fixture")):
        path = tmp_path / ref
        path.write_text(value)
        monkeypatch.setenv(ref, str(path))
    asyncio.run(Server(**fields, auth="mtls", client_cert_file_ref="TEST_CERT_FILE",
                       client_key_file_ref="TEST_KEY_FILE").connect())  # pragma: allowlist secret - environment name
    _, request = calls.pop()
    assert request["api_key"] is None
    assert request["tls"].client_cert == b"certificate-fixture"
    assert request["tls"].client_private_key == b"key-fixture"


@pytest.fixture
def private_knowledge_config(tmp_path, authority):
    now, _, _ = authority
    state = private_dir(tmp_path / "private-state")
    content_dir = private_dir(state / "content")
    admissions = private_dir(state / "admissions")
    inbox_dir = private_dir(tmp_path / "inbox")
    snapshots = private_dir(state / "inbox-snapshots")
    content = EditionContent(lambda ref: (content_dir / ref.sha256).read_bytes(),
                             lambda ref, raw: (content_dir / ref.sha256).write_bytes(raw))
    coverage = content.put("coverage", CoverageTable(rows=()))
    edition = content.put("edition", EditionDraft(
        parent=None, catalogue=content.put("catalogue", CATALOGUE), facts=(), accepted=(),
        questions=(), charter=Charter(), coverage=coverage, update_record=None,
    ))
    inbox = OfflineKnowledgeInbox(snapshots).admit({"prior_edition": edition}, inbox=inbox_dir)
    context = Context(
        task_id="test-task", revision_id="test-rev", coordination_id="test-coord", release=pin("release"),
        operation_id="test-admission", run_id="test-run", attempt_id="test-attempt", thread_id="test-thread",
        cutoff=now, learned_cutoff=now,
    )
    manifest = KnowledgeAdmission(
        kind="knowledge", context=context, rights=pin("rights"), policy=pin("policy"), rubric=pin("rubric"),
        prior_edition=edition, operator_inbox_ref=inbox["operator_inbox_ref"], operators=("test-issuer",), batches=(),
    )
    encoded = manifest.model_dump_json(by_alias=True).encode()
    admitted = sha256(encoded).hexdigest()
    (admissions / f"{admitted}.json").write_bytes(encoded)
    settings = tmp_path / "runtime.json"
    settings.write_text(json.dumps({
        "state_dir": state.name,
        "server": {"address": "temporal.example:7233", "namespace": "default", "task_queue": "spe-qualified-test",
                   "auth": "api_key", "api_key_ref": "SPE_UNUSED_TEST_IDENTITY"},  # pragma: allowlist secret - environment name
        "temporal_ui_base": "http://localhost:8233",
        "trust": {"audience": "test-audience", "registry": "issuers.json", "revocations": "revocations.json"},
        "models": {
            "providers": {"local": {"transport": "compatible", "model": "recorded", "endpoint_ref": "SPE_UNUSED_MODEL",
                                   "max_input_bytes": 1000, "max_input_tokens": 1000, "max_output_tokens": 100}},
            "roles": {"desk_analyst": {"primary": "local"}, "reviewer": {"primary": "local"}},
        },
        "budget": {"stage_tokens": 1000, "monthly_tokens": 1000},
        "admissions": [admitted],
    }))
    return settings, admitted


@pytest.mark.parametrize("missing,empty_file", [
    ("activity-journal.db", False), ("provider-ledger.db", False), ("provider-ledger.db", True),
])
def test_partial_cold_restore_refuses_to_recreate_missing_database(private_knowledge_config, missing, empty_file):
    settings, admitted = private_knowledge_config
    source = Runtime(settings)
    workflow = source.workflow_id(source.admissions[admitted])
    with closing(source.journal.connect()) as db, db:
        db.execute("INSERT INTO qualified_runs VALUES (?,?)", (workflow, digest([admitted, source.model_config_pin])))
    with closing(source.ledger.connect()) as db:
        db.execute("INSERT INTO provider_calls VALUES (?,?,?,?,?,NULL,NULL,NULL)",
                   (workflow, "pending", "2026-12", "sample", "tokens"))
    restore = source.state.with_name("restore")
    shutil.copytree(source.state, restore, ignore=shutil.ignore_patterns(missing))
    if empty_file:
        (restore / missing).touch()
    config = json.loads(settings.read_bytes())
    config["state_dir"] = restore.name
    restore_config = settings.with_name("restore.json")
    restore_config.write_text(json.dumps(config))

    with pytest.raises(ValueError, match="incomplete worker state"):
        Runtime(restore_config).check()
    if empty_file:
        assert (restore / missing).stat().st_size == 0
    else:
        assert not (restore / missing).exists()
    shutil.copy2(source.state / missing, restore / missing)
    recovered = Runtime(restore_config)
    recovered.check()
    with closing(recovered.ledger.connect()) as db:
        assert db.execute("SELECT id,usage,reply FROM provider_calls").fetchall() == [("pending", None, None)]
    with closing(recovered.journal.connect()) as db:
        assert db.execute("SELECT workflow FROM qualified_runs").fetchall() == [(workflow,)]


def test_invalid_runtime_settings_keep_values_out_of_cli_errors(private_knowledge_config):
    settings, _ = private_knowledge_config
    sample = "sample.invalid.value"
    config = json.loads(settings.read_bytes())
    config["server"]["api_key_ref"] = sample
    settings.write_text(json.dumps(config))
    result = subprocess.run(
        [sys.executable, "-m", "spe_runtime.v2.qualified_worker", "--config", str(settings), "check"],
        text=True, capture_output=True, timeout=15,
    )
    assert result.returncode != 0
    assert sample not in result.stderr + result.stdout
    assert "Invalid runtime configuration" in result.stderr


def test_invalid_trust_reload_keeps_values_out_of_activity_failures(private_knowledge_config):
    settings, admitted = private_knowledge_config
    runtime = Runtime(settings)
    sample = "sample.invalid.value"
    path = settings.parent / runtime.config.trust.revocations
    snapshot = json.loads(path.read_bytes())
    snapshot["issued"] = sample
    path.write_text(json.dumps(snapshot))
    admission = runtime.admissions[admitted]
    with pytest.raises(ValueError) as error:
        runtime.workload(admission, runtime.workflow_id(admission))
    failure = TemporalFailure()
    FailureConverter.default.to_failure(error.value, PayloadConverter.default, failure)
    assert sample.encode() not in failure.SerializeToString()
    assert "Invalid revocation snapshot" in failure.message


def test_packaged_qualification_and_single_writer_lease(private_knowledge_config):
    settings, admission = private_knowledge_config
    result = subprocess.run(
        [sys.executable, "-m", "spe_runtime.v2.qualified_worker", "--config", str(settings), "check"],
        text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "no connection made" in result.stdout
    runtime = Runtime(settings)
    runtime.check()
    assert runtime.admissions[admission].kind == "knowledge"
    with worker_lease(runtime.state), pytest.raises(RuntimeError, match="already writes"), worker_lease(runtime.state):
        pytest.fail("another worker got the state lease")
    manifest = runtime.state / "admissions" / f"{admission}.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="digest"):
        Runtime(settings)


@pytest.mark.skipif(not TEMPORAL.is_file(), reason="local Temporal CLI is not installed")
def test_qualified_worker_runs_admitted_inputs_and_writes_private_report(tmp_path, private_knowledge_config):
    from support import local_server
    settings, admitted = private_knowledge_config
    runtime = Runtime(settings)
    runtime.check()

    async def run():
        async with local_server(tmp_path) as env:
            worker = make_worker(env.client, runtime.config.server.task_queue, runtime.handler())
            async with worker:
                handle = await runtime.start(env.client, admitted)
                result = decode(await asyncio.wait_for(handle.result(), timeout=20))
                assert result["day_route"].value == "unavailable"
                report_dir = runtime.state / "reports" / digest(f"{handle.id}/{handle.result_run_id}")
                assert "No draft edition. Route: unavailable" in (report_dir / "report.md").read_text()
                assert "Temporal timeline" in (report_dir / "report.html").read_text()
                assert not runtime.adapter.enabled
                with closing(runtime.ledger.connect()) as db:
                    assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (0,)

            # A worker query cannot confirm a closed local stage once the runner exits.
            # History remains readable and must not turn an unsigned result into approval.
            from temporalio.service import RPCError, RPCStatusCode

            from spe_runtime.v2.native_workflow import SPEWorkflow
            from spe_runtime.v2.review_form import confirm_result
            with pytest.raises(RPCError) as failed_query:
                await handle.query(SPEWorkflow.state, rpc_timeout=timedelta(milliseconds=300))
            assert failed_query.value.status in (RPCStatusCode.CANCELLED, RPCStatusCode.DEADLINE_EXCEEDED)
            with pytest.raises(ValueError, match="did not accept"):
                await confirm_result(handle, "knowledge", "absent-receipt", pin("unapproved"))

    asyncio.run(run())


def test_budget_transition_preserves_both_retained_stages_and_holds(private_knowledge_config, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from temporalio.exceptions import ApplicationError
    from test_providers import REQUEST, RecordedMeterAdapter

    from spe_runtime.v2 import capability_recovery
    from spe_runtime.v2.edition_budget import token_status, transition
    from spe_runtime.v2.execution import ActivityContext
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_inputs import knowledge_context, opportunity
    from spe_runtime.v2.model_port import AdapterNotConfigured, CostGateClosed
    from spe_runtime.v2.native_state import encode
    from spe_runtime.v2.native_workflow import StepInput
    from spe_runtime.v2.provider_ledger import ProviderLedger
    from spe_runtime.v2.provider_routing import ModelRouting
    from spe_runtime.v2.qualified_worker import edition_workflows

    settings, first = private_knowledge_config
    config = json.loads(settings.read_bytes())
    fixture = Runtime(settings)
    cycle = "fixture-shared-budget"
    now = datetime(2025, 4, 30, tzinfo=UTC)
    current = {"cycle": cycle, "started": now.isoformat()}
    context = knowledge_context(cycle, now)
    knowledge = fixture.admissions[first].model_copy(update={"cycle_id": cycle, "context": context})
    parent = knowledge.prior_edition
    decision = SimpleNamespace(artifact=SimpleNamespace(pin=parent, review=pin("review")),
                               decision=FinalReviewOutcome.APPROVE, approved_digest=parent.sha256)
    second = opportunity(fixture.content, knowledge, {"edition_decision": decision}, {})
    stages = [admit(settings.parent, config, current, item) for item in (knowledge, second)]
    adapter = RecordedMeterAdapter()
    config.update(admissions=stages, models={**adapter.routing.model_dump(mode="json"), "shared_provider": "codex"})
    config["models"]["roles"]["capability_scout"] = {"primary": "codex"}
    adapter.routing = ModelRouting.model_validate_json(json.dumps(config["models"]))
    settings.write_text(json.dumps(config))
    old = Runtime(settings, adapter=adapter)
    old.ledger.clock = lambda: now
    # Persist qualified_runs using the supported stage start. Only the final network send is a fixture.
    client = SimpleNamespace(start_workflow=AsyncMock())
    for key in stages:
        asyncio.run(old.start(client, key))
    assert client.start_workflow.await_count == 2
    with closing(old.journal.connect()) as db:
        original = db.execute("SELECT * FROM qualified_runs ORDER BY workflow").fetchall()
    discovery = old.budget_port(knowledge)
    scout = old.budget_port(second)
    ident = digest("fixture-discovery") + ":choose_discovery_searches"
    question = {"task": "choose_discovery_searches"}
    def offline_loss(*args):
        raise AdapterNotConfigured("lost fixture reply")
    with monkeypatch.context() as m:
        m.setattr(adapter, "invoke_route", offline_loss)
        with pytest.raises(AdapterNotConfigured):
            discovery.call("desk_analyst", question, call_id=ident)
    with closing(old.ledger.connect()) as db:
        fingerprint, month = db.execute("SELECT fingerprint,month FROM provider_calls").fetchone()
    old.ledger.authorize_research_replacement(discovery.scope, ident, fingerprint, month, 272)
    discovery.call("desk_analyst", question, call_id=ident)
    with monkeypatch.context() as m:
        m.setattr(adapter, "invoke_route", offline_loss)
        with pytest.raises(AdapterNotConfigured):
            scout.call("reviewer", REQUEST, call_id="uncertain-scout")
    with closing(old.ledger.connect()) as db:
        debits = db.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall()

    proposed = settings.with_name("proposed.json")
    budget = {"stage_tokens": 1200, "monthly_tokens": 2400, "edition_tokens": 1200}
    proposed.write_text(json.dumps({**config, "budget": budget}))
    target = Runtime(proposed, adapter=adapter)
    request = StepInput(stages[1], "opportunity", "test", {}, None)
    runtime = ActivityContext(second.context, target.workflow_id(second), "fixture-run", "fixture-step")
    with pytest.raises(ApplicationError, match="settings changed"):
        target.bound_admission(request, runtime)
    changed = settings.with_name("changed.json")
    changed.write_text(json.dumps({**config, "budget": budget, "live_models": True}))
    with pytest.raises(ValueError, match="only token budget"):
        transition(settings, changed, cycle)
    for _ in range(2):
        assert transition(settings, proposed, cycle)["enrolled_stages"] == 2
    restored = Runtime(proposed, adapter=adapter)
    assert restored.bound_admission(request, runtime) == second
    with pytest.raises(ApplicationError, match="settings changed"):
        old.bound_admission(request, runtime)
    # A later stage has no original qualified_runs row. It still shares this edition's policy.
    from spe_runtime.v2.qualified_worker import verify_edition_budget
    future = second.context.model_copy(update={"operation_id": cycle + "-plan"})
    with closing(restored.journal.connect()) as db:
        verify_edition_budget(db, restored.config, future, cycle, enroll=True)
        with pytest.raises(ValueError, match="policy"):
            verify_edition_budget(db, old.config, future, cycle, enroll=True)
    changed.write_text(json.dumps({**config, "budget": budget, "trust": {**config["trust"], "audience": "other"}}))
    with pytest.raises(ValueError, match="policy"):
        token_status(changed, cycle, now=now)
    asyncio.run(restored.start(client, stages[1]))
    with pytest.raises(CostGateClosed, match="unresolved"):
        restored.budget_port(second).call("reviewer", REQUEST, call_id="unauthorized-new-call")
    # Drive the captured step through Runtime.workload and its real, edition-bound ledger.
    step = StepInput(stages[1], "opportunity", "capability_scout", encode(second.state()), encode(second.context))
    scope = restored.workflow_id(second)
    ident = "s13a:" + digest([second.context.run_id, "capability_scout", "opportunity", 1])
    fingerprint = digest("unapproved replacement")
    observed = []
    real_call = ProviderLedger.call

    def trace_call(ledger, actual_scope, role, request, **kwargs):
        observed.append((ledger.edition_scopes, actual_scope, role, kwargs))
        return real_call(ledger, actual_scope, role, request, **kwargs)

    # This fixture starts after signed parent resolution. The ledger must still refuse a missing grant.
    with monkeypatch.context() as m:
        m.setattr(capability_recovery, "capability_admission", lambda *args: second)
        m.setattr(ProviderLedger, "call", trace_call)
        with pytest.raises(ValueError, match="No confirmed replacement reply"):
            capability_recovery.prepare(restored, step, scope=scope, native_run="closed-fixture",
                                        activity_id="14", admission_pin=stages[1], call_id=ident, fingerprint=fingerprint)
    scopes = edition_workflows(restored.config.server.namespace, second.context, cycle)
    assert observed == [(tuple(scopes.values()), scope, "capability_scout",
                         {"call_id": ident, "slot": "primary", "require_replacement": fingerprint})]
    counts = token_status(proposed, cycle, now=now)
    assert counts["edition"] == {"cap": 1200, "measured": 104, "held": 544, "held_calls": 2, "unquantified_calls": 0, "remaining": 552}
    assert counts["month"] == {**counts["edition"], "cap": 2400, "remaining": 1752}
    assert token_status(proposed, cycle, now=now + timedelta(days=1))["month"]["held"] == 0
    with closing(restored.journal.connect()) as db, closing(restored.ledger.connect()) as ledger:
        assert db.execute("SELECT * FROM qualified_runs ORDER BY workflow").fetchall() == original
        assert ledger.execute("SELECT * FROM provider_calls ORDER BY rowid").fetchall() == debits
        assert ledger.execute("SELECT count(*) FROM research_replacements").fetchone() == (1,)
