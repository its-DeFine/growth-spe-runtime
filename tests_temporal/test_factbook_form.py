"""Offline checks for the form, using an ephemeral test identity and the real reader."""

import json
import re
import select
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import unescape
from http.client import HTTPConnection
from urllib.parse import urlencode, urlsplit

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401 - shared fixtures

from spe_runtime.v2.factbook_intake import FactBookForm, FormError, LocalSigner
from spe_runtime.v2.knowledge_admission import OfflineKnowledgeInbox
from spe_runtime.v2.knowledge_edition import CATALOGUE, EditionDraft, EditionSealNode
from spe_runtime.v2.knowledge_intake import OperatorIntakeNode
from spe_runtime.v2.operator_intake import (
    Charter,
    CharterGoal,
    Fact,
    Intake,
    OperatorRegistry,
    OperatorStatement,
    make_statement,
    statement_digest,
    write_statement,
)
from spe_runtime.v2.qualified_worker import edition_content

TEST_SIGN = """
import sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
key = Ed25519PrivateKey.from_private_bytes(Path(sys.argv[1]).read_bytes())
sys.stdout.buffer.write(key.sign(sys.stdin.buffer.read()))
"""


@pytest.fixture
def book(tmp_path, authority, private_knowledge_config):  # noqa: F811 - imported pytest fixtures
    config, admission = private_knowledge_config
    test_key = tmp_path / "ephemeral-test-key"
    test_key.write_bytes(authority[1].private_bytes_raw())
    return FactBookForm.open(
        config, admission, tmp_path / "form-inbox", "test-issuer", "test-public-key",
        (sys.executable, "-c", TEST_SIGN, str(test_key)),
    )


def entry(**updates):
    return {
        "view": "world", "kind": "fact", "slot": "world.technology.video", "freshness": "30",
        "statement": "The reference encoder now supports AV1.", "source": "Offline release note", **updates,
    }


@pytest.mark.parametrize(("view", "slot", "days", "value"), [
    ("world", "world.technology.video", 30, ""),
    ("livepeer", "livepeer.network.demand", 3, ""),
    ("spe", "spe.budget.approved", 7, "1200"),
])
def test_checked_record_preserves_form_fields_without_writing(book, view, slot, days, value):
    data = entry(view=view, slot=slot, freshness=str(days), value=value)
    record = book.preview(data, datetime.now(UTC))
    assert record.kind == "fact" and record.channel == "local_endpoint"
    assert record.mark.kind == "signed" and record.mark.statement_digest == statement_digest(record)
    assert record.text == f"{data['statement']}\n\nSource: Offline release note\nFreshness: {days} days"
    claim, = record.claims
    assert (claim.model, claim.slot, claim.value) == (view, slot, value or data["statement"])
    assert not list(book.inbox.iterdir())


@pytest.mark.parametrize(("changes", "message"), [
    ({"statement": "  "}, "statement and its source"),
    ({"source": ""}, "statement and its source"),
    ({"source": "token=" + "x" * 8}, "credential-like"),
    ({"slot": "world.markets.price", "value": "a lot"}, "field's type"),
    ({"slot": "livepeer.network.protocol_version", "view": "livepeer"}, "Select a fact-book field"),
    ({"slot": "made.up"}, "Select a fact-book field"),
    ({"view": "livepeer"}, "selected view"),
    ({"freshness": "365"}, "freshness class"),
    ({"kind": "correction"}, "current fact"),
    ({"kind": "correction", "target": "absent"}, "current fact"),
    ({"kind": "priority", "view": "spe", "rank:absent": "1"}, "Rank at least one goal"),
    ({"kind": "plan_decision"}, "Select a fact, correction or priority"),
])
def test_invalid_input_refused_before_signing_or_writing(book, changes, message):
    book = replace(book, command=("unavailable-test-signer",))
    with pytest.raises(FormError, match=message):
        book.preview(entry(**changes), datetime.now(UTC))
    assert not list(book.inbox.iterdir())


def test_correction_uses_original_slot_and_priority_uses_existing_goals(book):
    now = datetime.now(UTC)
    target = Fact(fact_id="old", model="livepeer", slot="livepeer.network.demand", as_of=now,
                  value="Older demand", provenance="sourced", source_pin="1" * 64)
    goals = tuple(CharterGoal(id=x, words=x, success_measure="monthly count") for x in ("a", "b"))
    book = replace(book, facts={"old": target}, charter=Charter(goals=goals))
    correction = entry(view="livepeer", kind="correction", target="old", freshness="3")
    claim, = book.preview(correction, now).claims
    assert claim.supersedes == "old" and claim.slot == target.slot
    with pytest.raises(FormError, match="selected view"):
        book.preview({**correction, "view": "world"}, now)
    priority = entry(kind="priority", view="spe", freshness="7", **{"rank:a": "2", "rank:b": "1"})
    record = book.preview(priority, now)
    assert record.kind == "goal_or_limit"
    assert record.claims[0].slot == "spe.charter.priority" and record.claims[0].value == ["b", "a"]
    with pytest.raises(FormError, match="different number"):
        book.preview({**priority, "rank:b": "2"}, now)


def test_no_inbox_write_with_bad_signature_changed_body_expiry_or_revocation(book):
    now = datetime.now(UTC)
    for command, message in (
        (("unavailable-test-signer",), "signer failed"),
        ((sys.executable, "-c", "print('wrong')"), "raw Ed25519 signature"),
        ((sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(64))"), "signature_invalid"),
    ):
        with pytest.raises(FormError, match=message):
            replace(book, command=command).preview(entry(), now)
    record = book.preview(entry(), now)
    with pytest.raises(FormError, match="subject_mismatch"):
        book.submit(record.model_copy(update={"text": "different"}), now)
    with pytest.raises(FormError, match="receipt_expired"):
        book.submit(record, record.mark.expires + timedelta(seconds=1))
    snapshot_path = book.config_root / book.trust.revocations
    snapshot = json.loads(snapshot_path.read_bytes())
    snapshot["receipts"] = [record.mark.receipt_id]
    snapshot_path.write_text(json.dumps(snapshot))
    with pytest.raises(FormError, match="actor_revoked"):
        book.submit(record, now)
    assert not list(book.inbox.iterdir())


def test_documented_openssl_signer(book, authority, tmp_path):  # noqa: F811
    openssl = shutil.which("openssl")
    version = subprocess.check_output([openssl, "version"], text=True).split() if openssl else []
    if not version or version[0] != "OpenSSL":
        pytest.skip("the optional OpenSSL signer is unavailable")
    if int(version[1].split(".")[0]) < 3:
        pytest.skip("the documented signer needs OpenSSL 3 or later")
    test_key = tmp_path / "ephemeral-openssl-test.pem"
    test_key.write_bytes(authority[1].private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    command = (openssl, "pkeyutl", "-sign", "-rawin", "-in", "/dev/stdin", "-inkey", str(test_key))
    record = replace(book, command=command).preview(entry(), datetime.now(UTC))
    assert record.mark.alg == "Ed25519" and record.mark.kind == "signed"


@contextmanager
def running_form(config, admission_id, book):
    args = [sys.executable, "-m", "spe_runtime.v2.factbook_form", "--config", str(config),
            "--admission", admission_id, "--inbox", str(book.inbox), "--operator", book.operator,
            "--key-id", book.key_id, "--sign-with", *book.command]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
    try:
        assert select.select([process.stdout], [], [], 12)[0], "form did not start"
        url = urlsplit(process.stdout.readline().strip())
        assert url.hostname == "127.0.0.1" and url.port
        origin = f"http://{url.netloc}"

        def request(route, data=None, **headers):
            conn = HTTPConnection(url.hostname, url.port, timeout=5)
            try:
                if data is None:
                    conn.request("GET", url.path + route, headers=headers)
                else:
                    conn.request("POST", url.path + route, urlencode(data), {
                        "Origin": origin, "Content-Type": "application/x-www-form-urlencoded", **headers,
                    })
                response = conn.getresponse()
                # A browser hides its Origin on a form POST with a no-referrer policy.
                assert response.getheader("Referrer-Policy") == "strict-origin"
                return response.status, response.read().decode()
            finally:
                conn.close()

        yield request
    finally:
        process.terminate()
        process.wait(timeout=5)
        process.stdout.close()


def seal(book, state_dir, inbox, parent, sources=()):
    content = edition_content(state_dir)
    snapshots = OfflineKnowledgeInbox(state_dir / "inbox-snapshots")
    state = snapshots.admit({"prior_edition": parent}, inbox=inbox)
    now = datetime.now(UTC)
    context = book.admission.context.model_copy(update={"cutoff": now, "learned_cutoff": now})
    node = OperatorIntakeNode(snapshots.resolve, content.accept, OperatorRegistry(operators=(book.operator,)),
                              book.verifier(), CATALOGUE.slots)
    checked = node(state, context=context, model_port=None)
    assert checked["statements"] and all(row.read_back_ref for row in checked["statements"])
    result = EditionSealNode(content, book.admission.rights, lambda _: sources)({**state, **checked}, context=context)
    pin = result["artifact"].pin
    return pin, content.get(pin, EditionDraft)


def test_form_to_temporary_fact_book_edition(tmp_path, book, private_knowledge_config):  # noqa: F811
    config, _ = private_knowledge_config
    settings = json.loads(config.read_bytes())
    state = tmp_path / settings["state_dir"]
    content = edition_content(state)
    now = datetime.now(UTC)
    # Create the previous edition with one checked charter goal and one sourced fact to correct.
    goal = {"id": "paid-video", "words": "Grow paid video demand", "success_measure": "Monthly paid minutes"}
    statement = make_statement(
        {"statement_id": "seed-goal", "operator": book.operator, "kind": "goal_or_limit", "text": goal["words"],
         "claims": [{"model": "spe", "slot": "spe.charter.goal", "value": goal, "as_of": now.isoformat()}]},
        channel="local_command", said_at=now, signer=LocalSigner(book.command, book.key_id, book.verifier()),
    )
    write_statement(tmp_path / "seed-inbox", statement)
    old = Fact(fact_id="demand-before", model="livepeer", slot="livepeer.network.demand", value="Little demand",
               as_of=now, provenance="sourced", source_pin="1" * 64)
    parent, before = seal(book, state, tmp_path / "seed-inbox", book.admission.prior_edition, (old,))
    admission = book.admission.model_copy(update={"prior_edition": parent})
    raw = admission.model_dump_json().encode()
    ref = sha256(raw).hexdigest()
    (state / "admissions" / f"{ref}.json").write_bytes(raw)
    config.write_text(json.dumps({**settings, "admissions": [ref]}))
    entries = [
        entry(statement="Encoder <AV1> & audio", source="https://source.example/release"),
        entry(view="livepeer", kind="correction", statement="Demand increased.", target=old.fact_id, freshness="3"),
        entry(view="spe", kind="priority", statement="Rank paid video first.", freshness="7", **{"rank:paid-video": "1"}),
    ]
    records = []
    with running_form(config, ref, book) as request:
        assert "Add to the fact book" in request("")[1]
        assert request("", Host="other.example")[0] == 404
        assert request("preview", entries[0], Origin="null")[0] == 403
        assert request("preview", entries[0], Origin="https://other.example")[0] == 403
        assert request("submit", {"preview": "missing"})[0] == 400
        for index, data in enumerate(entries):
            status, form = request("compose?" + urlencode({"view": data["view"], "kind": data["kind"]}))
            assert status == 200 and all(f'name="{name}"' in form for name in ("statement", "source", "freshness"))
            status, preview = request("preview", data)
            assert status == 200 and "<AV1>" not in preview
            shown = unescape(re.search(r"<pre>(.*?)</pre>", preview, re.DOTALL)[1])
            record = OperatorStatement.model_validate_json(shown)
            records.append(record)
            assert len(list(book.inbox.iterdir())) == index
            confirmation = {"preview": record.statement_id}
            assert request("submit", {**confirmation, "statement": "changed"})[0] == 400
            if index:
                assert request("submit", {"preview": records[index - 1].statement_id})[0] == 400
            assert "Saved to the inbox" in request("submit", confirmation)[1]
            assert "Already in the inbox" in request("submit", confirmation)[1]
            assert shown.encode() in [f.read_bytes() for f in book.inbox.iterdir()]
        assert len(list(book.inbox.iterdir())) == 3

    _, after = seal(book, state, book.inbox, parent)
    facts = {fact.fact_id: fact for fact in (content.get(pin, Fact) for pin in after.facts)}
    assert facts[old.fact_id].status == "retracted"
    for record in records:
        fact = facts[f"{record.statement_id}#0"]
        assert fact.provenance == "operator_stated" and fact.status == "supported"
        assert fact.value == record.claims[0].value
    accepted = [content.get(pin, Intake).statement for pin in after.accepted]
    assert all(record in accepted for record in records)
    assert after.parent == parent and after.charter.priority == (goal["id"],)
    assert content.get(parent, EditionDraft) == before
    assert old in [content.get(pin, Fact) for pin in before.facts]
