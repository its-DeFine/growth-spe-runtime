"""Bounded progress from the scheduled child process; payload text stays in private storage."""

import json
import os
import sqlite3
from contextlib import closing

from .model_port import ROLE_TABLE, AdapterNotConfigured, CostGateClosed

# Set only in the child started by the scheduled activity. Provider executables do not inherit this fd.
writer = None
AGENTS = {role.role for role in ROLE_TABLE.roles}
DESKS = {"spe", "livepeer", "world_technology", "market_competitor"}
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


def milestone(key, summary):
    emit(milestone=key, summary=summary)


def supervisor_summary(decision):
    """Describe only the supervisor's persisted decision. Private prompts never enter the signal."""
    role = decision.get("role")
    if role not in AGENTS or decision.get("status") not in {"approved", "denied"}:
        return
    actor = "editor" if role == "synthesis_editor" else role.replace("_", " ")
    kind = decision["kind"]
    if kind == "soft_input":
        amount = decision["input_bytes"]
        message = f"The {actor} requested {amount:,} input bytes."
        if decision["status"] == "approved":
            message += (f" The supervisor approved up to {amount:,} bytes for this request. "
                        f"The {decision['reserved_tokens']:,}-token limit still applies. "
                        f"Only the {actor} was cleared to retry.")
    elif kind == "measured_output":
        total = decision["measured_input"] + decision["measured_output"]
        message = f"The {actor}'s saved reply used {total:,} measured tokens."
        if decision["status"] == "approved":
            message += (f" The supervisor approved reusing it within the {decision['reserved_tokens']:,}-token limit. "
                        "The workflow can use the saved reply without sending another model request.")
    else:
        return
    if decision["status"] == "denied":
        reasons = {
            "authority_mismatch": "The request was outside the supervisor's authority.",
            "evidence_mismatch": "The saved evidence did not match the request.",
            "budget_ceiling": "The request would exceed the budget.",
            "unresolved_usage": "Usage from an earlier call is still unknown.",
            "call_already_dispatched": "The call had already been sent.",
            "provider_busy": "Another call was still running.",
        }
        message += " The supervisor denied the request."
        if why := reasons.get(decision["reason"]):
            message += " " + why
    return message


def supervisor(_stage, _step, decision):
    if writer is not None and (message := supervisor_summary(decision)):
        milestone("supervisor/" + decision["proposal_id"], message)


def number(n, noun, plural=None):
    return f"{n} {noun if n == 1 else plural or noun + 's'}"


def selection_summary(result):
    rows = result["rows"]
    used, background, skipped = (sum(row["decision"] == decision for row in rows)
                                for decision in ("use", "context", "skip"))
    text = f"Knowledge selected {number(used, 'record')} for analysis, kept {background} for background and skipped {skipped}."
    missing = result.get("unavailable_sources", ())
    if missing:
        denied = all(row.get("http_status") == 403 for row in missing)
        text += f" The feed check recorded {number(len(missing), 'unavailable source')}"
        text += " because access was denied (HTTP 403)." if denied else "."
    return text


def discovery_summary(result):
    rows = result["searches"]
    completed = [row for row in rows if row["status"] == "completed"]
    messages = []
    route = ""
    if change := result.get("changed_route"):
        names = {"github": "GitHub", "hn": "Hacker News", "crossref": "Crossref", "ted": "European public tenders"}
        before, after = (" and ".join(dict.fromkeys(names[e] for e in change[k])) for k in ("from", "to"))
        if before and after and before != after:
            route = f"After reviewing saved guidance, the researcher changed the search route from {before} to {after}."
        else:
            route = "After reviewing saved guidance, the researcher changed the search plan."
    if completed:
        hits = sum(row["returned"] for row in completed)
        kept = sum(len(row["links"]) for row in completed)
        messages.append(f"{number(len(completed), 'public search', 'public searches')} returned {number(hits, 'result')}. "
                        f"The researcher shortlisted {kept}.")
    elif not rows:
        messages.append("The researcher ran no public searches.")
    failed = sum(row["status"] == "failed" for row in rows)
    uncertain = sum(row["status"] == "uncertain" for row in rows)
    if failed:
        messages.append(f"{number(failed, 'search', 'searches')} failed to return a usable response.")
    if uncertain:
        messages.append(f"The outcome of {number(uncertain, 'search', 'searches')} was unconfirmed.")
    if evidence := result.get("evidence"):
        read = sum(row["status"] == "read" for row in evidence)
        missing = sum(row["status"] == "unavailable" for row in evidence)
        messages.append(f"Of {number(len(evidence), 'page')} checked, {read} could be read and {missing} "
                        f"{'was' if missing == 1 else 'were'} unavailable.")
        unsupported = sum(row.get("reason") == "No supported public source reader for this link." for row in evidence)
        if unsupported:
            messages.append(f"The reader did not support {number(unsupported, 'link')}.")
    if route:
        messages.append(route)
    return " ".join(messages)


def world_summary(ballot):
    if not ballot.items:
        return "World research returned no new articles for review."
    counts = [sum(item.category == category for item in ballot.items)
              for category in ("Research papers", "Competitor news", "GPU market")]
    return (f"World research selected {number(len(ballot.items), 'article')} for review, including "
            f"{number(counts[0], 'research paper')}, {number(counts[1], 'competitor news article')} "
            f"and {number(counts[2], 'GPU market article')}.")


def stop_summary(status):
    operation = {
        "select_public_sources": "selecting public sources", "choose_discovery_searches": "choosing public searches",
        "choose_public_research_avenues": "choosing research topics", "plan_public_discovery": "planning public searches",
        "assess_discovery_leads": "assessing search results", "select_world_research": "choosing world research articles",
        "check_research_hypothesis": "checking a research question",
    }.get(status["operation"])
    message = f"The model stopped while {operation}." if operation else f"The {(status['stage'] or 'edition').title()} work stopped."
    role = status.get("agent_role")
    timed_out = status["reason"] == "provider_cli_timeout" and role in AGENTS
    if timed_out:
        message = f"The {role.replace('_', ' ')} timed out."
    reason = {
        "provider_completion_unconfirmed": "Its completion was unconfirmed.",
        "provider_cli_timeout": "The model command exceeded its time limit.",
        "provider_cli_nonzero_exit": "The model command exited with an error.",
        "provider_cli_unavailable": "The model command could not start.",
        "provider_reply_invalid": "The model reply could not be used.",
        "invalid_stage_input_or_output": "A stage input or result could not be used.",
    }.get(status["reason"])
    if not reason and status["reason"] in COST_CODES | {"provider_cost_gate_closed"}:
        reason = "The provider budget check stopped further calls."
    if reason and not timed_out:
        message += " " + reason
    if (calls := status.get("calls")) is not None:
        received, unknown = calls["received"], calls["uncertain"]
        if status["stage"] == "opportunity" and not received:
            message += " No Opportunity replies were confirmed."
        else:
            message += f" {number(received, 'reply', 'replies')} {'was' if received == 1 else 'were'} saved."
        if unknown:
            message += f" {number(unknown, 'call')} {'has an unknown outcome' if unknown == 1 else 'have unknown outcomes'}."
    if status.get("no_shortlist"):
        message += " There is no shortlist to review. Plan did not start."
    return message


def provider(scope, rowid, role, request, *, active, reason=None):
    if writer is not None:
        task = request.get("task")
        desk = request.get("desk")
        emit(scope=scope, active_row=rowid if active else None, agent_role=role if role in AGENTS else None,
             desk=desk if role == "desk_analyst" and isinstance(desk, str) and desk in DESKS else None,
             **({} if active else {"finished_row": rowid}),
             **({"reason": reason} if reason else {}),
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


def counts(state, scope, active_row, *, include_agents=False, supervisor_scopes=()):
    if not scope:
        return None
    # Older callers provide one observed row ID. The cadence monitor supplies per-row role/desk details.
    observed = {active_row: {}} if isinstance(active_row, int) else (active_row or {})
    path = (state / "provider-ledger.db").resolve()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            db.execute("BEGIN")
            received, = db.execute("SELECT count(reply) FROM provider_calls WHERE scope=?", (scope,)).fetchone()
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_reservations'").fetchone():
                from .provider_concurrency import live_provider_lease

                pending = db.execute("""SELECT c.rowid, r.lease, r.lane FROM provider_calls c
                    LEFT JOIN provider_reservations r ON r.scope=c.scope AND r.id=c.id
                    WHERE c.scope=? AND c.reply IS NULL ORDER BY c.rowid""", (scope,)).fetchall()
            else:
                pending = db.execute("""SELECT rowid, NULL, NULL FROM provider_calls
                    WHERE scope=? AND reply IS NULL ORDER BY rowid""", (scope,)).fetchall()
            active = {}
            for rowid, lease, lane in pending:
                if lease:
                    # A restarted reporter can verify a parallel dispatch without trusting a stale database row.
                    try:
                        with live_provider_lease(path, lease) as holder:
                            if holder is None:
                                continue
                    except (OSError, ValueError):
                        continue  # An unreadable or invalid lease is insufficient proof of a live sender.
                    kind, _, name = lane.partition(":")
                    if kind == "desk" and name in DESKS:
                        active[rowid] = {"agent_role": "desk_analyst", "desk": name}
                    elif kind == "scout" and name in AGENTS:
                        active[rowid] = {"agent_role": name, "desk": None}
                    else:
                        active[rowid] = observed.get(rowid, {})
                elif rowid in observed:
                    # Serial calls have no per-row lease. Count only sends witnessed by this activity attempt.
                    active[rowid] = observed[rowid]
            summary = {"received": received, "in_flight": len(active), "uncertain": len(pending) - len(active)}
            if include_agents:
                summary["active_agents"] = [details for details in active.values() if details.get("agent_role")]
            if supervisor_scopes and db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('supervisor_requests','supervisor_decisions')"
            ).fetchone() == (2,):
                # Recover a missed child notice from this execution's visited scopes, even after it changes stage.
                decisions = db.execute("""
                    SELECT r.id,r.kind,d.status,d.reason,json_extract(r.evidence,'$.role'),
                           json_extract(r.evidence,'$.input_bytes'),json_extract(r.evidence,'$.reserved_tokens'),
                           json_extract(r.evidence,'$.measured_input'),json_extract(r.evidence,'$.measured_output')
                      FROM supervisor_requests r JOIN supervisor_decisions d ON d.request=r.id
                     WHERE r.scope IN (SELECT value FROM json_each(?)) ORDER BY d.rowid
                """, (json.dumps(sorted(supervisor_scopes)),))
                fields = ("proposal_id", "kind", "status", "reason", "role", "input_bytes", "reserved_tokens",
                          "measured_input", "measured_output")
                summary["supervisor_updates"] = [
                    ("supervisor/" + row[0], message) for row in decisions
                    if (message := supervisor_summary(dict(zip(fields, row, strict=True))))
                ]
            # Ledgers created before one-time research replacements have no approval table.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_replacements'").fetchone():
                return summary
            approvals = db.execute("""
                SELECT a.reserved_tokens, p.rowid, p.id, p.refusal, json_extract(p.reply, '$.call.role'),
                       CASE WHEN p.id IS NULL THEN 'authorized' WHEN p.refusal IS NOT NULL THEN 'refused'
                            WHEN p.reply IS NOT NULL AND p.usage IS NOT NULL THEN 'completed'
                            ELSE 'uncertain' END,
                       CASE WHEN json_extract(p.usage, '$.tokens.state')='measured' THEN
                           json_extract(p.usage, '$.tokens.input_tokens') + json_extract(p.usage, '$.tokens.output_tokens') END
                  FROM research_replacements a JOIN provider_calls original
                    ON original.scope=a.scope AND original.id=a.original_id
                   AND original.month=a.month AND original.fingerprint=a.fingerprint
             LEFT JOIN provider_calls p ON p.scope=a.scope AND p.id=a.replacement_id
                 WHERE a.scope=? AND original.reply IS NULL AND original.usage IS NULL
              ORDER BY a.rowid""", (scope,)).fetchall()
            if approvals:
                replacements = []
                for held, rowid, call_id, refusal, role, status, measured in approvals:
                    row = {"original_tokens_held": held, "original_measured_tokens": None,
                           "status": "in_flight" if status == "uncertain" and rowid in active else status,
                           "measured_tokens": measured}
                    if status == "refused" and refusal == "provider_usage_above_bound":
                        from .provider_ledger import accepted_measured_output

                        if accepted_measured_output(db, scope, call_id, requesting_scope=scope):
                            row.update(status="accepted_measured_output", recorded_refusal=refusal,
                                       agent_role=role if role in AGENTS else None)
                    replacements.append(row)
                summary["research_replacements"] = replacements
            return summary
    except sqlite3.Error:
        return None
