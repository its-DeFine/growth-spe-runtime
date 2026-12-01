"""Manage signed owner truths, proposed facts and run evaluations."""

import argparse
import json
import os
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .factbook_intake import FactBookForm
from .knowledge_edition import EditionDraft
from .native_worker import ActivityJournal
from .operator_intake import Fact, OperatorStatement, StatementInbox, is_truth, truth_is_current
from .qualified_worker import KnowledgeAdmission, edition_content, load_admission, private_dir
from .runtime_config import RuntimeConfig
from .truth_loop import TruthLoop, scope_of


def target_view(book, state, loop, scope, key, now):
    content = edition_content(state)
    edition = content.get(book.admission.prior_edition, EditionDraft)
    for pin in edition.facts:
        fact = content.get(pin, Fact)
        if fact.fact_id == key and is_truth(fact):
            if not truth_is_current(fact, now):
                raise ValueError("This truth is already inactive.")
            return fact.model
    with closing(loop.journal.connect()) as db:
        approvals = [OperatorStatement.model_validate_json(raw) for raw in loop.approved(db, scope)]
    for record in (*approvals, *(row.statement for row in StatementInbox(book.inbox).raw_entries() if row.statement)):
        for index, claim in enumerate(record.claims):
            if f"{record.statement_id}#{index}" == key and is_truth(claim) and not claim.supersedes:
                return claim.model
    raise ValueError("Unknown truth ID in the selected edition and inbox.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="spe-truth", description=__doc__)
    parser.add_argument("--config", type=Path, default=os.getenv("SPE_TRUTH_CONFIG", "runtime.json"))
    parser.add_argument("--admission", default=os.getenv("SPE_TRUTH_ADMISSION"),
                        help="Knowledge admission digest when several are configured")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Sign an owner fact for the next edition")
    add.add_argument("statement")
    add.add_argument("--view", required=True, choices=["world", "livepeer", "spe"])
    add.add_argument("--source", default="")
    add.add_argument("--expires", default="", metavar="7d")
    sub.add_parser("retract").add_argument("id")
    sub.add_parser("proposals", help="List pending agent proposals as JSON")
    sub.add_parser("approve").add_argument("id")
    reject = sub.add_parser("reject")
    reject.add_argument("id")
    reject.add_argument("--reason")
    evaluations = sub.add_parser("eval").add_subparsers(dest="action", required=True)
    evaluations.add_parser("show").add_argument("run")
    rating = evaluations.add_parser("set")
    rating.add_argument("run")
    rating.add_argument("--score", required=True, type=float)
    rating.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    try:
        config = RuntimeConfig.model_validate_json(args.config.read_bytes())
        root = args.config.resolve().parent
        state = private_dir(root / config.state_dir)
        loop = TruthLoop(ActivityJournal(state / "activity-journal.db"))
        if args.command == "eval":
            record = loop.evaluation(args.run, score=getattr(args, "score", None), note=getattr(args, "note", None))
            print(json.dumps(record, indent=2, ensure_ascii=False))
            return 0

        settings = config.truth
        if settings is None:
            raise ValueError("Configure the truth inbox and operator signer in the runtime config.")
        candidates = [(pin, manifest) for pin in config.admissions if not args.admission or pin == args.admission
                      if isinstance(manifest := load_admission(state, pin), KnowledgeAdmission)
                      and settings.operator in manifest.operators]
        if len(candidates) != 1:
            raise ValueError("Choose one configured Knowledge admission with --admission.")
        pin, manifest = candidates[0]
        scope = scope_of(config.server.namespace, manifest.context)
        if args.command == "proposals":
            print(json.dumps(loop.proposals(scope), indent=2, ensure_ascii=False))
        elif args.command == "reject":
            print(loop.decide(scope, args.id, "rejected", reason=args.reason))
        else:
            book = FactBookForm.open(args.config, pin, root / settings.inbox, settings.operator,
                                     settings.key_id, settings.sign_with)
            now = datetime.now(UTC)
            if args.command == "approve":
                print(loop.decide(scope, args.id, "approved", book=book))
            else:
                if args.command == "retract":
                    target = args.id if "#" in args.id else args.id + "#0"
                    fields = {"kind": "retract", "target": target, "statement": f"Retract {target}.",
                              "view": target_view(book, state, loop, scope, target, now)}
                else:
                    fields = {"kind": "truth", "view": args.view, "statement": args.statement,
                              "source": args.source, "expires": args.expires}
                record = book.preview(fields, now, channel="local_command")
                book.submit(record, datetime.now(UTC))
                print(target if args.command == "retract" else record.statement_id + "#0")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"spe-truth: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
