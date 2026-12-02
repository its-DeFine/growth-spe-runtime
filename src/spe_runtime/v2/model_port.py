"""S11 model port: role table, offline fixture adapter, usage ledger and cost gate.

Every model node reaches a model only through ``MeteredModelPort`` (it satisfies
``skeleton.ModelPort``). The port resolves the role in the versioned role table, runs the
cost gate before the call, calls one adapter, records a ``UsageRecord`` (S6) for the call,
and runs the cost gate again after the call.

SPE-17 (model and budget policy) is open. So every model name is ``unset``, both caps are
unset, and the only adapter that can answer is the offline fixture adapter. A provider
adapter raises unless it is explicitly configured, and nothing configures one. A missing
fixture raises; there is no default output. The runtime needs no host agent (S31): this module
does not import or call it (owner requirement, 27 Nov 2026).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal, Protocol

from pydantic import AfterValidator, TypeAdapter, model_validator

from ..contracts import digest
from .contracts import ID, Closed, Hash, NonNegInt, Pin
from .evaluation import CostCeiling, CostUsage, TokenUsage, UsageRecord, check_cost_gate

# ---------------------------------------------------------------- role table (data)
UNSET = "unset"
SET_BY = "SPE-17"
Slot = Literal["primary", "fallback"]

ROLE_TABLE_DATA: dict[str, Any] = {
    "version": "s11-1",
    "set_by": SET_BY,
    "note": "Model names and caps are set by SPE-17. Until then every slot is unset.",
    "roles": [
        {"role": "scout", "purpose": "find candidates in public sources"},
        {"role": "buyer_scout", "purpose": "discover: buyer-side scout (skeleton node)"},
        {"role": "capability_scout", "purpose": "discover: capability scout (skeleton node)"},
        {"role": "market_transfer_scout", "purpose": "discover: market-transfer scout (skeleton node)"},
        {"role": "synthesis_editor", "purpose": "discover: shortlist from the scouts"},
        {"role": "challenger", "purpose": "argue against a candidate or claim"},
        {"role": "desk_analyst", "purpose": "one Knowledge desk, scoped analysis"},
        {"role": "analyst", "purpose": "desk graph analyst node (skeleton name of desk_analyst)"},
        {"role": "diagnose", "purpose": "incentive fit: diagnose the gap"},
        {"role": "compare", "purpose": "incentive fit: compare options"},
        {"role": "demand_reviewer", "purpose": "evaluate: demand check"},
        {"role": "delivery_reviewer", "purpose": "evaluate: delivery check"},
        {"role": "plan_writer", "purpose": "write the plan (S29)"},
        {"role": "statement_structurer", "purpose": "structure an operator statement (S13)"},
        {
            "role": "reviewer",
            "purpose": "in-graph reviewer agent node before the human final-review interrupt (S31)",
        },
    ],
}


class ModelSlot(Closed):
    model: ID
    set_by: ID


class RoleSpec(Closed):
    role: ID
    purpose: str
    primary: ModelSlot
    fallback: ModelSlot


class RoleTable(Closed):
    version: ID
    set_by: ID
    note: str
    roles: tuple[RoleSpec, ...]

    @model_validator(mode="after")
    def _unique(self) -> RoleTable:
        names = [r.role for r in self.roles]
        if len(names) != len(set(names)):
            raise ValueError("role names are unique")
        return self

    def spec(self, role: str) -> RoleSpec:
        for r in self.roles:
            if r.role == role:
                return r
        raise UnknownRole(role)


def load_role_table(data: Mapping[str, Any] = ROLE_TABLE_DATA) -> RoleTable:
    """Build the table; a role without explicit slots gets unset primary and fallback slots."""
    unset = {"model": UNSET, "set_by": data["set_by"]}
    roles = [{"primary": dict(unset), "fallback": dict(unset)} | dict(r) for r in data["roles"]]
    return RoleTable.model_validate_json(json.dumps({**data, "roles": roles}))


ROLE_TABLE = load_role_table()


# ---------------------------------------------------------------- errors
class ModelPortError(RuntimeError):
    """Base: the port refused or could not answer. Never a silent default."""


class UnknownRole(ModelPortError):
    pass


class FixtureMissing(ModelPortError):
    pass


class AdapterNotConfigured(ModelPortError):
    pass


class CallIdConflict(ModelPortError):
    code = "call_id_conflict"


class CostGateClosed(ModelPortError):
    def __init__(
        self,
        codes: Iterable[str],
        where: str,
        *,
        call: ModelCall | None = None,
        usage: UsageRecord | None = None,
    ) -> None:
        self.codes = sorted(codes)
        self.where = where
        self.call = call
        self.usage = usage
        super().__init__(f"cost gate closed {where}: {', '.join(self.codes)}")


# ---------------------------------------------------------------- calls and adapters
AdapterKind = Literal["fixture", "provider"]


def input_digest(request: Mapping[str, Any]) -> str:
    return digest(dict(request))


def _without_whitespace(value: str) -> str:
    if any(char.isspace() for char in value):
        raise ValueError("call_id must not contain whitespace")
    return value


StableCallId = Annotated[ID, AfterValidator(_without_whitespace)]
_CALL_ID = TypeAdapter(StableCallId, config={"strict": True})


class ModelCall(Closed):
    call_id: ID
    role: ID
    slot: Slot
    model: ID
    input_digest: Hash


class MeteredReply(Closed):
    call: ModelCall
    output: dict[str, Any]
    usage: UsageRecord


class MeteredCallPort(Protocol):
    def call(
        self, role: str, request: Mapping[str, Any], *, call_id: str, slot: Slot = "primary"
    ) -> MeteredReply: ...


class ModelReply(Closed):
    output: dict[str, Any]
    usage: UsageRecord


class ModelAdapter(Protocol):
    kind: AdapterKind

    def invoke(self, call: ModelCall, request: Mapping[str, Any]) -> ModelReply: ...


class FixtureUsage(Closed):
    state: Literal["measured", "unknown"]
    input_tokens: NonNegInt | None = None
    output_tokens: NonNegInt | None = None
    reason: ID | None = None


class FixtureEntry(Closed):
    role: ID
    input_digest: Hash
    output: dict[str, Any]
    usage: FixtureUsage


class FixtureSet(Closed):
    version: ID
    entries: tuple[FixtureEntry, ...]

    @model_validator(mode="after")
    def _unique(self) -> FixtureSet:
        keys = [(e.role, e.input_digest) for e in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("one fixture per role and input digest")
        return self


# Fixture replays are priced at zero in their own currency under a pinned fixture price.
FIXTURE_CURRENCY = "fixture"
FIXTURE_PRICE_PIN = Pin(id="s11-fixture-price", version="1", sha256=digest({"price": "0"}))
FIXTURE_CEILING = CostCeiling(amount=Decimal(0), currency=FIXTURE_CURRENCY)


class FixtureAdapter:
    """Offline: answers only from recorded responses keyed by role and input digest."""

    kind: AdapterKind = "fixture"

    def __init__(self, fixtures: FixtureSet) -> None:
        self._by_key = {(e.role, e.input_digest): e for e in fixtures.entries}
        self.version = fixtures.version

    @classmethod
    def from_file(cls, path: Path) -> FixtureAdapter:
        return cls(FixtureSet.model_validate_json(path.read_text()))

    def invoke(self, call: ModelCall, request: Mapping[str, Any]) -> ModelReply:
        entry = self._by_key.get((call.role, call.input_digest))
        if entry is None:
            raise FixtureMissing(f"no fixture for role={call.role} input_digest={call.input_digest}")
        u = entry.usage
        if u.state == "measured":
            tokens = TokenUsage(state="measured", input_tokens=u.input_tokens, output_tokens=u.output_tokens)
            cost = CostUsage(
                state="measured", amount=Decimal(0), currency=FIXTURE_CURRENCY, price_pin=FIXTURE_PRICE_PIN
            )
            reason = "fixture_replay"
        else:
            tokens = TokenUsage(state="unknown", input_tokens=None, output_tokens=None)
            cost = CostUsage(state="unknown", amount=None, currency=None, price_pin=None)
            reason = u.reason or "fixture_usage_unknown"
        usage = UsageRecord(
            step_id=call.role,
            invocation_id=call.call_id,
            model_call=True,
            tokens=tokens,
            cost=cost,
            reason=reason,
        )
        return ModelReply(output=dict(entry.output), usage=usage)


class ProviderConfig(Closed):
    """Placeholder for a qualified endpoint (S18, Q5/Q6). Holds a reference, never a value."""

    endpoint_ref: ID
    key_ref: ID


class ProviderAdapter:
    """A real model adapter. Not built: it raises until SPE-17 and S18 qualify one."""

    kind: AdapterKind = "provider"

    def __init__(self, config: ProviderConfig | None = None) -> None:
        self.config = config

    def invoke(self, call: ModelCall, request: Mapping[str, Any]) -> ModelReply:
        if self.config is None:
            raise AdapterNotConfigured("no provider adapter is configured (SPE-17 open)")
        raise AdapterNotConfigured("provider adapter not built until SPE-17 and S18 Q5/Q6 close")


# ---------------------------------------------------------------- cost policy and gate
class CostPolicy(Closed):
    """Per-run and monthly caps. Both unset until SPE-17 sets them."""

    set_by: ID = SET_BY
    per_run_cap: CostCeiling | None = None
    monthly_cap: CostCeiling | None = None


ADAPTER_KINDS: frozenset[str] = frozenset({"fixture", "provider"})


def adapter_kind(adapter: object) -> str:
    """The port decides the kind, not the adapter (Chief S11 N2).

    Only a real ``FixtureAdapter`` counts as ``fixture``. An adapter that declares
    ``fixture`` but is not one is gated as ``provider``. A declared kind outside
    ``ADAPTER_KINDS`` gives ``unknown``, which every gate refuses.
    """
    if getattr(adapter, "kind", None) not in ADAPTER_KINDS:
        return "unknown"
    return "fixture" if isinstance(adapter, FixtureAdapter) else "provider"


def check_preflight(kind: str, policy: CostPolicy, *, run_spent: Decimal, month_spent: Decimal) -> list[str]:
    """Gate before a call. Fixture replays pass; any other adapter needs both caps set."""
    if kind not in ADAPTER_KINDS:
        return ["adapter_kind_unknown"]
    if kind == "fixture":
        return []
    codes: set[str] = set()
    if policy.per_run_cap is None:
        codes.add("per_run_cap_unset")
    elif run_spent >= policy.per_run_cap.amount:
        codes.add("per_run_cap_reached")
    if policy.monthly_cap is None:
        codes.add("monthly_cap_unset")
    elif month_spent >= policy.monthly_cap.amount:
        codes.add("monthly_cap_reached")
    return sorted(codes)


def check_run_gate(kind: str, policy: CostPolicy, records: list[UsageRecord]) -> list[str]:
    """Gate after a call: the S6 gate with the fixture ceiling or the per-run cap."""
    if kind not in ADAPTER_KINDS:
        return ["adapter_kind_unknown"]
    ceiling = FIXTURE_CEILING if kind == "fixture" else policy.per_run_cap
    return check_cost_gate(records, ceiling)


# ---------------------------------------------------------------- the port
class MeteredModelPort:
    """``skeleton.ModelPort`` with role resolution, usage ledger and the cost gate."""

    def __init__(
        self,
        adapter: ModelAdapter,
        *,
        table: RoleTable = ROLE_TABLE,
        policy: CostPolicy | None = None,
        run_id: str = "run",
        month_spent: Decimal = Decimal(0),
    ) -> None:
        self.adapter = adapter
        self.table = table
        self.policy = policy or CostPolicy()
        self.run_id = run_id
        self.month_spent = month_spent
        self.usage: list[UsageRecord] = []
        self.calls: list[ModelCall] = []
        self._lock = Lock()
        self._by_id: dict[str, ModelCall] = {}
        self._replies: dict[str, tuple[MeteredReply, tuple[str, ...]]] = {}

    def _spent(self) -> Decimal:
        return sum(
            (r.cost.amount for r in self.usage if r.cost.state == "measured" and r.cost.amount is not None),
            start=Decimal(0),
        )

    def complete(self, role: str, request: Mapping[str, Any], *, slot: Slot = "primary") -> dict[str, Any]:
        with self._lock:
            ordinal = len(self.calls) + 1
            while f"{self.run_id}:{ordinal}" in self._by_id:
                ordinal += 1
            reply = self._invoke(role, request, f"{self.run_id}:{ordinal}", slot)
            return reply.output

    def call(
        self, role: str, request: Mapping[str, Any], *, call_id: str, slot: Slot = "primary"
    ) -> MeteredReply:
        _CALL_ID.validate_python(call_id)
        # Serialize admission through postflight so concurrent desks cannot spend against
        # the same stale balance. An exact replay bypasses the gate and never spends again.
        with self._lock:
            prior = self._by_id.get(call_id)
            if prior is not None:
                if (prior.role, prior.slot, prior.input_digest) != (role, slot, input_digest(request)):
                    raise CallIdConflict(f"call_id_conflict: {call_id}")
                recorded = self._replies.get(call_id)
                if recorded is None:
                    raise ModelPortError(f"call outcome unrecorded: {call_id}")
                return self._return(*recorded)
            return self._invoke(role, request, call_id, slot)

    @staticmethod
    def _return(reply: MeteredReply, codes: tuple[str, ...]) -> MeteredReply:
        if codes:
            raise CostGateClosed(codes, "after the call", call=reply.call, usage=reply.usage)
        # Frozen models do not freeze the nested adapter output.
        return reply.model_copy(deep=True)

    def _invoke(self, role: str, request: Mapping[str, Any], call_id: str, slot: Slot) -> MeteredReply:
        request = deepcopy(dict(request))
        spec = self.table.spec(role)
        model = getattr(spec, slot).model
        spent = self._spent()
        kind = adapter_kind(self.adapter)
        pre = check_preflight(kind, self.policy, run_spent=spent, month_spent=self.month_spent + spent)
        if pre:
            raise CostGateClosed(pre, "before the call")
        call = ModelCall(
            call_id=call_id, role=role, slot=slot, model=model, input_digest=input_digest(request)
        )
        self.calls.append(call)
        self._by_id[call_id] = call
        reply = self.adapter.invoke(call, request)
        self.usage.append(reply.usage)
        metered = MeteredReply(call=call, output=deepcopy(reply.output), usage=reply.usage)
        post = tuple(check_run_gate(kind, self.policy, self.usage))
        self._replies[call_id] = metered, post
        return self._return(metered, post)


def model_node(
    role: str, port: MeteredModelPort, *, inputs: Iterable[str] = ()
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """A LangGraph node for ``role``: the request is the named state keys, nothing else."""
    keys = tuple(inputs)
    port.table.spec(role)  # an unknown role fails when the graph is built

    def node(state: Mapping[str, Any]) -> dict[str, Any]:
        return port.complete(role, {k: state.get(k) for k in keys})

    node.__name__ = role
    node.model_role = role  # type: ignore[attr-defined]
    return node
