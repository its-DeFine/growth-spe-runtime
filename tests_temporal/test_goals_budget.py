"""Owner-facing charter and treasury paths with the existing disposable signing identity."""

import json
import subprocess
from pathlib import Path

from test_factbook_form import book, seal  # noqa: F401
from test_qualified_worker import authority, private_knowledge_config  # noqa: F401

from spe_runtime.v2.knowledge_edition import EditionDraft, EditionSealNode
from spe_runtime.v2.operator_intake import CHARTER_SLOTS
from spe_runtime.v2.qualified_worker import edition_content
from spe_runtime.v2.truth_cli import main

ROOT = Path(__file__).resolve().parents[1]


def configure_truth(book, config):
    settings = json.loads(config.read_bytes())
    settings["truth"] = {"inbox": str(book.inbox), "operator": book.operator,
                         "key_id": book.key_id, "sign_with": book.command}
    config.write_text(json.dumps(settings))
    return config.parent / settings["state_dir"]


def test_seed_signed_charter_closes_next_edition_questions(book, private_knowledge_config):
    config, _ = private_knowledge_config
    state = configure_truth(book, config)
    charter = json.loads((ROOT / "deploy/local-live/charter.example.json").read_bytes())
    content = edition_content(state)
    empty = EditionSealNode(content, book.admission.rights, lambda _: ())(
        {"prior_edition": book.admission.prior_edition}, context=book.admission.context
    )["artifact"].pin
    previous = content.get(empty, EditionDraft)
    assert {q.slot for q in previous.questions if q.status == "open"} >= set(CHARTER_SLOTS)
    subprocess.run([ROOT / "scripts/seed_charter.sh", "--config", config], check=True)
    _, edition = seal(book, state, book.inbox, empty)
    assert edition.charter.model_dump(mode="json") == charter
    assert {q.slot for q in edition.questions if q.status == "closed"} >= set(CHARTER_SLOTS)


def test_new_goal_id_works_before_next_edition(book, private_knowledge_config, capsys):
    import pytest

    config, _ = private_knowledge_config
    configure_truth(book, config)
    args = ["--config", str(config)]
    main([*args, "goal", "add", "Fund a builder trial", "--measure", "Count paid jobs"])
    key = capsys.readouterr().out.strip()
    assert key.startswith("G-")
    assert main([*args, "priority", key]) == 0
    with pytest.raises(SystemExit):
        main([*args, "priority", "unknown-goal"])


def configure_first_cycle(tmp_path, authority):
    """The same public CLI and private setup used by the full local cycle fixture."""
    import sys
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    _, signer, _ = authority
    key = tmp_path / "fixture-key"
    key.write_bytes(signer.private_bytes_raw())
    public = tmp_path / "fixture-public.pem"
    public.write_bytes(signer.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    # Refuse the other domain to catch an accidental review/intake signer swap.
    for domain in ("operator", "review"):
        command = tmp_path / f"sign-{domain}"
        command.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
message = sys.stdin.buffer.read()
if not message.startswith(b'spe.{domain}.envelope.v1' + bytes([0])):
    raise SystemExit(2)
key = Ed25519PrivateKey.from_private_bytes(Path({str(key)!r}).read_bytes())
sys.stdout.buffer.write(key.sign(message))
""")
        command.chmod(0o700)
    root = tmp_path / "external-runtime"
    setup = subprocess.run([sys.executable, ROOT / "scripts/setup_external_trust.py", "--runtime-dir", root,
                            "--public-key", public, "--sign-operator", tmp_path / "sign-operator",
                            "--sign-review", tmp_path / "sign-review", "--issuer", "test-issuer",
                            "--key-id", "test-public-key"], check=True, capture_output=True, text=True)
    assert str(root / "runtime.json") in setup.stdout
    return root / "runtime.json"


def first_cycle_inputs(template, until, *, with_offer=True):
    import sys

    def submit(*args):
        process = subprocess.run([sys.executable, "-m", "spe_runtime.v2.truth_cli", "--config", template, *args],
                                 capture_output=True, text=True, timeout=15)
        assert process.returncode == 0, process.stderr
        return process.stdout.strip()

    assert submit("goal", "add", "Check one release", "--measure", "count", "--id", "verify") == "verify"
    budget = submit("budget", "set", "0", "--until", until)
    offer = ["--available-owner", "test-issuer", "--total-usd", "0"] if with_offer else []
    truth = submit("add", "test-issuer is available to check one release. The total cost of that check is USD 0.", "--view", "world", "--expires", "7d", *offer)
    return budget, truth


def test_first_cycle_accepts_signed_inputs_before_any_workflow(tmp_path, authority):
    from datetime import timedelta

    template = configure_first_cycle(tmp_path, authority)
    budget, truth = first_cycle_inputs(template, (authority[0] + timedelta(days=2)).isoformat())
    assert budget != truth and budget.endswith("#0") and truth.endswith("#0")
    records = [json.loads(path.read_bytes()) for path in (template.parent / "operator-inbox").glob("*.json")]
    assert len(records) == 3 and all(row["operator"] == "test-issuer" and row["mark"]["signature"] for row in records)
    assert not (template.parent / "state/current.json").exists()
