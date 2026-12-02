"""Runtime activities for reporting, opportunities, incentives and combined discovery."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from functools import wraps
from typing import Annotated, TypedDict


from .. import __version__
from ..analysis import opportunities, report, scenarios
from ..contracts import VERSION, canonical, digest, instant
from .contracts import Context, Pin
from .execution import ActivityContext, Workload
from .observation import ObserverV2, StoreOutbox
from .routes import FailureRoute, FinalReviewOutcome
from .run_scoring import ObservationOutcome, RunScoring
from .state import Failure, merge_failures

RELEASE = __version__
WORKFLOW_VERSION = VERSION  # contracts.VERSION derives from __version__ too
KINDS = ("reporting", "opportunities", "incentives", "discovery-incentives")
MAX_INPUT_BYTES = 131072
FRESH_SECONDS = 72 * 3600

# A resume that is not a valid decision for this run: record it and wait at review again.
RESUME_RETRY = frozenset(
    {FailureRoute.SUBJECT_MISMATCH, FailureRoute.ACTOR_REVOKED, FailureRoute.RECEIPT_EXPIRED}
)
# Draft-time failures: the run ends at ``refuse``.
DRAFT_FAILURES = frozenset(
    {
        FailureRoute.POLICY_EXPIRED,
        FailureRoute.PIN_MISMATCH,
        FailureRoute.PARENT_STALE,
        FailureRoute.ACTOR_REVOKED,
        FailureRoute.RECEIPT_EXPIRED,
        FailureRoute.SUBJECT_MISMATCH,
        FailureRoute.DUPLICATE_SLOT,
    }
)
# Acceptance failures after a valid approve: the run ends at ``refuse``; regenerate with a new
# operation. Upstream review problems found at acceptance are all PARENT_STALE.
ACCEPT_FAILURES = frozenset(
    {FailureRoute.POLICY_EXPIRED, FailureRoute.PIN_MISMATCH, FailureRoute.PARENT_STALE}
)
REVIEW_FAILURES = RESUME_RETRY | ACCEPT_FAILURES
OUTCOME_TARGETS = {
    FinalReviewOutcome.APPROVE: "record_approval",
    FinalReviewOutcome.REJECT: "record_rejection",
    FinalReviewOutcome.CHANGE: "record_rejection",  # S12/S13 build revise_draft
}


def unit_name(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"unknown unit {kind!r}")
    return f"spe-{kind}/{RELEASE}"


class BuiltState(TypedDict, total=False):
    records: list[dict]
    report: dict
    protocol: dict
    opportunities: dict
    fund: dict
    changed: int
    artifact: dict
    observation_outcome: ObservationOutcome
    approval: dict
    review_outcome: FinalReviewOutcome | None
    review_request: dict
    last_failure: Failure | None
    failures: Annotated[tuple[Failure, ...], merge_failures]
    status: str


def admit(payload: dict, *, max_input_bytes: int = MAX_INPUT_BYTES, token_limit: int = 0) -> dict:
    """Boundary check before a run starts. Raises: nothing has run, nothing is recorded."""
    if token_limit < 0:
        raise ValueError("negative model budget")
    if len(canonical(payload).encode()) > min(max_input_bytes, MAX_INPUT_BYTES):
        raise ValueError("input byte budget exceeded")
    return payload


def local_release() -> Pin:
    """The release pin a one-shot local host runs under until S17/S18 bring a release manifest."""
    return Pin(id="spe-runtime", version=RELEASE, sha256=digest(["spe-runtime", RELEASE]))


def local_context(
    *,
    task_id: str,
    revision_id: str,
    operation_id: str,
    thread_id: str,
    cutoff: str | datetime,
    run_id: str | None = None,
    attempt_id: str = "1",
    coordination_id: str = "none-local-host",
) -> Context:
    """Run identity for a local host or test. ``cutoff`` is the analysis time (legacy ``now``)."""
    when = instant(cutoff) if isinstance(cutoff, str) else cutoff
    return Context(
        task_id=task_id,
        revision_id=revision_id,
        coordination_id=coordination_id,
        release=local_release(),
        operation_id=operation_id,
        run_id=run_id or thread_id,
        attempt_id=attempt_id,
        thread_id=thread_id,
        cutoff=when,
        learned_cutoff=when,
    )


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def fail(node: str, route: FailureRoute, detail: str) -> dict:
    failure = Failure(route=route, node=node, detail=detail)
    return {"last_failure": failure, "failures": (failure,), "status": "refused"}


def evidence_route(err: ValueError) -> FailureRoute:
    """Analysis input checks: out-of-date evidence is PARENT_STALE; wrong input is SUBJECT_MISMATCH."""
    text = str(err)
    return (
        FailureRoute.PARENT_STALE
        if any(w in text for w in ("stale", "old", "future", "absent"))
        else FailureRoute.SUBJECT_MISMATCH
    )


# Translate ordinary boundary errors, not LangGraph control flow (interrupts).
BOUNDARY_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error, RuntimeError)


def route_boundary(node: str, route: FailureRoute):
    def decorate(operation):
        @wraps(operation)
        def invoke(*args, **kwargs):
            try:
                return operation(*args, **kwargs)
            except BOUNDARY_ERRORS:
                return fail(node, route, "callee failed")

        return invoke

    return decorate


class BuiltGraphs:
    def __init__(self, store, policies, observer, verify_approval, clock):
        self.store, self.policies = store, policies
        # Keep the old positional constructor compatible, but never invoke its v1 writer.
        self.scoring = (
            observer
            if isinstance(observer, RunScoring)
            else RunScoring(ObserverV2(StoreOutbox(store), workflow_version=WORKFLOW_VERSION))
        )
        self.verify_approval, self.clock = verify_approval, clock
        self.store.db.execute("CREATE TABLE IF NOT EXISTS reviewed(hash TEXT PRIMARY KEY, approval TEXT)")
        self.store.db.commit()

    # ------------------------------------------------------------ checks (return, never raise)
    def policy_failure(self, policy, purpose="ingest"):
        """``SourcePolicy.check`` as a route value."""
        allowed = {
            "ingest": policy.ingest_allowed,
            "publish": policy.publish_allowed,
            "model": policy.model_processing_allowed,
            "training": policy.training_allowed,
        }[purpose]
        if (
            not policy.access_basis
            or not policy.revision
            or instant(self.clock()) >= instant(policy.expires_at)
        ):
            return FailureRoute.POLICY_EXPIRED, "source permission absent or expired"
        if not allowed:
            return FailureRoute.POLICY_EXPIRED, f"source not permitted for {purpose}"
        return None

    def source_failure(self, records, purpose="ingest"):
        for row in records:
            policy = self.policies.get(row.get("source_id"))
            if policy is None:
                return FailureRoute.POLICY_EXPIRED, "source permission absent"
            found = self.policy_failure(policy, purpose)
            if found:
                return found
            if row.get("policy_revision") != policy.revision:
                return FailureRoute.PIN_MISMATCH, "source grant revision changed"
        return None

    def policy_digest(self):
        return digest({key: asdict(value) for key, value in self.policies.items()})

    def upstream_failure(self, artifact):
        row = self.store.db.execute(
            "SELECT approval FROM reviewed WHERE hash=?", (digest(artifact),)
        ).fetchone()
        if not row or json.loads(row[0])["binding"]["policy_digest"] != self.policy_digest():
            return FailureRoute.PARENT_STALE, "upstream artifact not reviewed under current source policy"
        approval = json.loads(row[0])
        if not self.verify_approval(approval):
            return FailureRoute.ACTOR_REVOKED, "upstream review revoked or reviewer authority changed"
        if instant(self.clock()) >= instant(approval["expires_at"]):
            return FailureRoute.RECEIPT_EXPIRED, "upstream review expired"
        for policy in self.policies.values():  # as legacy require_reviewed: every grant, ingest
            found = self.policy_failure(policy)
            if found:
                return found
        return None

    @staticmethod
    def release_failure(ctx: Context):
        if ctx.release.version != RELEASE:
            return FailureRoute.PIN_MISMATCH, f"release pin {ctx.release.version} is not {RELEASE}"
        return None

    # ------------------------------------------------------------ nodes
    def ingest(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        found = self.release_failure(ctx) or self.source_failure(state["records"])
        if found:
            return fail("ingest", *found)
        try:
            changed = self.store.ingest(ctx.operation_id, state["records"])
        except ValueError as err:  # legacy store: operation id reused with changed input
            return fail("ingest", FailureRoute.DUPLICATE_SLOT, str(err))
        return {"changed": changed, "last_failure": None}

    def _observe(self, ctx, stage, artifact):
        outcome = self.scoring.record(ctx, stage, artifact["kind"], artifact)
        return {
            "artifact": artifact,
            "status": "awaiting_review",
            "last_failure": None,
            "observation_outcome": outcome,
        }

    @route_boundary("draft", FailureRoute.SUBJECT_MISMATCH)
    def draft_report(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        records = self.store.records()
        found = self.source_failure(records)
        if found:
            return fail("draft", *found)
        return self._observe(ctx, "reporting", report(records, stamp(ctx.cutoff)))

    @route_boundary("draft", FailureRoute.SUBJECT_MISMATCH)
    def draft_opportunities(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        found = (
            self.release_failure(ctx)
            or self.upstream_failure(state["report"])
            or self.source_failure(state["report"]["items"])
        )
        if found:
            return fail("draft", *found)
        try:
            artifact = opportunities(state["report"], state["protocol"], stamp(ctx.cutoff))
        except ValueError as err:
            return fail("draft", evidence_route(err), str(err))
        return self._observe(ctx, "opportunities", artifact)

    @route_boundary("draft", FailureRoute.SUBJECT_MISMATCH)
    def draft_incentives(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        found = self.release_failure(ctx) or self.upstream_failure(state["opportunities"])
        if found:
            return fail("draft", *found)
        try:
            artifact = scenarios(state["opportunities"], state.get("fund", {}), stamp(ctx.cutoff))
        except ValueError as err:
            return fail("draft", evidence_route(err), str(err))
        return self._observe(ctx, "incentives", artifact)

    def binding(self, ctx: Context, artifact: dict) -> dict:
        return {
            "workflow_version": WORKFLOW_VERSION,
            "task_id": ctx.task_id,
            "revision_id": ctx.revision_id,
            "operation_id": ctx.operation_id,
            "run_id": ctx.run_id,
            "artifact_digest": digest(artifact),
            "kind": artifact["kind"],
            "policy_digest": self.policy_digest(),
        }

    def _decision(self, binding, decision):
        """Validate the resume against this operation's current binding."""
        if not isinstance(decision, dict) or decision.get("binding") != binding:
            return fail("review", FailureRoute.SUBJECT_MISMATCH, "decision does not bind this run")
        if decision.get("decision") not in {o.value for o in FinalReviewOutcome}:
            return fail("review", FailureRoute.SUBJECT_MISMATCH, "decision is not approve, reject or change")
        try:
            verified = self.verify_approval(decision)
        except BOUNDARY_ERRORS:
            return fail("review", FailureRoute.ACTOR_REVOKED, "review authority unavailable")
        if not verified:
            return fail("review", FailureRoute.ACTOR_REVOKED, "unauthenticated decision")
        if instant(self.clock()) >= instant(decision["expires_at"]):
            return fail("review", FailureRoute.RECEIPT_EXPIRED, "decision expired")
        return FinalReviewOutcome(decision["decision"]), decision

    def _accepted(self, outcome, decision):
        return {"approval": decision, "review_outcome": outcome, "last_failure": None}

    @route_boundary("review", FailureRoute.PARENT_STALE)
    def review(self, state: BuiltState, runtime: ActivityContext):
        ctx, artifact = runtime.context, state["artifact"]
        combined = artifact["kind"] == "discovery_incentives"
        got = self._decision(self.binding(ctx, artifact), runtime.response)
        if isinstance(got, dict):
            return got
        outcome, decision = got
        if outcome is not FinalReviewOutcome.APPROVE:
            return self._accepted(outcome, decision)
        age = (instant(self.clock()) - instant(artifact["as_of"])).total_seconds()
        if not 0 <= age <= FRESH_SECONDS:
            return fail("review", FailureRoute.PARENT_STALE, "artifact stale; regenerate before approval")
        parents = {"opportunities": "report", "scenarios": "opportunities", "discovery_incentives": "report"}
        parent = parents.get(artifact["kind"])
        if parent and (found := self.upstream_failure(state[parent])):
            return fail("review", FailureRoute.PARENT_STALE, found[1])
        if combined:
            found = self.source_failure(state["report"]["items"])
            if found:
                return fail("review", *found)
            try:  # time-sensitive protocol and fund evidence is re-checked at acceptance
                opportunities(state["report"], state["protocol"], self.clock())
                scenarios(state["opportunities"], state.get("fund", {}), self.clock())
            except ValueError as err:
                return fail("review", FailureRoute.PARENT_STALE, str(err))
        if artifact["kind"] == "report":
            found = self.source_failure(artifact["items"])
            if found:
                return fail("review", *found)
            if digest(report(self.store.records(), stamp(ctx.cutoff))) != digest(artifact):
                return fail("review", FailureRoute.PIN_MISMATCH, "source corrected since draft; regenerate")
        return self._accepted(outcome, decision)

    @route_boundary("record_approval", FailureRoute.PARENT_STALE)
    def record_approval(self, state: BuiltState):
        with self.store.db:
            self.store.db.execute(
                "INSERT OR IGNORE INTO reviewed VALUES(?,?)",
                (digest(state["artifact"]), canonical(state["approval"])),
            )
        return {"status": "reviewed_local_only"}

    @route_boundary("record_rejection", FailureRoute.PARENT_STALE)
    def record_rejection(self, state: BuiltState):
        with self.store.db:
            self.store.db.execute("DELETE FROM reviewed WHERE hash=?", (digest(state["artifact"]),))
        change = state["review_outcome"] is FinalReviewOutcome.CHANGE
        return {"status": "change_requested" if change else "rejected"}

    def refuse(self, state: BuiltState):
        return {"status": "refused"}

    def review_request(self, state: BuiltState, runtime: ActivityContext) -> dict:
        artifact = state["artifact"]
        request = (
            "review_combined_private_proposal" if artifact["kind"] == "discovery_incentives"
            else "review_local_artifact"
        )
        return {"review_request": {
            "request": request,
            **self.binding(runtime.context, artifact),
            "effect": "local_review_only_no_publish_or_spend",
        }}

    def build(self, kind: str) -> Workload:
        steps = {
            "reporting": {"ingest": self.ingest, "draft": self.draft_report},
            "opportunities": {"draft": self.draft_opportunities},
            "incentives": {"draft": self.draft_incentives},
            "discovery-incentives": {"discover": self.discover, "design": self.design},
        }[kind]
        return Workload(kind, BuiltState, {
            **steps,
            "review_request": self.review_request,
            "review": self.review,
            "record_approval": self.record_approval,
            "record_rejection": self.record_rejection,
            "refuse": self.refuse,
        })

    # ------------------------------------------------------------ discovery-incentives
    @route_boundary("discover", FailureRoute.SUBJECT_MISMATCH)
    def discover(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        found = self.release_failure(ctx) or self.source_failure(state["report"]["items"])
        if found:
            return fail("discover", *found)
        try:
            draft = opportunities(state["report"], state["protocol"], stamp(ctx.cutoff))
        except ValueError as err:
            return fail("discover", evidence_route(err), str(err))
        return {"opportunities": with_demand_signals(draft, state["report"]), "last_failure": None}

    @route_boundary("design", FailureRoute.SUBJECT_MISMATCH)
    def design(self, state: BuiltState, runtime: ActivityContext):
        ctx = runtime.context
        try:
            design = scenarios(state["opportunities"], state.get("fund", {}), stamp(ctx.cutoff))
        except ValueError as err:
            return fail("design", evidence_route(err), str(err))
        artifact = {
            "kind": "discovery_incentives",
            "version": unit_name("discovery-incentives"),
            "as_of": stamp(ctx.cutoff),
            "report_digest": digest(state["report"]),
            "opportunities": state["opportunities"],
            "incentives": design,
            "model_tokens": 0,
            "status": "private_proposal_requires_upstream_and_combined_review",
            "experiments": experiments(state["opportunities"]),
        }
        return self._observe(ctx, "discovery-incentives", artifact)


# The combined discovery rules (the only copy since the S9 cut-over; combined.py delegates here).
DEMAND_TERMS = {
    "video-transcoding": ("transcod", "video"),
    "text-to-image": ("text-to-image", "image"),
    "image-to-video": ("image-to-video", "video"),
    "audio-to-text": ("audio", "transcri"),
    "llm": ("llm", "language model"),
}


def with_demand_signals(draft: dict, report_artifact: dict) -> dict:
    for candidate in draft["candidates"]:
        terms = DEMAND_TERMS[candidate["workload"]]
        candidate["demand_signals"] = [
            {
                "citation": item["citation"],
                "source_revision": item["source_revision"],
                "evidence_level": "discussion_signal_not_paying_demand",
            }
            for item in report_artifact["items"]
            if item["source_id"].startswith("forum") and any(t in item["excerpt"].lower() for t in terms)
        ]
        candidate["demand_status"] = (
            "unverified" if candidate["demand_signals"] else "no_matching_signal_in_bounded_snapshot"
        )
    return draft


def experiments(opportunity_artifact: dict) -> list[dict]:
    return [
        {
            "workload": candidate["workload"],
            "capability_citation": candidate["capability_citation"],
            "validation": candidate["next_action"],
            "demand_signals": candidate["demand_signals"],
            "baseline": "no subsidy; establish paying buyer and measured unit economics",
            "candidate_method": "buyer_backed_demand_challenge",
            "release_gate": "independent buyer commitment, benchmark and anti-sybil review before any funding decision",
            "stop_rule": "stop proposal if no retained paid demand or net fees do not exceed subsidy",
            "comparison": "none / partial / all available realized distributable yield; unknown amounts stay null",
            "measurement": "matched control; net fees and buyer retention at 30/60/90 days",
            "execution_authorized": False,
        }
        for candidate in opportunity_artifact["candidates"]
    ]
