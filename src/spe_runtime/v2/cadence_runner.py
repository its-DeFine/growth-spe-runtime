"""S19 standalone cadence runner: design and a DISABLED implementation (engineering/S19.md).

This is the runtime's own runner for W1 (knowledge), W2 (opportunities) and the plan
cadence (PL-1). It is never a host agent's scheduler, and it does not use the legacy
``schedule.py`` (host desired state) or ``cadence_host.py``.

What it does: given a clock value, it computes the due slot of each workload, decides
``run`` or a skip reason, and (only when enabled) calls an injected ``WorkloadPort`` once per
admitted slot. What it does not do: create a timer, cron entry, systemd unit or any host
job; start a process; sleep; read the wall clock. The host wake-up (timer) is a Q4 item for
the final-host custodian. ``enabled`` is ``False`` by default and ``run_due`` refuses then.

Slots are anchored elapsed intervals (anchor + k * cycle), never cron day-of-month ``*/3``.
Missed slots are skipped and counted (C7 default ``skip_record``); there is no catch-up.
PL-1 (owner decision): the plan runs every 3-day cycle when something changed.
"Something changed" = the input digest differs from the digest of the last completed plan.
A plan slot follows W2 and reads its input only after that W2 slot completes.
An unknown input digest is not a change: the slot is skipped with ``input_unknown``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from pydantic import Field

from ..contracts import digest
from .contracts import Closed, Time

Workload = Literal["knowledge", "opportunities", "plan"]
WORKLOADS: tuple[Workload, ...] = ("knowledge", "opportunities", "plan")
Decision = Literal["run", "not_due", "already_ran", "skip_unchanged", "input_unknown"]
SCHEMA = "spe.cadence.v1"


class CadenceSettings(Closed):
    """Runner settings. Defaults: disabled; W1 24 h and W2 72 h as built; plan 72 h (PL-1)."""

    enabled: bool = False
    anchor: Time
    knowledge_hours: int = Field(default=24, gt=0)
    opportunities_hours: int = Field(default=72, gt=0)
    plan_hours: int = Field(default=72, gt=0)  # retained for saved settings; W2 governs PL-1
    only_when_changed: tuple[Workload, ...] = ("plan",)

    def hours(self, workload: Workload) -> int:
        return {
            "knowledge": self.knowledge_hours,
            "opportunities": self.opportunities_hours,
            "plan": self.opportunities_hours,
        }[workload]


class PlannedRun(Closed):
    workload: Workload
    decision: Decision
    slot_index: int | None
    due_at: Time | None
    slot_key: str | None
    missed_slots_skipped: int = 0
    fixture_clock_only: bool = True


class RunnerReceipt(Closed):
    workload: Workload
    slot_key: str
    due_at: Time
    state: Literal["completed", "failed"]
    exit: int | None


class RunnerDisabled(PermissionError):
    pass


class WorkloadPort(Protocol):
    """Starts one workload run in process (a LangGraph invoke). Returns an exit code."""

    def run(self, workload: Workload, slot_key: str, due_at: datetime) -> int: ...


@dataclass
class RunLedger:
    """Durable in the final design (unique slot key in SQLite); in memory on fixtures."""

    admitted: dict[str, RunnerReceipt | None] = field(default_factory=dict)
    last_slot: dict[str, int] = field(default_factory=dict)
    last_input: dict[str, str] = field(default_factory=dict)
    unchanged_plan_slots: set[str] = field(default_factory=set)


def slot(settings: CadenceSettings, workload: Workload, now: datetime) -> tuple[int, datetime, str] | None:
    hours = settings.hours(workload)
    elapsed = now - settings.anchor
    if elapsed < timedelta(0):
        return None
    index = int(elapsed.total_seconds() // (hours * 3600))
    due = settings.anchor + timedelta(hours=index * hours)
    key = digest([SCHEMA, workload, settings.anchor.isoformat(), hours, index])
    return index, due, key


def dry_run(
    settings: CadenceSettings,
    now: datetime,
    ledger: RunLedger,
    input_digests: Mapping[str, str | None],
) -> tuple[PlannedRun, ...]:
    """Pure: the decision per workload at ``now``. Works while the runner is disabled."""
    plans = []
    for workload in WORKLOADS:
        found = slot(settings, workload, now)
        if found is None:
            plans.append(
                PlannedRun(workload=workload, decision="not_due", slot_index=None, due_at=None, slot_key=None)
            )
            continue
        index, due, key = found
        last = ledger.last_slot.get(workload)
        missed = max(0, index - last - 1) if last is not None else 0
        current = input_digests.get(workload)
        decision: Decision = "run"
        if key in ledger.admitted:
            decision = "already_ran"
            missed = 0
        elif workload == "plan" and key in ledger.unchanged_plan_slots:
            decision = "skip_unchanged"
            missed = 0
        elif workload == "plan" or workload in settings.only_when_changed:
            if current is None:
                decision = "input_unknown"
            elif ledger.last_input.get(workload) == current:
                decision = "skip_unchanged"
        plans.append(
            PlannedRun(
                workload=workload,
                decision=decision,
                slot_index=index,
                due_at=due,
                slot_key=key,
                missed_slots_skipped=missed,
            )
        )
    return tuple(plans)


def run_due(
    settings: CadenceSettings,
    now: datetime,
    ledger: RunLedger,
    input_digests: Mapping[str, str | None],
    port: WorkloadPort,
    *,
    read_plan_input: Callable[[RunnerReceipt], str | None] | None = None,
) -> list[RunnerReceipt]:
    """Admit and run each due workload once. Refuses while ``enabled`` is False (default)."""
    if not settings.enabled:
        raise RunnerDisabled("cadence runner disabled (default); enabling is a host decision (Q4)")
    receipts = []
    for workload in WORKLOADS:
        # Re-evaluate after W2; the preview mapping cannot authorize a plan.
        current_inputs = input_digests
        if workload == "plan":
            w2 = slot(settings, "opportunities", now)
            completed = ledger.admitted.get(w2[2]) if w2 else None
            if (
                completed is None
                or completed.state != "completed"
                or read_plan_input is None
                or ledger.last_slot.get("plan", -1) >= w2[0]
            ):
                continue
            current_inputs = {"plan": read_plan_input(completed)}
        plan = next(p for p in dry_run(settings, now, ledger, current_inputs) if p.workload == workload)
        if workload == "plan" and plan.decision == "skip_unchanged":
            assert plan.slot_index is not None and plan.slot_key is not None
            ledger.last_slot[workload] = plan.slot_index
            ledger.unchanged_plan_slots.add(plan.slot_key)
        if plan.decision != "run":
            continue
        assert plan.slot_key is not None and plan.due_at is not None and plan.slot_index is not None
        # admission before the call: a crash leaves an admitted slot with no receipt,
        # which means reconcile, never repeat (C7).
        ledger.admitted[plan.slot_key] = None
        ledger.last_slot[plan.workload] = plan.slot_index
        current = current_inputs.get(plan.workload)
        if current is not None and workload != "plan":
            ledger.last_input[plan.workload] = current
        try:
            code = port.run(plan.workload, plan.slot_key, plan.due_at)
            receipt = RunnerReceipt(
                workload=plan.workload,
                slot_key=plan.slot_key,
                due_at=plan.due_at,
                state="completed" if code == 0 else "failed",
                exit=code,
            )
        except Exception:  # noqa: BLE001 - a workload failure is recorded; other workloads proceed (C7)
            receipt = RunnerReceipt(
                workload=plan.workload, slot_key=plan.slot_key, due_at=plan.due_at, state="failed", exit=None
            )
        ledger.admitted[plan.slot_key] = receipt
        if workload == "plan" and receipt.state == "completed" and current is not None:
            ledger.last_input[workload] = current
        receipts.append(receipt)
    return receipts
