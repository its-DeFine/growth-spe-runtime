"""Hand one private notebook premise to the configured foreground operator signer."""

import argparse
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from ..contracts import digest
from .factbook_intake import FactBookForm, FormError
from .native_worker import ActivityJournal
from .operator_intake import OperatorStatement, StatementInbox, binding_of
from .receipt_verifier import OPERATOR_ROLE
from .research_notebook import Notebook
from .runtime_config import RuntimeConfig
from .truth_cli import operator_admission
from .truth_loop import TruthLoop, scope_of


def submit_note(notebook, note_id, book, *, expires="", confirm):
    # The destination is bound by the signed statement ID. Retries must use the same native inbox.
    identity = digest(["private-notebook-premise", str(book.inbox.resolve()), note_id])
    key = identity + "#0"
    with notebook.signing_note(note_id) as (note, prepare, link_receipt):
        if linked := note.get("receipt_key"):
            if linked != key:
                raise ValueError("This note was submitted to a different operator inbox.")
            return key

        now = datetime.now(UTC)
        prepared = note.get("prepared_statement")
        if prepared:
            # Recheck the saved note against its signed body before any native inbox or journal write.
            prepare(prepared)
        record = OperatorStatement.model_validate_json(prepared) if prepared else None
        if record and (record.statement_id != identity or record.operator != book.operator):
            raise ValueError("Resume this signed note in its original operator runtime.")
        existing = StatementInbox(book.inbox).get(identity)
        if existing is not None and existing != record:
            raise ValueError("The native inbox contains a different record under this statement ID.")

        if record:
            loop = TruthLoop(ActivityJournal(book.journal_path))
            checked = loop.submission_time(binding_of(record), record.mark, book.admission.policy)
            if existing is not None and checked is not None:
                # The native submission committed; only the notebook link was interrupted.
                book.check(record, replace(book.verifier(), submission_time=loop.submission_time), now)
                link_receipt(key)
                return key
            if record.mark.expires <= now:
                if existing is not None:
                    raise ValueError("The inbox contains this expired record without a verified submission time. "
                                     "Check its native intake history before making a replacement.")
                # Verify the prepared signature and policy before letting the owner renew that exact body.
                book.check(record, book.verifier(), record.mark.issued)
                draft = record.model_dump(mode="json", include={"statement_id", "operator", "kind", "text", "claims"})
                record = None
        else:
            view = "world" if note["scope"] == "market" else note["scope"]
            draft = book.draft({"view": view, "kind": "truth", "statement": note["text"],
                                "source": "Owner's private notebook", "expires": expires}, now)
            draft["statement_id"] = identity
            draft["claims"][0]["value"]["basis"] = "owner_premise"

        if record is None:
            claim = draft["claims"][0]
            confirm({"Owner premise": draft["text"], "View": claim["model"], "Operator": book.operator,
                     "Audience": book.trust.audience, "Key": book.key_id, "Inbox": str(book.inbox),
                     "Expires": claim["value"].get("expires_at", "no expiry")})
            record = book.sign_draft(draft, datetime.now(UTC), channel="local_command")
            prepare(record.model_dump_json(by_alias=True))
        book.submit(record, datetime.now(UTC))
        link_receipt(key)
        return key


def confirm_premise(summary):
    for label, value in summary.items():
        # Escape terminal controls, including Unicode text-direction overrides.
        print(f"{label}: {json.dumps(value, ensure_ascii=True)}", file=sys.stderr)
    print("Type sign to submit these exact words as your research premise: ", end="", file=sys.stderr, flush=True)
    if input() != "sign":
        raise ValueError("Cancelled. No premise signed.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("note_id")
    parser.add_argument("--notebook-config", type=Path, help="Configuration for the notebook shown in the review")
    parser.add_argument("--config", type=Path, help="Enrolled operator runtime (defaults to SPE_RUNTIME_CONFIG)")
    parser.add_argument("--expires", default="", metavar="7d", help="Optional lifetime of a new premise")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if (not sys.stdin.isatty() or not sys.stderr.isatty()
                or os.ttyname(sys.stdin.fileno()) != os.ttyname(sys.stderr.fileno())
                or os.tcgetpgrp(sys.stdin.fileno()) != os.getpgrp()):
            raise ValueError("Run this command in your trusted foreground terminal.")
        dest = args.config or Path(os.environ.get("SPE_RUNTIME_CONFIG")
                                   or args.notebook_config or "deploy/local-live/runtime.json")
        source = (args.notebook_config or dest).resolve()
        source_config = RuntimeConfig.model_validate_json(source.read_bytes())
        dest = dest.resolve()
        config = RuntimeConfig.model_validate_json(dest.read_bytes())
        if dest.name == "runtime.json" and not config.admissions and dest.with_name("active.json").is_file():
            dest = dest.with_name("active.json")
            config = RuntimeConfig.model_validate_json(dest.read_bytes())
        settings = config.truth
        if (not settings or not source_config.truth or settings.operator != source_config.truth.operator
                or config.trust.audience != source_config.trust.audience
                or config.server.namespace != source_config.server.namespace):
            raise ValueError("The notebook and operator runtime must have the same operator, audience and namespace.")
        try:
            config.trust.verifier(dest.parent, None, role=OPERATOR_ROLE)
        except (ValueError, OSError):
            raise FormError("No current enrolled operator is available here. Your note remains private. "
                            "Select your enrolled runtime with SPE_RUNTIME_CONFIG or --config.") from None
        manifest = operator_admission(config, dest.parent / config.state_dir, before_first=True, collect_only=True)
        notebook = Notebook(source.parent / source_config.state_dir, scope_of(config.server.namespace, manifest.context))
        book = FactBookForm.from_admission(dest.parent, config, manifest, dest.parent / settings.inbox,
                                           settings.operator, settings.key_id, settings.sign_with)
        print(submit_note(notebook, args.note_id, book, expires=args.expires, confirm=confirm_premise))
    except EOFError:
        parser.exit(2, "No confirmation received. No premise signed.\n")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"sign-note: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
