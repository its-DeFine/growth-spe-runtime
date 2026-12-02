"""Bounded progress from the scheduled child process; payload text stays in private storage."""

import json
import os
import sqlite3
from contextlib import closing

from .model_port import ROLE_TABLE, AdapterNotConfigured, CostGateClosed

# Set only in the child started by the scheduled activity. Provider executables do not inherit this fd.
writer = None
AGENTS = {role.role for role in ROLE_TABLE.roles}
RESEARCH_TASKS = {
    "select_public_sources", "choose_public_research_avenues", "plan_public_discovery",
    "choose_discovery_searches", "assess_discovery_leads", "select_world_research", "check_research_hypothesis",
}
COST_CODES = {
    "call_outcome_unknown", "previous_usage_unresolved_or_above_bound", "input_above_configured_bound",
    "projected_usage_above_ceiling", "provider_usage_unknown", "provider_usage_above_bound",
    "monetary_cap_unset", "currency_mismatch", "replacement_outcome_unknown", "replacement_month_expired",
}
PROVIDER_CODES = {
    "provider_cli_timeout", "provider_cli_nonzero_exit", "provider_cli_unavailable",
    "provider_completion_unconfirmed", "provider_reply_invalid",
}


def emit(**event):
    if writer is not None:
        try:
            os.write(writer, json.dumps(event).encode())
        except OSError:
            pass  # Progress reporting must not change an edition's outcome.


def provider(scope, rowid, role, request, *, active):
    if writer is not None:
        task = request.get("task")
        desk = request.get("desk")
        emit(scope=scope, active_row=rowid if active else None, agent_role=role if role in AGENTS else None,
             desk=desk if role == "desk_analyst" and desk in ("spe", "livepeer", "world_technology", "market_competitor") else None,
             **({"operation": task} if isinstance(task, str) and task in RESEARCH_TASKS else {}))


def failure(exc):
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in PROVIDER_CODES:
        return code
    if isinstance(exc, AdapterNotConfigured):
        if str(exc).endswith(" did not return a confirmed completion"):
            return "provider_completion_unconfirmed"
        return "provider_configuration_or_response_error"
    if isinstance(exc, CostGateClosed):
        return next((c for c in exc.codes if c in COST_CODES), "provider_cost_gate_closed")
    if isinstance(exc, ValueError):
        return "invalid_stage_input_or_output"
    return "stage_error_needs_inspection"


def counts(state, scope, active_row):
    if not scope:
        return None
    # Count only durable call reservations for this actual stage. Never read a prompt or reply.
    uri = (state / "provider-ledger.db").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as db:
            db.execute("BEGIN")  # Counts and approval details describe the same ledger snapshot.
            received, unresolved, active = db.execute(
                "SELECT count(reply), count(*)-count(reply), count(CASE WHEN reply IS NULL AND rowid=? THEN 1 END) "
                "FROM provider_calls WHERE scope=?", (active_row, scope),
            ).fetchone()
            summary = {"received": received, "in_flight": active, "uncertain": unresolved - active}
            # Ledgers created before one-time research replacements have no approval table.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_replacements'").fetchone():
                return summary
            approvals = db.execute("""
                SELECT a.reserved_tokens,
                       CASE WHEN p.id IS NULL THEN 'authorized' WHEN p.refusal IS NOT NULL THEN 'refused'
                            WHEN p.reply IS NOT NULL AND p.usage IS NOT NULL THEN 'completed'
                            WHEN p.rowid=? THEN 'in_flight' ELSE 'uncertain' END,
                       CASE WHEN json_extract(p.usage, '$.tokens.state')='measured' THEN
                           json_extract(p.usage, '$.tokens.input_tokens') + json_extract(p.usage, '$.tokens.output_tokens') END
                  FROM research_replacements a JOIN provider_calls original
                    ON original.scope=a.scope AND original.id=a.original_id
                   AND original.month=a.month AND original.fingerprint=a.fingerprint
             LEFT JOIN provider_calls p ON p.scope=a.scope AND p.id=a.replacement_id
                 WHERE a.scope=? AND original.reply IS NULL AND original.usage IS NULL
              ORDER BY a.rowid""", (active_row, scope)).fetchall()
            if approvals:
                summary["research_replacements"] = [
                    {"original_tokens_held": held, "original_measured_tokens": None, "status": status,
                     "measured_tokens": measured} for held, status, measured in approvals
                ]
            return summary
    except sqlite3.Error:
        return None
