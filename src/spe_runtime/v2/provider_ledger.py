"""Persistent admission and reply reuse for configured model providers."""

import argparse
import fcntl
import json
import re
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from copy import copy
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import Field

from ..contracts import canonical, digest
from . import edition_progress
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
from .private_context import coaching_fields
from .provider_concurrency import (
    WaitForProvider,
    check_dispatch_deadline,
    live_provider_lease,
    new_provider_lease,
    parallel_lane,
    ready_reservations,
    wait_for_provider,
)
from .provider_routing import Positive, ProviderRoute, RoutedAdapter, prompt_for, usage_for
from .skeleton import DESK_TIMEOUT, DESKS

REPLACEMENT_PREFIX = "authorized-replacement:"
DISCOVERY_CALL = re.compile(r"[0-9a-f]{64}:choose_discovery_searches")
SCOUT_CALL = re.compile(r"s13a:[0-9a-f]{64}")


_supervision = ContextVar("spe_qualified_supervision", default=None)


@contextmanager
def capture_supervision(*, scope, admission, run_id, activity_id, stage, step, cycle, policy, resume_proposal=None):
    """Installed by the qualified activity wrapper, never populated from model output."""
    binding = {
        "scope": scope, "admission": admission, "run_id": run_id, "activity_id": activity_id,
        "stage": stage, "step": step, "cycle": cycle, "policy": policy,
    }
    notices = []
    token = _supervision.set((binding, notices, resume_proposal))
    try:
        yield notices
    finally:
        _supervision.reset(token)


def supervisor_terms(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='standing_supervisor'").fetchone():
        return None
    return db.execute("SELECT policy,terms FROM standing_supervisor WHERE singleton=1").fetchone()


def supervisor_binding(db, scope, scopes, call, route):
    current = _supervision.get()
    if not current or scope not in scopes or call.slot != "primary":
        return None
    binding = current[0]
    if binding["scope"] != scope or not binding["cycle"]:
        return None
    enrolled = supervisor_terms(db)
    if enrolled is None or enrolled[0] != binding["policy"]:
        return None
    terms = json.loads(enrolled[1])
    if (route.transport not in {"codex", "claude"} or route.price_pin is not None
            or call.role not in terms["roles"] or route.model_dump(mode="json") != terms["route"]):
        return None
    return current


def supervisor_request(db, capture, kind, call, fingerprint, route, *, input_bytes=None, receipt=None, usage=None):
    binding, notices, resume_proposal = capture
    evidence = {
        "role": call.role, "input_bytes": input_bytes, "soft_bytes": route.max_input_bytes,
        "hard_input_tokens": route.max_input_tokens, "output_limit": route.max_output_tokens,
        "reserved_tokens": route.max_tokens, "measured_input": usage.input_tokens if usage else None,
        "measured_output": usage.output_tokens if usage else None, "receipt": receipt,
    }
    values = (binding["scope"], call.call_id, kind, fingerprint, canonical(binding), canonical(evidence))
    ident = digest(values)
    db.execute("INSERT OR IGNORE INTO supervisor_requests VALUES(?,?,?,?,?,?,?)", (ident, *values))
    prior = db.execute("SELECT id FROM supervisor_requests WHERE scope=? AND call_id=? AND kind=?",
                       values[:3]).fetchone()
    if prior != (ident,):
        return False
    decision = db.execute("SELECT status FROM supervisor_decisions WHERE request=?", (ident,)).fetchone()
    if decision is None and ident not in notices:
        notices.append(ident)
    return decision == ("approved",) and resume_proposal == ident


def check_supervised_dispatch(db, scope, call_id, fingerprint, input_bytes):
    current = _supervision.get()
    resume = current[2] if current else None
    if not supervisor_terms(db):
        if resume:
            raise CostGateClosed(["supervisor_resume_mismatch"], "before the call")
        return
    prior = db.execute("""SELECT r.id,r.fingerprint,r.binding,r.evidence,d.status
                          FROM supervisor_requests r LEFT JOIN supervisor_decisions d ON d.request=r.id
                         WHERE r.scope=? AND r.call_id=? AND r.kind='soft_input'""", (scope, call_id)).fetchone()
    if resume:
        if (not prior or prior[0] != resume or prior[1] != fingerprint or prior[2] != canonical(current[0])
                or json.loads(prior[3])["input_bytes"] != input_bytes or prior[4] != "approved"):
            raise CostGateClosed(["supervisor_resume_mismatch"], "before the call")
    elif prior and (prior[1] != fingerprint or not current or prior[2] != canonical(current[0])):
        raise CostGateClosed(["supervisor_resume_mismatch"], "before the call")


class Budget(Closed):
    stage_tokens: Positive
    monthly_tokens: Positive
    edition_tokens: Positive | None = Field(default=None, exclude_if=lambda value: value is None)
    stage_cost: CostCeiling | None = None
    monthly_cost: CostCeiling | None = None


class ProviderLedger:
    """One local file and lock for all stages, runs and worker processes on the holder."""

    def __init__(self, path: Path, adapter: RoutedAdapter, budget: Budget, *, clock=None):
        self.path = path
        self.adapter = adapter
        self.budget = budget
        self.edition_scopes = ()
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
                CREATE TABLE IF NOT EXISTS provider_reservations(
                    scope TEXT NOT NULL, id TEXT NOT NULL, tokens INTEGER NOT NULL CHECK(tokens>0),
                    lease TEXT NOT NULL UNIQUE, lane TEXT NOT NULL, PRIMARY KEY(scope,id)
                );
                CREATE TABLE IF NOT EXISTS research_replacements(
                    scope TEXT NOT NULL, original_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    month TEXT NOT NULL, reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens>0),
                    replacement_id TEXT NOT NULL UNIQUE, PRIMARY KEY(scope,original_id)
                );
            """)

    def connect(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=15)

    def for_edition(self, scopes):
        """A view of the existing ledger, including calls made before the edition cap was enabled."""
        if len(scopes) != 3 or len(set(scopes)) != 3:
            raise ValueError("An edition requires three distinct workflow scopes.")
        ledger = copy(self)
        ledger.edition_scopes = tuple(scopes)
        return ledger

    def scoped(self, scope: str):
        return StagePort(self, scope)

    def authorize_research_replacement(self, scope, call_id, fingerprint, month, reserve_tokens, *,
                                       opportunity=None, namespace=None):
        """Local operator command only. An existing approval is never amended or replenished."""
        role = "desk_analyst"
        if opportunity is not None:
            capability_admission(self.path.parent, namespace, scope, call_id, opportunity)
            role = "capability_scout"
        elif not DISCOVERY_CALL.fullmatch(call_id):
            raise ValueError("This discovery replacement does not match a supported subscription research call.")
        route = self.adapter.routing.route(role, "primary")
        if (not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or self.clock().astimezone(UTC).strftime("%Y-%m") != month
                or route.transport not in {"codex", "claude"} or route.input_per_million is not None
                or reserve_tokens != route.max_tokens):
            raise ValueError("The requested replacement does not match a current subscription research allowance.")
        replacement_id = REPLACEMENT_PREFIX + digest([scope, call_id, fingerprint, month])
        terms = (scope, call_id, fingerprint, month, reserve_tokens, replacement_id)
        with self.path.with_suffix(".lock").open("ab") as lock, closing(self.connect()) as db:
            fcntl.flock(lock, fcntl.LOCK_EX)
            physical = db.execute("SELECT lease FROM provider_reservations WHERE scope=? AND id=?",
                                  (scope, call_id)).fetchone()
            if physical:
                with live_provider_lease(self.path, physical[0]) as active:
                    if active is not None:
                        raise ValueError("The named provider call is still active.")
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

    def call(self, scope: str, role: str, request: dict, *, call_id: str, slot: Slot,
             require_replacement: str | None = None) -> MeteredReply:
        deadline = time.monotonic() + len(DESKS) * (DESK_TIMEOUT.total_seconds() + 30)
        while True:
            try:
                return self._call(scope, role, request, call_id, slot, require_replacement, deadline)
            except WaitForProvider as wait:
                wait_for_provider(self.path, wait.args[0], deadline)

    def _call(self, scope, role, request, call_id, slot, require_replacement, deadline):
        if call_id.startswith(REPLACEMENT_PREFIX):
            raise ValueError("Replacement IDs are reserved for the ledger.")
        route = self.adapter.routing.route(role, slot)
        call = ModelCall(call_id=call_id, role=role, slot=slot, model=route.model, input_digest=input_digest(request))
        bound = digest({"call": call.model_dump(mode="json"), "route": route.model_dump(mode="json")})
        lane = parallel_lane(route, role, slot, request)
        with self.path.with_suffix(".lock").open("ab") as lock, closing(self.connect()) as db, ExitStack() as leases:
            fcntl.flock(lock, fcntl.LOCK_EX)
            month = self.clock().astimezone(UTC).strftime("%Y-%m")
            prior = db.execute(
                "SELECT fingerprint,reply,refusal,month,unit,usage FROM provider_calls WHERE scope=? AND id=?",
                (scope, call_id),
            ).fetchone()
            if require_replacement is not None and (
                bound != require_replacement or prior is None or prior[1] is not None
            ):
                raise CostGateClosed(["expected_original_uncertainty_missing"], "before the call")
            if prior:
                if prior[0] != bound:
                    raise CallIdConflict(f"call_id_conflict: {call_id}")
                if prior[1] is not None:
                    return self.checked_reply(db, scope, MeteredReply.model_validate_json(prior[1]), prior[2])
                physical = db.execute("SELECT lease FROM provider_reservations WHERE scope=? AND id=?",
                                      (scope, call_id)).fetchone()
                if physical:
                    with live_provider_lease(self.path, physical[0]) as active:
                        if active is not None:
                            raise WaitForProvider(physical[0])
                terms = db.execute(
                    "SELECT month,reserved_tokens,replacement_id FROM research_replacements "
                    "WHERE scope=? AND original_id=? AND fingerprint=?", (scope, call_id, bound),
                ).fetchone()
                supported = ((role == "desk_analyst" and DISCOVERY_CALL.fullmatch(call_id)
                              and request.get("task") == "choose_discovery_searches")
                             or (role == "capability_scout" and SCOUT_CALL.fullmatch(call_id)))
                if (terms is None or prior[2:] != (None, terms[0], "tokens", None)
                        or not supported or slot != "primary"
                        or route.transport not in {"codex", "claude"} or route.input_per_million is not None
                        or terms[1] != route.max_tokens):
                    raise CostGateClosed(["call_outcome_unknown"], "before the call")
                lane = None  # The one approved replacement must finish before sibling calls.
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
                    return self.checked_reply(db, scope, MeteredReply.model_validate_json(previous[1]), previous[2])
                if terms[0] != month:
                    raise CostGateClosed(["replacement_month_expired"], "before the call")

            if not self.adapter.enabled:
                raise AdapterNotConfigured("live model invocation is disabled")

            input_bytes = len(prompt_for(request).encode())
            check_supervised_dispatch(db, scope, call_id, bound, input_bytes)
            soft_capture = None
            if input_bytes > min(route.max_input_bytes, route.max_input_tokens):
                soft_capture = supervisor_binding(db, scope, self.edition_scopes, call, route)
                if input_bytes > route.max_input_tokens or not soft_capture or call_id.startswith(REPLACEMENT_PREFIX):
                    raise CostGateClosed(["input_above_configured_bound"], "before the call")

            # Hold the full original exposure. Only the exact replacement can run
            # before it succeeds. A second ambiguous attempt still blocks every new call.
            pending = ready_reservations(self.path, db, scope, call_id, lane, month)
            estimate = route.cost_at(route.max_input_tokens, route.max_output_tokens)
            unit = "currency:" + estimate.currency if estimate is not None else "tokens"
            self.admit_with_active(db, scope, call_id, month, unit, estimate, route.max_tokens, pending)
            check_dispatch_deadline(deadline)
            if soft_capture and not supervisor_request(db, soft_capture, "soft_input", call, bound, route,
                                                        input_bytes=input_bytes):
                raise CostGateClosed(["input_above_configured_bound"], "before the call")
            # If it dies here or after sending a request, never retry unknown spend.
            lease = leases.enter_context(new_provider_lease(self.path)) if lane is not None else None
            db.execute("BEGIN IMMEDIATE")
            with db:
                reservation = db.execute("INSERT INTO provider_calls VALUES (?,?,?,?,?,NULL,NULL,NULL)",
                                         (scope, call_id, month, bound, unit))
                if lease:
                    db.execute("INSERT INTO provider_reservations VALUES (?,?,?,?,?)",
                               (scope, call_id, route.max_tokens, lease, lane))
            edition_progress.provider(scope, reservation.lastrowid, role, request, active=True)
            if lease:
                fcntl.flock(lock, fcntl.LOCK_UN)
            try:
                try:
                    result = self.adapter.invoke(call, request)
                finally:
                    if lease:
                        fcntl.flock(lock, fcntl.LOCK_EX)
            except Exception as exc:
                edition_progress.provider(scope, reservation.lastrowid, role, request, active=False,
                                          reason=edition_progress.failure(exc))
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
            return self.checked_reply(db, scope, reply, refusal)

    def checked_reply(self, db, scope, reply, refusal):
        if (refusal == "provider_usage_above_bound" and scope in self.edition_scopes
                and accepted_measured_output(db, scope, reply.call.call_id, requesting_scope=scope)):
            return reply
        if refusal == "provider_usage_above_bound":
            route = self.adapter.routing.route(reply.call.role, reply.call.slot)
            capture = supervisor_binding(db, scope, self.edition_scopes, reply.call, route)
            if capture:
                enrolled = supervisor_terms(db)
                stored = measured_output_evidence(db, scope, reply.call.call_id, enrolled[1])
                if stored:
                    supervisor_request(db, capture, "measured_output", reply.call, stored[0], route,
                                       receipt=stored[1], usage=reply.usage.tokens)
        return checked(reply, refusal)

    def usage_rows(self, db, scope, month, call_id):
        scopes = self.edition_scopes or (scope, scope, scope)
        rows = db.execute("""
                SELECT c.scope,c.month,c.unit,c.usage,c.refusal,
                       CASE WHEN (c.scope=? AND a.replacement_id=?) OR r.reply IS NOT NULL
                            THEN a.reserved_tokens END,c.id
                  FROM provider_calls c LEFT JOIN research_replacements a
                    ON a.scope=c.scope AND a.original_id=c.id AND a.fingerprint=c.fingerprint
                   AND a.month=c.month AND c.unit='tokens' AND c.usage IS NULL AND c.reply IS NULL
                  LEFT JOIN provider_calls r ON r.scope=a.scope AND r.id=a.replacement_id
                 WHERE c.scope IN (?,?,?) OR c.month=? OR c.usage IS NULL OR c.refusal IS NOT NULL
            """, (scope, call_id, *scopes, month)).fetchall()

        # A reconciled past debit remains fully measured in every subsequent budget.
        # Only the original edition owns the exception for its own reply.
        return [(owner, when, unit, usage, None if refusal == "provider_usage_above_bound"
                 and accepted_measured_output(db, owner, ident, requesting_scope=owner) else refusal, held, ident)
                for owner, when, unit, usage, refusal, held, ident in rows]

    def admit_with_active(self, db, scope, call_id, month, unit, estimate, token_bound, pending, *, accept_measured=False):
        rows = []
        for owner, when, currency, usage, refusal, held, key in self.usage_rows(db, scope, month, call_id):
            if accept_measured and (owner, key) == (scope, call_id):
                refusal = None  # Only the separately verified, already charged physical response.
            held = pending.get((owner, key), (held, None))[0]
            rows.append((owner, when, currency, usage, refusal, held, key))
        try:
            self.admit(scope, month, unit, estimate, token_bound, rows)
        except CostGateClosed as error:
            if not pending or error.codes != ["projected_usage_above_ceiling"]:
                raise
            settled = [row for row in rows if (row[0], row[6]) not in pending]
            self.admit(scope, month, unit, estimate, token_bound, settled)
            raise WaitForProvider(next(iter(pending.values()))[1]) from None

    def admit(self, scope, month, unit, estimate, token_bound, rows):
        if any((usage is None and held is None) or refusal for _, _, _, usage, refusal, held, _ in rows):
            raise CostGateClosed(["previous_usage_unresolved_or_above_bound"], "before the call")
        edition_cap = self.budget.edition_tokens
        if edition_cap is not None and (scope not in self.edition_scopes or estimate is not None):
            raise CostGateClosed(["edition_requires_bound_token_route"], "before the call")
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

        stage_used = monthly_used = edition_used = Decimal(0)
        for previous_scope, previous_month, previous_unit, raw, _, held, _ in rows:
            if previous_unit != unit and edition_cap is None:
                continue
            if held is not None:
                used = held
            else:
                record = UsageRecord.model_validate_json(raw)
                used = (record.tokens.input_tokens + record.tokens.output_tokens
                        if estimate is None else record.cost.amount)
            if edition_cap is not None and previous_scope in self.edition_scopes:
                edition_used += used
            if previous_scope == scope:
                stage_used += used
            if previous_month == month:
                monthly_used += used
        if (stage_used + projected > stage_cap or monthly_used + projected > monthly_cap
                or (edition_cap is not None and edition_used + projected > edition_cap)):
            raise CostGateClosed(["projected_usage_above_ceiling"], "before the call")


def accepted_measured_output(db, scope, call_id, *, requesting_scope):
    """Recognize an enrolled edition's exact stored physical debit. Never authorize another send."""
    if requesting_scope != scope:
        return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='edition_output_rules'").fetchone():
        row = db.execute("SELECT terms FROM edition_output_rules WHERE scope=?", (scope,)).fetchone()
        if row and measured_output_evidence(db, scope, call_id, row[0]):
            return True
    enrolled = supervisor_terms(db)
    if not enrolled:
        return False
    decision = db.execute("""
        SELECT r.fingerprint,r.evidence FROM supervisor_requests r JOIN supervisor_decisions d ON d.request=r.id
         WHERE r.scope=? AND r.call_id=? AND r.kind='measured_output' AND d.status='approved'
    """, (scope, call_id)).fetchone()
    return bool(decision and measured_output_evidence(db, scope, call_id, enrolled[1]) ==
                (decision[0], json.loads(decision[1])["receipt"]))


def measured_output_evidence(db, scope, call_id, terms):
    """Verify the existing physical call, its metering and original reservation independently of authority."""
    row = db.execute("""
        SELECT c.fingerprint,c.month,c.usage,c.reply,p.tokens
          FROM provider_calls c LEFT JOIN provider_reservations p ON (p.scope,p.id)=(c.scope,c.id)
         WHERE c.scope=? AND c.id=? AND c.unit='tokens' AND c.refusal='provider_usage_above_bound'
           AND c.reply IS NOT NULL AND c.usage IS NOT NULL
    """, (scope, call_id)).fetchone()
    if row is None:
        return None
    fingerprint, month, raw_usage, raw_reply, physical = row
    evidence = (fingerprint, digest([scope, call_id, *row]))
    try:
        terms = json.loads(terms)
        role_route = ProviderRoute.model_validate_json(json.dumps(terms["route"]))
        reply = MeteredReply.model_validate_json(raw_reply)
        observed = UsageRecord.model_validate_json(raw_usage)
        call, tokens = reply.call, observed.tokens
        if (call.call_id != call_id or call.slot != "primary" or call.role not in terms["roles"]
                or call.model != role_route.model or role_route.transport not in {"codex", "claude"}
                or role_route.price_pin is not None or role_route.input_per_million is not None
                or tokens.state != "measured" or reply.usage != observed
                or observed != usage_for(call, role_route, (tokens.input_tokens, tokens.output_tokens))
                or digest({"call": call.model_dump(mode="json"), "route": role_route.model_dump(mode="json")}) != fingerprint):
            return None
        # The original call fingerprint binds the full route used for admission, including both ceilings.
        limit = role_route.max_tokens
        if (physical is not None and physical != limit) or not (
            tokens.input_tokens <= role_route.max_input_tokens and tokens.output_tokens > role_route.max_output_tokens
            and tokens.input_tokens + tokens.output_tokens <= limit
        ):
            return None
        if not call_id.startswith(REPLACEMENT_PREFIX):
            return evidence
        original = db.execute("""
            SELECT a.original_id,a.fingerprint FROM research_replacements a JOIN provider_calls c
              ON (c.scope,c.id,c.fingerprint,c.month)=(a.scope,a.original_id,a.fingerprint,a.month)
             WHERE a.scope=? AND a.replacement_id=? AND a.month=? AND a.reserved_tokens=?
               AND c.unit='tokens' AND c.usage IS NULL AND c.reply IS NULL AND c.refusal IS NULL
        """, (scope, call_id, month, limit)).fetchone()
        if not original:
            return None
        ident, original_fingerprint = original
        valid = (call_id == REPLACEMENT_PREFIX + digest([scope, ident, original_fingerprint, month])
                and original_fingerprint == digest({"call": call.model_copy(update={"call_id": ident}).model_dump(mode="json"),
                                                    "route": role_route.model_dump(mode="json")}))
        return evidence if valid else None
    except (ValueError, TypeError, KeyError):
        return None


def checked(reply, refusal):
    if refusal is not None:
        raise CostGateClosed([refusal], "after the call", call=reply.call, usage=reply.usage)
    return reply


class StagePort:
    def __init__(self, ledger: ProviderLedger, scope: str):
        self.ledger = ledger
        self.scope = scope
        self.role_coaching = {}
        self.after_role = None

    def coached_request(self, role, request):
        return {**request, **coaching_fields(self.role_coaching.get(role))}

    def call(self, role: str, request: dict, *, call_id: str, slot: Slot = "primary") -> MeteredReply:
        request = self.coached_request(role, request)
        reply = self.ledger.call(self.scope, role, request, call_id=call_id, slot=slot)
        if self.after_role:
            self.after_role(role=role, call_id=call_id, request=request, reply=reply)
        return reply


def capability_admission(state, namespace, scope, call_id, admission_pin):
    """Resolve a local operator's exact pre-existing capability reservation and signed parent."""
    from .knowledge import EditionDecision
    from .qualified_worker import OpportunityAdmission, load_admission, workflow_identity

    if not re.fullmatch(r"[0-9a-f]{64}", admission_pin):
        raise ValueError("Invalid Opportunity admission digest.")
    current = json.loads((state / "current.json").read_bytes())
    manifest = load_admission(state, admission_pin)
    if (not isinstance(manifest, OpportunityAdmission) or manifest.cycle_id != current["cycle"]
            or current.get("stages", {}).get("opportunity") != admission_pin
            or manifest.private_context is None or manifest.private_context.model_dump() != current.get("private_context")
            or workflow_identity(namespace, "opportunity", manifest.context) != scope
            or call_id != "s13a:" + digest([manifest.context.run_id, "capability_scout", "opportunity", 1])
            or manifest.edition.edition != manifest.bundle.world.edition
            or json.loads((state / "approved-edition.json").read_bytes()) != manifest.edition.edition.model_dump()):
        raise ValueError("The original Capability call is not bound to this current signed edition.")
    source = load_admission(state, current["stages"]["knowledge"])
    if source.kind != "knowledge" or source.cycle_id != manifest.cycle_id or source.private_context != manifest.private_context:
        raise ValueError("Knowledge and Opportunity belong to different admissions.")
    signed_scope = workflow_identity(namespace, "knowledge", source.context)
    with closing(sqlite3.connect((state / "activity-journal.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        decisions = db.execute("SELECT body FROM edition_decisions WHERE workflow=?", (signed_scope,))
        for (body,) in decisions:
            signed = EditionDecision.model_validate_json(body)
            if (signed.decision.value in {"approve", "change"} and signed.approved_digest == manifest.edition.edition.sha256
                    and signed.artifact.pin == manifest.edition.edition
                    and signed.artifact.review == manifest.bundle.world.review
                    and signed.receipt_digest == manifest.bundle.world.review.sha256):
                return manifest
    raise ValueError("The accepted Knowledge receipt does not match the current Opportunity.")


def main(argv=None):
    from .runtime_config import RuntimeConfig, parse_private_document

    parser = argparse.ArgumentParser(description="Record one operator-approved subscription research replacement.")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--opportunity-admission", help="Bind a Capability replacement to its signed Knowledge parent.")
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
    print(ledger.authorize_research_replacement(
        args.scope, args.call_id, args.fingerprint, args.month, args.reserve_tokens,
        opportunity=args.opportunity_admission, namespace=config.server.namespace,
    ))


if __name__ == "__main__":
    main()
