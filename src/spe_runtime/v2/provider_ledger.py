"""Persistent admission and reply reuse for configured model providers."""

import asyncio
import fcntl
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
from .provider_routing import Positive, RoutedAdapter, prompt_for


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
            """)

    def connect(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=15)

    def scoped(self, scope: str):
        return StagePort(self, scope)

    def call(self, scope: str, role: str, request: dict, *, call_id: str, slot: Slot) -> MeteredReply:
        route = self.adapter.routing.route(role, slot)
        call = ModelCall(call_id=call_id, role=role, slot=slot, model=route.model, input_digest=input_digest(request))
        bound = digest({"call": call.model_dump(mode="json"), "route": route.model_dump(mode="json")})
        with self.path.with_suffix(".lock").open("ab") as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            prior = db.execute(
                "SELECT fingerprint, reply, refusal FROM provider_calls WHERE scope=? AND id=?", (scope, call_id),
            ).fetchone()
            if prior:
                if prior[0] != bound:
                    raise CallIdConflict(f"call_id_conflict: {call_id}")
                if prior[1] is None:
                    raise CostGateClosed(["call_outcome_unknown"], "before the call")
                return checked(MeteredReply.model_validate_json(prior[1]), prior[2])

            if not self.adapter.enabled:
                raise AdapterNotConfigured("live model invocation is disabled")

            if len(prompt_for(request).encode()) > min(route.max_input_bytes, route.max_input_tokens):
                raise CostGateClosed(["input_above_configured_bound"], "before the call")

            month = self.clock().astimezone(UTC).strftime("%Y-%m")
            rows = db.execute(
                "SELECT scope,month,unit,usage,refusal FROM provider_calls WHERE scope=? OR month=? OR usage IS NULL OR refusal IS NOT NULL",
                (scope, month),
            ).fetchall()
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
            db.execute("INSERT INTO provider_calls VALUES (?,?,?,?,?,NULL,NULL,NULL)",
                       (scope, call_id, month, bound, unit))
            result = self.adapter.invoke(call, request)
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
            return checked(reply, refusal)

    def admit(self, scope, month, unit, estimate, token_bound, rows):
        if any(usage is None or refusal for _, _, _, usage, refusal in rows):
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
        for previous_scope, previous_month, previous_unit, raw, _ in rows:
            if previous_unit != unit:
                continue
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
