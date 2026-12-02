"""Persistent admission and reply reuse for configured model providers."""

import argparse
import asyncio
import fcntl
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from temporalio import activity

from ..contracts import digest
from .contracts import Closed
from .evaluation import CostCeiling, UsageRecord
from .model_port import (
    AdapterNotConfigured,
    CallIdConflict,
    CostGateClosed,
    MeteredReply,
    ModelCall,
    Slot,
    input_digest,
)
from . import edition_progress
from .provider_routing import Positive, RoutedAdapter, prompt_for


REPLACEMENT_PREFIX = "authorized-replacement:"
DISCOVERY_CALL = re.compile(r"[0-9a-f]{64}:choose_discovery_searches")


class Budget(Closed):
    stage_tokens: Positive
    monthly_tokens: Positive
    stage_cost: CostCeiling | None = None
    monthly_cost: CostCeiling | None = None


class ProviderLedger:
    """One local file and lock for all stages, runs and worker processes on the holder."""

    def __init__(self, path: Path, adapter: RoutedAdapter, budget: Budget, *, clock=None):
        self.path = path
        self.adapter = adapter
        self.budget = budget
        self.clock = clock or (lambda: datetime.now(UTC))
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS provider_calls(
                    scope TEXT NOT NULL, id TEXT NOT NULL, month TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, unit TEXT NOT NULL,
                    usage TEXT, reply TEXT, refusal TEXT,
                    PRIMARY KEY(scope,id)
                );
                CREATE INDEX IF NOT EXISTS provider_month ON provider_calls(month);
                CREATE TABLE IF NOT EXISTS research_replacements(
                    scope TEXT NOT NULL, original_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    month TEXT NOT NULL, reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens>0),
                    replacement_id TEXT NOT NULL UNIQUE, PRIMARY KEY(scope,original_id)
                );
            """)

    def connect(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=15)

    def scoped(self, scope: str):
        return StagePort(self, scope)

    def authorize_research_replacement(self, scope, call_id, fingerprint, month, reserve_tokens):
        """Local operator command only. An existing approval is never amended or replenished."""
        route = self.adapter.routing.route("desk_analyst", "primary")
        if (not DISCOVERY_CALL.fullmatch(call_id) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or self.clock().astimezone(UTC).strftime("%Y-%m") != month
                or route.transport not in {"codex", "claude"} or route.input_per_million is not None
                or reserve_tokens != route.max_tokens):
            raise ValueError("The requested replacement does not match a current subscription research allowance.")
        replacement_id = REPLACEMENT_PREFIX + digest([scope, call_id, fingerprint, month])
        terms = (scope, call_id, fingerprint, month, reserve_tokens, replacement_id)
        with self.path.with_suffix(".lock").open("ab") as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            original = db.execute(
                "SELECT fingerprint,month,unit,usage,reply,refusal FROM provider_calls WHERE scope=? AND id=?",
                (scope, call_id),
            ).fetchone()
            if original != (fingerprint, month, "tokens", None, None, None):
                raise ValueError("The named unresolved provider reservation does not match.")
            previous = db.execute("SELECT * FROM research_replacements WHERE scope=? AND original_id=?",
                                  (scope, call_id)).fetchone()
            if previous is None:
                if db.execute("SELECT 1 FROM provider_calls WHERE scope=? AND id=?", (scope, replacement_id)).fetchone():
                    raise ValueError("The replacement ID already exists without this operator decision.")
                db.execute("INSERT INTO research_replacements VALUES(?,?,?,?,?,?)", terms)
            elif previous != terms:
                raise ValueError("An immutable replacement approval already exists with different terms.")
        return replacement_id

    def call(self, scope: str, role: str, request: dict, *, call_id: str, slot: Slot) -> MeteredReply:
        if call_id.startswith(REPLACEMENT_PREFIX):
            raise ValueError("Replacement IDs are reserved for the ledger.")
        route = self.adapter.routing.route(role, slot)
        call = ModelCall(call_id=call_id, role=role, slot=slot, model=route.model, input_digest=input_digest(request))
        bound = digest({"call": call.model_dump(mode="json"), "route": route.model_dump(mode="json")})
        with self.path.with_suffix(".lock").open("ab") as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            month = self.clock().astimezone(UTC).strftime("%Y-%m")
            prior = db.execute(
                "SELECT fingerprint,reply,refusal,month,unit,usage FROM provider_calls WHERE scope=? AND id=?",
                (scope, call_id),
            ).fetchone()
            if prior:
                if prior[0] != bound:
                    raise CallIdConflict(f"call_id_conflict: {call_id}")
                if prior[1] is not None:
                    return checked(MeteredReply.model_validate_json(prior[1]), prior[2])
                terms = db.execute(
                    "SELECT month,reserved_tokens,replacement_id FROM research_replacements "
                    "WHERE scope=? AND original_id=? AND fingerprint=?", (scope, call_id, bound),
                ).fetchone()
                if (terms is None or prior[2:] != (None, terms[0], "tokens", None)
                        or role != "desk_analyst" or slot != "primary" or not DISCOVERY_CALL.fullmatch(call_id)
                        or request.get("task") != "choose_discovery_searches"
                        or route.transport not in {"codex", "claude"} or route.input_per_million is not None
                        or terms[1] != route.max_tokens):
                    raise CostGateClosed(["call_outcome_unknown"], "before the call")
                call_id = terms[2]
                call = call.model_copy(update={"call_id": call_id})
                bound = digest({"call": call.model_dump(mode="json"), "route": route.model_dump(mode="json")})
                previous = db.execute("SELECT fingerprint,reply,refusal FROM provider_calls WHERE scope=? AND id=?",
                                      (scope, call_id)).fetchone()
                if previous:
                    if previous[0] != bound:
                        raise CallIdConflict("The replacement fingerprint differs.")
                    if previous[1] is None:
                        raise CostGateClosed(["replacement_outcome_unknown"], "before the call")
                    return checked(MeteredReply.model_validate_json(previous[1]), previous[2])
                if terms[0] != month:
                    raise CostGateClosed(["replacement_month_expired"], "before the call")

            if not self.adapter.enabled:
                raise AdapterNotConfigured("live model invocation is disabled")

            if len(prompt_for(request).encode()) > min(route.max_input_bytes, route.max_input_tokens):
                raise CostGateClosed(["input_above_configured_bound"], "before the call")

            # Hold the full original exposure. Only the exact replacement can run
            # before it succeeds. A second ambiguous attempt still blocks every new call.
            rows = db.execute("""
                SELECT c.scope,c.month,c.unit,c.usage,c.refusal,
                       CASE WHEN (c.scope=? AND a.replacement_id=?) OR r.reply IS NOT NULL
                            THEN a.reserved_tokens END
                  FROM provider_calls c LEFT JOIN research_replacements a
                    ON a.scope=c.scope AND a.original_id=c.id AND a.fingerprint=c.fingerprint
                   AND a.month=c.month AND c.unit='tokens' AND c.usage IS NULL AND c.reply IS NULL
                  LEFT JOIN provider_calls r ON r.scope=a.scope AND r.id=a.replacement_id
                 WHERE c.scope=? OR c.month=? OR c.usage IS NULL OR c.refusal IS NOT NULL
            """, (scope, call_id, scope, month)).fetchall()
            estimate = route.cost_at(route.max_input_tokens, route.max_output_tokens)
            unit = "currency:" + estimate.currency if estimate is not None else "tokens"
            self.admit(scope, month, unit, estimate, route.max_tokens, rows)
            # A thread waiting for the lock can outlive its Temporal activity.
            if activity.in_activity():
                info = activity.info()
                now = datetime.now(UTC)
                attempt_limit = info.start_to_close_timeout
                total_limit = info.schedule_to_close_timeout
                if (activity.is_cancelled()
                        or (attempt_limit is not None and now >= info.started_time + attempt_limit)
                        or (total_limit is not None and now >= info.scheduled_time + total_limit)):
                    raise asyncio.CancelledError("activity ended before provider dispatch")
            # If it dies here or after sending a request, never retry unknown spend.
            reservation = db.execute("INSERT INTO provider_calls VALUES (?,?,?,?,?,NULL,NULL,NULL)",
                                     (scope, call_id, month, bound, unit))
            edition_progress.provider(scope, reservation.lastrowid, role, request, active=True)
            try:
                result = self.adapter.invoke(call, request)
            except Exception as exc:
                edition_progress.provider(scope, reservation.lastrowid, role, request, active=False)
                edition_progress.emit(reason=edition_progress.failure(exc))
                raise
            usage = result.usage
            reply = MeteredReply(call=call, output=result.output, usage=usage)
            if (usage.tokens.state != "measured" or
                    (estimate is not None and (usage.cost.state != "measured" or usage.cost.currency != estimate.currency))):
                refusal = "provider_usage_unknown"
            elif (usage.tokens.input_tokens > route.max_input_tokens
                  or usage.tokens.output_tokens > route.max_output_tokens
                  or (estimate is not None and usage.cost.amount > estimate.amount)):
                refusal = "provider_usage_above_bound"
            else:
                refusal = None
            db.execute(
                """UPDATE provider_calls SET usage=?,reply=?,refusal=? WHERE scope=? AND id=?""",
                (usage.model_dump_json(), reply.model_dump_json(), refusal, scope, call_id),
            )
            edition_progress.provider(scope, reservation.lastrowid, role, request, active=False)
            return checked(reply, refusal)

    def admit(self, scope, month, unit, estimate, token_bound, rows):
        if any((usage is None and held is None) or refusal for _, _, _, usage, refusal, held in rows):
            raise CostGateClosed(["previous_usage_unresolved_or_above_bound"], "before the call")
        if estimate is None:
            stage_cap, monthly_cap = self.budget.stage_tokens, self.budget.monthly_tokens
            projected = token_bound
        else:
            stage, monthly = self.budget.stage_cost, self.budget.monthly_cost
            if stage is None or monthly is None:
                raise CostGateClosed(["monetary_cap_unset"], "before the call")
            if stage.currency != estimate.currency or monthly.currency != estimate.currency:
                raise CostGateClosed(["currency_mismatch"], "before the call")
            stage_cap, monthly_cap, projected = stage.amount, monthly.amount, estimate.amount

        stage_used = monthly_used = Decimal(0)
        for previous_scope, previous_month, previous_unit, raw, _, held in rows:
            if previous_unit != unit:
                continue
            if held is not None:
                used = held
            else:
                record = UsageRecord.model_validate_json(raw)
                used = (record.tokens.input_tokens + record.tokens.output_tokens
                        if estimate is None else record.cost.amount)
            if previous_scope == scope:
                stage_used += used
            if previous_month == month:
                monthly_used += used
        if stage_used + projected > stage_cap or monthly_used + projected > monthly_cap:
            raise CostGateClosed(["projected_usage_above_ceiling"], "before the call")


def checked(reply, refusal):
    if refusal is not None:
        raise CostGateClosed([refusal], "after the call", call=reply.call, usage=reply.usage)
    return reply


class StagePort:
    def __init__(self, ledger: ProviderLedger, scope: str):
        self.ledger = ledger
        self.scope = scope

    def call(self, role: str, request: dict, *, call_id: str, slot: Slot = "primary") -> MeteredReply:
        return self.ledger.call(self.scope, role, request, call_id=call_id, slot=slot)


def main(argv=None):
    from .runtime_config import RuntimeConfig, parse_private_document

    parser = argparse.ArgumentParser(description="Record one operator-approved subscription research replacement.")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--call-id", required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--month", required=True)
    parser.add_argument("--reserve-tokens", required=True, type=int)
    args = parser.parse_args(argv)
    config = parse_private_document(args.config.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration")
    path = args.config.resolve().parent / config.state_dir / "provider-ledger.db"
    if not path.is_file():
        raise ValueError("A replacement requires the existing provider ledger.")
    ledger = ProviderLedger(path, RoutedAdapter(config.models, enabled=False), config.budget)
    print(ledger.authorize_research_replacement(args.scope, args.call_id, args.fingerprint, args.month, args.reserve_tokens))


if __name__ == "__main__":
    main()
