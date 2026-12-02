"""Manage signed owner truths, proposed facts and run evaluations."""

import argparse
import json
import os
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from .factbook_intake import FactBookForm
from .knowledge_edition import EditionDraft
from .live_inputs import knowledge
from .native_worker import ActivityJournal
from .operator_intake import Fact, OperatorStatement, StatementInbox, binding_of, is_truth, truth_is_current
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


def submit_charter(book, args, now):
    if args.command == "priority":
        ordered = args.goal_ids
        if len(set(ordered)) != len(ordered):
            raise ValueError("Each goal can appear only once in a priority list.")
        known = {goal.id for goal in book.charter.goals}
        loop = TruthLoop(ActivityJournal(book.journal_path))
        for row in StatementInbox(book.inbox).raw_entries():
            record = row.statement
            if record and record.operator == book.operator and record.kind == "goal_or_limit":
                for claim in record.claims:
                    if claim.slot == "spe.charter.goal" and loop.submission_time(
                        binding_of(record), record.mark, book.admission.policy
                    ):
                        known.add(claim.value["id"])
        if missing := set(ordered) - known:
            raise ValueError("Unknown goal IDs: " + ", ".join(sorted(missing)))
        slot, value, words = "spe.charter.priority", ordered, "Priority order: " + ", ".join(ordered)
    else:
        goal = args.command == "goal"
        item_id = args.id or ("G-" if goal else "R-") + uuid4().hex[:12]
        words = args.statement.strip()
        slot = "spe.charter.goal" if goal else "spe.charter.red_line"
        value = {"id": item_id, "words": words,
                 ("success_measure" if goal else "check"): (args.measure if goal else args.check).strip()}
    draft = {"statement_id": str(uuid4()), "operator": book.operator, "kind": "goal_or_limit",
             "text": words, "claims": [{"model": "spe", "slot": slot, "value": value, "as_of": now.isoformat()}]}
    record = book.sign_draft(draft, now, channel="local_command")
    book.submit(record, datetime.now(UTC))
    return value["id"] if isinstance(value, dict) else record.statement_id + "#0"


def operator_admission(config, state, *, selected=None, before_first=False, collect_only=False):
    settings = config.truth
    if settings is None:
        raise ValueError("Configure the truth inbox and operator signer in the runtime config.")
    candidates = [manifest for pin in config.admissions if not selected or pin == selected
                  if isinstance(manifest := load_admission(state, pin), KnowledgeAdmission)
                  and settings.operator in manifest.operators]
    if not config.admissions and not selected and config.server.auth == "local-dev" and before_first:
        current = state / "current.json"
        if current.is_file() and (not collect_only or json.loads(current.read_bytes()).get("stages")):
            raise ValueError("A cycle already exists. Use its active.json for operator intake.")
        # Collection alone has no pinned admission. Use the first cycle's normal operator policy.
        return knowledge(state, "operator-intake", [], (settings.operator,))
    if len(candidates) != 1:
        raise ValueError("Choose one configured Knowledge admission with --admission.")
    return candidates[0]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="spe-truth", description=__doc__)
    base = Path(os.environ.get("SPE_RUNTIME_CONFIG", "runtime.json"))
    if os.environ.get("SPE_RUNTIME_CONFIG") and base.with_name("active.json").is_file():
        base = base.with_name("active.json")
    parser.add_argument("--config", type=Path, default=os.getenv("SPE_TRUTH_CONFIG", str(base)))
    parser.add_argument("--admission", default=os.getenv("SPE_TRUTH_ADMISSION"),
                        help="Knowledge admission digest when several are configured")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Sign an owner fact for the next edition")
    add.add_argument("statement")
    add.add_argument("--view", required=True, choices=["world", "livepeer", "spe"])
    add.add_argument("--source", default="")
    add.add_argument("--available-owner", help="Person or team available to deliver this signed offer")
    add.add_argument("--total-usd", help="Quoted total USD for this offer; also give its owner and expiry")
    add.add_argument("--expires", default="", metavar="7d")
    for name, field in (("goal", "measure"), ("redline", "check")):
        group = sub.add_parser(name).add_subparsers(dest="action", required=True)
        item = group.add_parser("add")
        item.add_argument("statement")
        item.add_argument("--" + field, required=True)
        item.add_argument("--id", help="Stable charter ID. A new ID is printed if omitted.")
    budget = sub.add_parser("budget").add_subparsers(dest="action", required=True).add_parser("set")
    budget.add_argument("amount", help="Owner-approved planning ceiling in USD")
    budget.add_argument("--until", required=True, help="Expiry as a UTC timestamp")
    sub.add_parser("priority").add_argument("goal_ids", nargs="+")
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
        manifest = operator_admission(
            config, state, selected=args.admission, collect_only=args.command == "retract",
            before_first=args.command in {"add", "goal", "budget", "redline", "priority", "retract"},
        )
        scope = scope_of(config.server.namespace, manifest.context)
        if args.command == "proposals":
            print(json.dumps(loop.proposals(scope), indent=2, ensure_ascii=False))
        elif args.command == "reject":
            print(loop.decide(scope, args.id, "rejected", reason=args.reason))
        else:
            book = FactBookForm.from_admission(root, config, manifest, root / settings.inbox, settings.operator,
                                               settings.key_id, settings.sign_with)
            now = datetime.now(UTC)
            if args.command == "approve":
                print(loop.decide(scope, args.id, "approved", book=book))
            elif args.command == "budget":
                try:
                    amount = Decimal(args.amount)
                except InvalidOperation:
                    raise ValueError("Enter a nonnegative USD amount.") from None
                if not amount.is_finite() or amount < 0:
                    raise ValueError("Enter a nonnegative USD amount.")
                until = datetime.fromisoformat(args.until)
                if until.utcoffset() != now.utcoffset() or until <= now:
                    raise ValueError("Enter a future expiry in UTC.")
                draft = {"statement_id": str(uuid4()), "operator": book.operator, "kind": "fact",
                         "text": f"Approved planning ceiling: {args.amount} USD through {until.isoformat()}",
                         "claims": [{"model": "spe", "slot": "spe.budget.approved", "value": args.amount,
                                     "as_of": now.isoformat(), "treasury": {"unit": "USD", "until": until.isoformat()}}]}
                record = book.sign_draft(draft, now, channel="local_command")
                book.submit(record, datetime.now(UTC))
                print(record.statement_id + "#0")
            elif args.command in {"goal", "priority", "redline"}:
                print(submit_charter(book, args, now))
            else:
                if args.command == "retract":
                    target = args.id if "#" in args.id else args.id + "#0"
                    fields = {"kind": "retract", "target": target, "statement": f"Retract {target}.",
                              "view": target_view(book, state, loop, scope, target, now)}
                else:
                    fields = {"kind": "truth", "view": args.view, "statement": args.statement,
                              "source": args.source, "expires": args.expires,
                              "available_owner": args.available_owner, "total_usd": args.total_usd}
                record = book.preview(fields, now, channel="local_command")
                book.submit(record, datetime.now(UTC))
                print(target if args.command == "retract" else record.statement_id + "#0")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"spe-truth: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
