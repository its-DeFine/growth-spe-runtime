"""Durable model admission for one native Temporal stage."""

import fcntl
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from spe_runtime.v2.evaluation import CostCeiling, UsageRecord
from spe_runtime.v2.model_port import (
    CallIdConflict,
    CostGateClosed,
    CostPolicy,
    MeteredModelPort,
    MeteredReply,
    ModelAdapter,
    ModelCall,
    Slot,
    adapter_kind,
    check_preflight,
    check_run_gate,
    input_digest,
)


class StageModelPort:
    def __init__(
        self, path: Path, adapter: ModelAdapter, *, policy: CostPolicy | None = None,
        max_call_cost: CostCeiling | None = None,
    ) -> None:
        self.path = path
        self.adapter = adapter
        self.policy = policy or CostPolicy()
        self.max_call_cost = max_call_cost

    def call(self, role: str, request: dict, *, call_id: str, slot: Slot = "primary") -> MeteredReply:
        fingerprint = input_digest({"role": role, "slot": slot, "input": request})
        # Admission, call and usage recording share one lock across the concurrent
        # Activities. Autocommit keeps usage independent of the step result transaction.
        with self.path.with_suffix(".lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS calls(
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, usage TEXT,
                    response TEXT, refusal TEXT)""")
                previous = db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
                if previous:
                    _, bound, usage, response, refusal = previous
                    if bound != fingerprint:
                        raise CallIdConflict(f"call_id_conflict: {call_id}")
                    if usage is None:
                        raise CostGateClosed(["call_outcome_unknown"], "before the call")
                    if refusal:
                        raise CostGateClosed(
                            json.loads(refusal), "after the call",
                            call=ModelCall.model_validate_json(response),
                            usage=UsageRecord.model_validate_json(usage),
                        )
                    return MeteredReply.model_validate_json(response)

                rows = list(db.execute("SELECT usage, refusal FROM calls"))
                if any(usage is None for usage, _ in rows):
                    raise CostGateClosed(["call_outcome_unknown"], "before the call")
                usage = [UsageRecord.model_validate_json(raw) for raw, _ in rows]
                self.admit(usage)
                if any(refusal and "call_cost_above_bound" in json.loads(refusal) for _, refusal in rows):
                    raise CostGateClosed(["call_cost_above_bound"], "before the call")

                kind = adapter_kind(self.adapter)
                if kind == "provider":
                    # If the worker dies after the call, its cost is uncertain.
                    # Leave the reservation so neither a retry nor a new call can spend.
                    db.execute("INSERT INTO calls (id, fingerprint) VALUES (?, ?)", (call_id, fingerprint))

                meter = MeteredModelPort(self.adapter, policy=self.policy)
                meter.usage.extend(usage)
                try:
                    reply = meter.call(role, request, call_id=call_id, slot=slot)
                except CostGateClosed as error:
                    if error.usage is not None:
                        self.record(db, call_id, fingerprint, error.usage, error.call, error.codes)
                    raise

                if kind == "provider" and reply.usage.cost.amount > self.max_call_cost.amount:
                    codes = ["call_cost_above_bound"]
                    self.record(db, call_id, fingerprint, reply.usage, reply.call, codes)
                    raise CostGateClosed(codes, "after the call", call=reply.call, usage=reply.usage)

                self.record(db, call_id, fingerprint, reply.usage, reply)
                return reply

    def admit(self, usage: list[UsageRecord]) -> None:
        kind = adapter_kind(self.adapter)
        spent = sum((row.cost.amount for row in usage if row.cost.amount is not None), Decimal(0))
        # The same per-run policy now covers the whole stage.
        codes = check_preflight(kind, self.policy, run_spent=spent, month_spent=spent)
        if usage:
            codes.extend(check_run_gate(kind, self.policy, usage))
        if kind == "provider" and not codes:
            bound = self.max_call_cost
            if not bound:
                codes.append("call_cost_bound_unset")
            elif any(bound.currency != cap.currency for cap in
                     (self.policy.per_run_cap, self.policy.monthly_cap)):
                codes.append("currency_mismatch")
            elif spent + bound.amount > min(self.policy.per_run_cap.amount, self.policy.monthly_cap.amount):
                codes.append("projected_cost_above_ceiling")
        if codes:
            raise CostGateClosed(set(codes), "before the call")

    @staticmethod
    def record(db, call_id, fingerprint, usage, response, codes=None) -> None:
        db.execute(
            "INSERT OR REPLACE INTO calls VALUES (?, ?, ?, ?, ?)",
            (call_id, fingerprint, usage.model_dump_json(), response.model_dump_json(),
             json.dumps(codes) if codes else None),
        )
