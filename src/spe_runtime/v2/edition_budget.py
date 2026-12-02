"""Inspect edition token exposure or enroll an existing edition in a new token budget."""

import argparse
import fcntl
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ..contracts import canonical, digest
from .live_cycle import runner_lease
from .live_inputs import knowledge_context
from .qualified_worker import (
    edition_policy,
    effective_configuration,
    edition_workflows,
    load_admission,
    model_configuration,
    workflow_identity,
)
from .runtime_config import RuntimeConfig, parse_private_document


def read_config(path):
    return parse_private_document(path.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration")


def existing_database(path, mode):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=15))


def table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def edition(config, state, cycle):
    current = json.loads((state / "current.json").read_bytes())
    if current["cycle"] != cycle or config.budget.edition_tokens is None:
        raise ValueError("Select the current edition and a configured shared edition token limit.")
    context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
    return current, edition_workflows(config.server.namespace, context, cycle)


def original_holds(db, scope, config):
    # Older provider calls store their route fingerprint, but omit their numeric token ceiling.
    # Only a single effective subscription bound on the verified original route can establish it.
    routing = config.models
    shared = routing.providers.get(routing.shared_provider)
    common = shared.max_tokens if (shared and shared.transport in {"codex", "claude"}
                                   and shared.input_per_million is None) else None
    rows = db.execute("""
        SELECT c.id,c.fingerprint,c.month,c.unit,a.reserved_tokens
        FROM provider_calls c LEFT JOIN research_replacements a
          ON (a.scope,a.original_id,a.fingerprint,a.month)=(c.scope,c.id,c.fingerprint,c.month)
        WHERE c.scope=? AND c.usage IS NULL ORDER BY c.id
    """, (scope,))
    holds = []
    for ident, fingerprint, month, unit, authorized in rows:
        if unit != "tokens" or (authorized is None and common is None):
            raise ValueError("An unresolved historical call has no verifiable original subscription token bound.")
        holds.append([scope, ident, fingerprint, month, authorized if authorized is not None else common])
    return canonical(holds)


def transition(previous_path, config_path, cycle):
    old, new = read_config(previous_path), read_config(config_path)
    if (previous_path.resolve().parent != config_path.resolve().parent
            or old.model_dump(exclude={"budget"}) != new.model_dump(exclude={"budget"})
            or (old.budget.stage_cost, old.budget.monthly_cost) != (new.budget.stage_cost, new.budget.monthly_cost)
            or old.budget == new.budget):
        raise ValueError("A retained edition transition can change only token budget fields in the same deployment.")
    state = config_path.resolve().parent / new.state_dir
    with runner_lease(state), (state / "provider-ledger.lock").open("ab") as lock, \
            existing_database(state / "provider-ledger.db", "ro") as ledger, \
            existing_database(state / "activity-journal.db", "rw") as journal, journal:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current, workflows = edition(new, state, cycle)
        journal.execute("BEGIN IMMEDIATE")
        journal.execute("""CREATE TABLE IF NOT EXISTS qualified_budget_transitions(
            workflow TEXT PRIMARY KEY, original TEXT NOT NULL, target TEXT NOT NULL,
            prior_budget TEXT NOT NULL, new_budget TEXT NOT NULL, historical_holds TEXT NOT NULL)""")
        enrolled = 0
        for kind, scope in workflows.items():
            row = journal.execute("SELECT configuration FROM qualified_runs WHERE workflow=?", (scope,)).fetchone()
            if row is None:
                continue
            pin = current.get("stages", {}).get(kind)
            if not pin or pin not in new.admissions:
                raise ValueError("The existing qualified stage is missing from the current active admissions.")
            manifest = load_admission(state, pin)
            if (manifest.kind != kind or manifest.cycle_id != cycle
                    or workflow_identity(new.server.namespace, kind, manifest.context) != scope):
                raise ValueError("The current admission does not own this stage.")
            original = digest([pin, model_configuration(old)])
            target = digest([pin, model_configuration(new)])
            past = journal.execute("SELECT original,target,prior_budget,new_budget FROM qualified_budget_transitions "
                                   "WHERE workflow=?", (scope,)).fetchone()
            terms = (original, target, canonical(old.budget.model_dump(mode="json")),
                     canonical(new.budget.model_dump(mode="json")))
            if row == (target,) and past is None:
                # A subsequent stage started normally on the new budget.
                continue
            if row != (original,) or (past is not None and past != terms):
                raise ValueError("The retained admission and original model configuration must match exactly.")
            if past is None:
                journal.execute("INSERT INTO qualified_budget_transitions VALUES(?,?,?,?,?,?)",
                                (scope, *terms, original_holds(ledger, scope, old)))
            enrolled += 1
        if not enrolled:
            raise ValueError("No original qualified stages matched this retained edition.")
        journal.execute("CREATE TABLE IF NOT EXISTS qualified_edition_budgets(edition TEXT PRIMARY KEY, policy TEXT NOT NULL)")
        edition_id = workflows["knowledge"]
        policy = journal.execute("SELECT policy FROM qualified_edition_budgets WHERE edition=?", (edition_id,)).fetchone()
        if policy is not None and policy[0] not in {edition_policy(old), edition_policy(new)}:
            raise ValueError("The existing edition policy does not match the prior or target policy.")
        journal.execute("INSERT INTO qualified_edition_budgets VALUES(?,?) ON CONFLICT(edition) "
                        "DO UPDATE SET policy=excluded.policy", (edition_id, edition_policy(new)))
    return {"cycle": cycle, "enrolled_stages": enrolled}


def accept_measured_output(config_path, cycle):
    """Record one edition's subscription rule against its current qualified admissions and routing."""
    config = read_config(config_path)
    state = config_path.resolve().parent / config.state_dir
    shared = config.models.providers.get(config.models.shared_provider)
    if shared is None or shared.transport not in {"codex", "claude"} or shared.price_pin is not None:
        raise ValueError("This rule requires one unpriced shared subscription route.")
    terms = canonical({"route": shared.model_dump(mode="json"), "roles": sorted(config.models.roles)})
    policy = edition_policy(config)
    with runner_lease(state), (state / "provider-ledger.lock").open("ab") as lock, \
            existing_database(state / "activity-journal.db", "ro") as journal, \
            existing_database(state / "provider-ledger.db", "rw") as ledger, ledger:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current, workflows = edition(config, state, cycle)
        journal.execute("BEGIN")
        ledger.execute("BEGIN IMMEDIATE")
        if (not table(journal, "qualified_edition_budgets") or journal.execute(
            "SELECT policy FROM qualified_edition_budgets WHERE edition=?", (workflows["knowledge"],)
        ).fetchone() != (policy,)):
            raise ValueError("The edition must already have this qualified model, authority and budget policy.")
        stages = current.get("stages", {})
        if "knowledge" not in stages or set(stages.values()) != set(config.admissions) or set(stages) - workflows.keys():
            raise ValueError("Supply the current active configuration containing the exact admitted stages.")
        for kind, scope in workflows.items():
            pin = stages.get(kind)
            saved = effective_configuration(journal, scope)
            if pin is None and saved is None:
                continue
            if not pin or saved != (digest([pin, model_configuration(config)]),):
                raise ValueError("A current qualified stage has different inputs or options.")
            manifest = load_admission(state, pin)
            if (manifest.kind != kind or manifest.cycle_id != cycle
                    or workflow_identity(config.server.namespace, kind, manifest.context) != scope):
                raise ValueError("The admitted stage does not belong to this edition.")

        ledger.execute("""CREATE TABLE IF NOT EXISTS edition_output_rules(
            scope TEXT PRIMARY KEY, cycle TEXT NOT NULL, policy TEXT NOT NULL, terms TEXT NOT NULL,
            admission_at_enrollment TEXT, enrolled_at TEXT NOT NULL)""")
        at = datetime.now(UTC).isoformat()
        for kind, scope in workflows.items():
            ledger.execute("INSERT OR IGNORE INTO edition_output_rules VALUES(?,?,?,?,?,?)",
                           (scope, cycle, policy, terms, stages.get(kind), at))
            row = ledger.execute("SELECT cycle,policy,terms,admission_at_enrollment FROM edition_output_rules "
                                 "WHERE scope=?", (scope,)).fetchone()
            if row[:3] != (cycle, policy, terms) or (row[3] is not None and row[3] != stages.get(kind)):
                raise ValueError("An incompatible measured-output decision already exists for this scope.")
    return {"cycle": cycle, "qualified_stages": len(stages), "enrolled_scopes": len(workflows), "provider_calls": 0}


def token_status(config_path, cycle, *, now=None):
    config = read_config(config_path)
    state = config_path.resolve().parent / config.state_dir
    _, workflows = edition(config, state, cycle)
    month = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m")
    def bucket(cap):
        return {"cap": cap, "measured": 0, "held": 0, "held_calls": 0, "unquantified_calls": 0}

    by_edition = bucket(config.budget.edition_tokens)
    by_month = bucket(config.budget.monthly_tokens)
    with existing_database(state / "activity-journal.db", "ro") as journal, \
            existing_database(state / "provider-ledger.db", "ro") as db:
        journal.execute("BEGIN")
        db.execute("BEGIN")
        if table(journal, "qualified_edition_budgets"):
            row = journal.execute("SELECT policy FROM qualified_edition_budgets WHERE edition=?",
                                  (workflows["knowledge"],)).fetchone()
            if row is not None and row != (edition_policy(config),):
                raise ValueError("The supplied configuration differs from the enrolled edition policy.")
        original = {}
        if table(journal, "qualified_budget_transitions"):
            for (saved,) in journal.execute("SELECT historical_holds FROM qualified_budget_transitions"):
                for scope, ident, fingerprint, period, bound in json.loads(saved):
                    original[(scope, ident, fingerprint, period)] = bound
        reservations = {}
        if table(db, "provider_reservations"):
            reservations = {(s, i): n for s, i, n in db.execute("SELECT scope,id,tokens FROM provider_reservations")}
        rows = db.execute("""
            SELECT c.scope,c.id,c.fingerprint,c.month,c.usage,a.reserved_tokens
              FROM provider_calls c LEFT JOIN research_replacements a
                ON (a.scope,a.original_id,a.fingerprint,a.month)=(c.scope,c.id,c.fingerprint,c.month)
             WHERE c.scope IN (?,?,?) OR c.month=?
        """, (*workflows.values(), month))
        for scope, ident, fingerprint, period, raw, allowance in rows:
            tokens = json.loads(raw)["tokens"] if raw else {}
            if tokens.get("state") == "measured":
                field, amount = "measured", tokens["input_tokens"] + tokens["output_tokens"]
            else:
                bound = allowance or reservations.get((scope, ident)) or original.get((scope, ident, fingerprint, period))
                field, amount = ("held", bound) if bound is not None else ("unquantified_calls", 1)
            for applies, usage in ((scope in workflows.values(), by_edition), (period == month, by_month)):
                if applies:
                    usage[field] += amount
                    if field == "held":
                        usage["held_calls"] += 1
    for usage in (by_edition, by_month):
        usage["remaining"] = (None if usage["unquantified_calls"]
                              else max(0, usage["cap"] - usage["measured"] - usage["held"]))
    return {"cycle": cycle, "utc_month": month, "edition": by_edition, "month": by_month}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("status", "transition", "accept-measured-output"):
        sub = commands.add_parser(operation)
        sub.add_argument("--config", type=Path, required=True)
        sub.add_argument("--cycle", required=True)
        if operation == "transition":
            sub.add_argument("--previous-config", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.operation == "transition":
        result = transition(args.previous_config, args.config, args.cycle)
    elif args.operation == "accept-measured-output":
        result = accept_measured_output(args.config, args.cycle)
    else:
        result = token_status(args.config, args.cycle)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
