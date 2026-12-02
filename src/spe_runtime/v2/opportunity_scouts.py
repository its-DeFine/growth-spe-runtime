"""S13a scout dispatch and shortlist join with bound snapshot checks."""

import json
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import nullcontext

from opentelemetry.trace import Tracer
from pydantic import ValidationError

from ..contracts import digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import ID, ID_MAX, Closed, Context, Pin, ResearchText
from .interfaces import (
    CandidateDecision, OpportunityGraphInput, OpportunityState, ProposedTerms, ScoutIdea,
    ScoutNode, ScoutNote, ScoutOccurrence, SelectionDecision, ShortlistUpdate,
)
from .model_port import CostGateClosed, MeteredCallPort, ModelPortError
from .routes import FailureRoute
from .state import Failure

SCOUT_TASKS = {
    "buyer_scout": "Find opportunities grounded in unmet buyer demand.",
    "capability_scout": "Find opportunities grounded in available capabilities.",
    "market_transfer_scout": "Find proven approaches that could transfer from another market.",
}
SCOUT_ROLES = tuple(SCOUT_TASKS)
SHORTLIST_NODE = "synthesis_editor"
EDITOR_TASK = "Shortlist the strongest scout ideas by ID. Do not introduce or repeat IDs."


CREATIVE_SCOUT_TASKS = {
    "buyer_scout": "Start from a participant's recurring need and consider who could serve it.",
    "capability_scout": "Start from a builder's capability and a constraint. Design a feasible exchange.",
    "market_transfer_scout": "Combine useful approaches from other markets with the participants and capabilities here.",
}
CREATIVE_EDITOR_TASK = "Assess each candidate at its maturity. Return decisions keyed by its exact selection_id or idea ID. For each, give a concrete reason for retaining, merging, deferring or excluding it. For a merge, name the retained equivalent in merge_into. Keep distinct promising research paths even with unknown terms. Judge the participant exchange, route to recurring demand, cost, downside and value of the proposed test."


class _ScoutReply(Closed):
    ideas: tuple[ScoutIdea, ...]
    empty_reason: ResearchText | None = None


class _EditorReply(Closed):
    decisions: dict[ID, SelectionDecision] | None = None
    idea_ids: tuple[ID, ...] = ()
    proposed_terms: dict[ID, ProposedTerms] = {}


def _model_request(role: str, state: OpportunityState, *, creative=False) -> dict[str, object]:
    world_digest = state["world_digest"]
    if role == SHORTLIST_NODE:
        rows = [idea.model_dump(mode="json") for idea in state.get("scout_ideas", ())]
        names = Counter(row["idea"]["id"] for row in rows)
        request = {"task": CREATIVE_EDITOR_TASK if creative else EDITOR_TASK, "world_digest": world_digest, "ideas": rows,
                   "failures": [failure.model_dump(mode="json") for failure in state.get("failures", ())]}
        if any(count > 1 for count in names.values()):
            request["selection_instruction"] = (
                "These scouts used the same idea name for different candidate texts. In idea_ids copy only"
                " the exact selection_id of each chosen row. Choose at most one version of each named idea."
                " Use the same selection_id as the proposed_terms key where terms apply."
            )
            for row in rows:
                name = row["idea"]["id"]
                selection = name
                if names[name] > 1:
                    selection = "candidate-" + digest(row)
                    while selection in names:  # A scout can use any display name, even a selector-shaped one.
                        selection = "candidate-" + digest(selection)
                row["selection_id"] = selection
        return request
    return {
        "task": (CREATIVE_SCOUT_TASKS if creative else SCOUT_TASKS)[role] + " Cite the supplied world digest for every idea.",
        "world_digest": world_digest,
        "bundle": state["bundle"].model_dump(mode="json", by_alias=True),
    }


def _candidate_record(origin, candidate, decision):
    return CandidateDecision(origin=origin, candidate=candidate, candidate_id=candidate.idea.id,
                             candidate_digest=digest(candidate.model_dump(mode="json")), **dict(decision))


def _scout_rows(role, output):
    if set(output) - {"ideas", "empty_reason"} or not isinstance(output.get("ideas"), list):
        raise ValueError("expected a list of scout ideas")
    occurrences, exclusions = [], []
    for index, row in enumerate(output["ideas"]):
        origin = f"{role}/{index + 1}"
        try:
            candidate = ScoutIdea.model_validate_json(json.dumps(row))
        except ValidationError as exc:
            errors = ", ".join(".".join(map(str, err["loc"])) + " (" + err["type"] + ")" for err in exc.errors())
            ref = row.get("idea") if isinstance(row, dict) else None
            ident = ref.get("id") if isinstance(ref, dict) else None
            exclusions.append(CandidateDecision(origin=origin, candidate_id=ident[:256] if isinstance(ident, str)
                                                and ident.strip() else origin, candidate_digest=digest(row),
                                                disposition="excluded", reason="Invalid candidate fields: " + errors[:3500]))
        else:
            occurrences.append(ScoutOccurrence(origin=origin, candidate=candidate))
    notes = () if output["ideas"] else (ScoutNote(role=role, reason=output.get("empty_reason")
                                    or "No candidate returned. The scout did not supply a reason."),)
    return {"scout_notes": notes, "scout_ideas": tuple(r.candidate for r in occurrences), "scout_occurrences": tuple(occurrences),
            "scout_exclusions": tuple(exclusions)}


def _editor_selection(editor, candidates, require_reasons):
    decisions = editor.decisions
    if decisions is None:
        if require_reasons and candidates:
            raise ValueError("missing candidate decisions")
        selected = editor.idea_ids
    else:
        selected = tuple(key for key, decision in decisions.items() if decision.disposition == "retained")
        if (decisions.keys() != candidates.keys() or (editor.idea_ids and editor.idea_ids != selected)
                or any((row.disposition == "merged" and row.merge_into not in selected)
                       or (row.disposition != "merged" and row.merge_into is not None)
                       for row in decisions.values())):
            raise ValueError("incomplete or inconsistent candidate decisions")
    if not set(selected) <= candidates.keys() or not editor.proposed_terms.keys() <= set(selected):
        raise ValueError("invalid shortlist selection")
    return selected


def _model_update(
    role: str, state: OpportunityState, context: Context, model_port: MeteredCallPort, tracer: Tracer | None,
    *, creative: bool,
) -> ShortlistUpdate:
    # The call covers the whole batch, not one idea. Hash the identity so even
    # a maximum-length run ID, or one with spaces, fits the port contract.
    request = _model_request(role, state, creative=creative)
    identity = [context.run_id, role, "opportunity", 1]
    if "selection_instruction" in request:
        # A clarified request must never reuse an ambiguous paid reply from the provider ledger.
        identity.append(digest(request))
    call_id = "s13a:" + digest(identity)
    span = (
        tracer.start_as_current_span(
            f"spe.opportunity.{role}", record_exception=False, set_status_on_exception=False
        )
        if tracer is not None
        else nullcontext()
    )
    with span:
        reply = model_port.call(role, request, call_id=call_id, slot="primary")
    update: ShortlistUpdate = {"usage": (reply.usage,)}
    try:
        raw = json.dumps(reply.output)
        if role == SHORTLIST_NODE:
            editor = _EditorReply.model_validate_json(raw)
            candidates = {row.get("selection_id", idea.idea.id): idea for row, idea in
                          zip(request["ideas"], state.get("scout_ideas", ()), strict=True)}
            try:
                selected = _editor_selection(editor, candidates, creative)
            except ValueError:
                update["failures"] = (_failure(role, FailureRoute.PIN_MISMATCH, "invalid shortlist selection"),)
            else:
                update["shortlist"] = tuple(candidates[idea_id] for idea_id in selected)
                if editor.decisions is not None:
                    update["candidate_decisions"] = tuple(
                        _candidate_record(key, candidates[key], decision) for key, decision in editor.decisions.items())
                if editor.proposed_terms:
                    update["proposed_terms"] = {candidates[key].idea.id: terms for key, terms in editor.proposed_terms.items()}
        elif creative:
            update.update(_scout_rows(role, reply.output))
        else:
            from .legacy_opportunity_reply import _ScoutReply as LegacyScoutReply
            LegacyScoutReply.model_validate_json(raw)
            update["scout_ideas"] = _ScoutReply.model_validate_json(raw).ideas
    except (TypeError, ValueError):
        update["failures"] = (_failure(role, FailureRoute.MODEL_UNCERTAIN, "model response refused"),)
    return update


def _failure(node: str, route: FailureRoute, detail: str) -> Failure:
    return Failure(node=node, route=route, detail=detail)


def _distinguish_variants(state):
    """Keep the generated name on unique ideas. Different proposals with one name need separate ballot IDs."""
    candidates = tuple(dict.fromkeys(state.get("scout_ideas", ())))
    counts = Counter(c.idea.id for c in candidates)
    occupied = set(counts)
    variants = {}
    for candidate in sorted(candidates, key=lambda c: c.model_dump_json()):
        name = candidate.idea.id
        if counts[name] < 2:
            continue
        fingerprint = digest(candidate.model_dump(mode="json"))
        suffix = fingerprint
        while (key := name[:ID_MAX - 13] + "-" + suffix[:12]) in occupied:
            suffix = digest(suffix)
        occupied.add(key)
        variants[candidate] = (candidate.model_copy(update={"idea": candidate.idea.model_copy(update={"id": key})}),
                               Pin(id=name, version=candidate.idea.version, sha256=fingerprint))
    occurrences = state.get("scout_occurrences") or tuple(
        ScoutOccurrence(origin=f"scout/{n}", candidate=c) for n, c in enumerate(state.get("scout_ideas", ()), 1))
    return {**state, "scout_ideas": tuple(variants[c][0] if c in variants else c for c in candidates),
            "scout_occurrences": tuple(o.model_copy(update={"candidate": variants[o.candidate][0],
                                       "submitted_pin": variants[o.candidate][1]}) if o.candidate in variants else o
                                       for o in occurrences)}


def _final_decisions(state, candidates, retained, recorded, merged, failures):
    occurrences = state.get("scout_occurrences") or tuple(
        ScoutOccurrence(origin=f"scout/{n}", candidate=c) for n, c in enumerate(candidates, 1))
    audit = list(state.get("scout_exclusions", ()))
    seen = set()
    for occurrence in occurrences:
        candidate = occurrence.candidate
        editor = recorded.get(candidate)
        if candidate in merged or (candidate in seen and candidate in retained):
            decision = SelectionDecision(disposition="merged", merge_into=merged.get(candidate, candidate.idea.id),
                                         reason="Same hypothesis, proposed arrangement and test as the retained candidate.")
        elif editor is not None:
            decision = SelectionDecision(disposition=editor.disposition, reason=editor.reason, merge_into=editor.merge_into)
        elif candidate in retained:
            decision = SelectionDecision(disposition="retained", reason="The editor selected this candidate by ID.")
        else:
            reason = "The editor returned no valid selection." if failures else "The editor supplied no reason for omitting this candidate."
            decision = SelectionDecision(disposition="deferred", reason=reason)
        entry = _candidate_record(occurrence.origin, candidate, decision)
        if occurrence.submitted_pin:
            entry = entry.model_copy(update={"submitted_id": occurrence.submitted_pin.id,
                                             "candidate_digest": occurrence.submitted_pin.sha256})
        audit.append(entry)
        seen.add(candidate)
    return tuple(audit)


def bind_scout_node(
    name: str,
    model_port: MeteredCallPort,
    tracer: Tracer | None = None,
    *,
    node: ScoutNode | None = None,
    already_proposed: Callable[[ScoutIdea], bool] | None = None,
    reviewed_leads: Callable[[], set[str]] | None = None,
    creative: bool = False,
    supported_facts=(),
) -> Callable[[OpportunityState, Runtime], ShortlistUpdate]:
    """Bind a metered scout or editor for the standalone or integrated graph."""
    if name not in (*SCOUT_ROLES, SHORTLIST_NODE):
        raise ValueError(f"unknown scout section node: {name}")

    def run(state: OpportunityState, runtime: Runtime) -> ShortlistUpdate:
        world_digest = state["world_digest"]
        if world_digest != state["bundle"].world.edition.sha256:
            return {"failures": (_failure(name, FailureRoute.PIN_MISMATCH, "world edition digest mismatch"),)}
        if runtime.context is None or runtime.context.run_id != state["bundle"].context.run_id:
            return {"failures": (_failure(name, FailureRoute.PIN_MISMATCH, "bundle run mismatch"),)}
        if creative and name == SHORTLIST_NODE:
            state = _distinguish_variants(state)
        try:
            if node is None:
                update = _model_update(name, state, runtime.context, model_port, tracer, creative=creative)
            else:
                update = node(state, context=runtime.context, model_port=model_port, tracer=tracer)
        except CostGateClosed as refusal:
            update = {
                "failures": (
                    _failure(name, FailureRoute.MODEL_UNCERTAIN, f"cost gate closed {refusal.where}"),
                )
            }
            if refusal.usage is not None:
                update["usage"] = (refusal.usage,)
        except TimeoutError:
            update = {"failures": (_failure(name, FailureRoute.MODEL_UNCERTAIN, "model call timed out"),)}
        except (ModelPortError, ValidationError):
            update = {
                "failures": (_failure(name, FailureRoute.MODEL_UNCERTAIN, "model call or response refused"),)
            }

        failures = update.get("failures", ())
        result: ShortlistUpdate = {}
        if "usage" in update:
            result["usage"] = update["usage"]
        if name == SHORTLIST_NODE:
            shortlist = update.get("shortlist", ())
            candidates = state.get("scout_ideas", ())
            candidate_counts = Counter(idea.idea.id for idea in candidates)
            if (not set(shortlist) <= set(candidates) or len({i.idea.id for i in shortlist}) != len(shortlist)
                    or (node is not None and any(candidate_counts[i.idea.id] != 1 for i in shortlist))):
                shortlist = ()
                failures += (_failure(name, FailureRoute.PIN_MISMATCH, "invalid shortlist selection"),)
            recorded = {r.candidate: r for r in update.get("candidate_decisions", ())} if not failures else {}
            distinct, fingerprints, merged = [], {}, {}
            legacy_hypotheses, legacy_tests = set(), set()
            for candidate in shortlist:
                # Sharing a test or an anchor alone does not make two proposed businesses equivalent.
                check = candidate.research_test
                if check:
                    key = (" ".join(check.hypothesis.casefold().split()), " ".join(check.free_test.casefold().split()),
                           candidate.design)
                    if not creative:
                        hypothesis, test, _ = key
                        if hypothesis in legacy_hypotheses or test in legacy_tests:
                            continue
                        legacy_hypotheses.add(hypothesis)
                        legacy_tests.add(test)
                    if key in fingerprints:
                        merged[candidate] = fingerprints[key]
                        continue
                    fingerprints[key] = candidate.idea.id
                distinct.append(candidate)
            result["shortlist"] = tuple(distinct)
            result["candidate_decisions"] = _final_decisions(state, candidates, distinct, recorded, merged, failures)
            if distinct and update.get("proposed_terms"):
                result["proposed_terms"] = {
                    item.idea.id: update["proposed_terms"][item.idea.id] for item in distinct
                    if not item.research_test and item.idea.id in update["proposed_terms"]
                }
        else:
            occurrences = update.get("scout_occurrences", tuple(ScoutOccurrence(origin=f"{name}/{i + 1}", candidate=c)
                              for i, c in enumerate(update.get("scout_ideas", ()))))
            exclusions = list(update.get("scout_exclusions", ()))
            accepted = []
            selected = reviewed_leads() if reviewed_leads and any(o.candidate.research_test for o in occurrences) else set()
            supported = set(supported_facts)
            for occurrence in occurrences:
                candidate = occurrence.candidate
                test = candidate.research_test
                if candidate.world_digest != world_digest:
                    reason = "scout idea digest mismatch"
                elif creative and not candidate.design:
                    reason = "The candidate omitted the requested partnership design."
                elif test and not {test.lead_id, *test.supporting_lead_ids} <= (
                    selected | {pin.sha256 for pin in candidate.evidence if pin in supported}
                ):
                    reason = "research lead was not selected"
                elif already_proposed and already_proposed(candidate):
                    exclusions.append(_candidate_record(occurrence.origin, candidate, SelectionDecision(
                        disposition="deferred", reason="The same proposal and supporting inputs were already reviewed.")))
                    continue
                else:
                    accepted.append(occurrence)
                    continue
                exclusions.append(_candidate_record(occurrence.origin, candidate, SelectionDecision(
                    disposition="excluded", reason=reason)))
                failures += (_failure(name, FailureRoute.MODEL_UNCERTAIN if not candidate.design and creative
                                      else FailureRoute.PIN_MISMATCH, reason),)
            result["scout_ideas"] = tuple(row.candidate for row in accepted)
            result["scout_occurrences"] = tuple(accepted)
            result["scout_exclusions"] = tuple(exclusions)
            result["scout_notes"] = update.get("scout_notes", ())
            if update.get("scout_exclusions"):
                failures += (_failure(name, FailureRoute.MODEL_UNCERTAIN, "invalid candidate fields"),)
        if not creative:
            # Pre-v1 review digests and provider input depend on the original projection.
            for field in ("candidate_decisions", "scout_notes", "scout_exclusions", "scout_occurrences"):
                result.pop(field, None)
        if failures:
            result["failures"] = failures
        return result

    return run


def shortlist_builder(
    *,
    model_port: MeteredCallPort,
    tracer: Tracer | None = None,
    scouts: Mapping[str, ScoutNode] | None = None,
    editor: ScoutNode | None = None,
) -> Workload:
    """Build the pinned scout fan-out and the metered, deferred shortlist join."""
    return Workload(
        "shortlist", OpportunityState, shortlist_steps(model_port=model_port, tracer=tracer, scouts=scouts,
                                                      editor=editor),
        OpportunityGraphInput, ShortlistUpdate,
    )


def shortlist_steps(
    *,
    model_port: MeteredCallPort,
    tracer: Tracer | None = None,
    scouts: Mapping[str, ScoutNode] | None = None,
    editor: ScoutNode | None = None,
    already_proposed: Callable[[ScoutIdea], bool] | None = None,
    reviewed_leads: Callable[[], set[str]] | None = None,
    creative: bool = False,
    supported_facts=(),
) -> dict[str, Callable]:
    if scouts is not None and set(scouts) != set(SCOUT_ROLES):
        raise ValueError("exactly the three scout roles are required")
    return {
        **{role: bind_scout_node(role, model_port, tracer, node=scouts[role] if scouts else None,
                                 already_proposed=already_proposed, reviewed_leads=reviewed_leads,
                                 creative=creative, supported_facts=supported_facts)
           for role in SCOUT_ROLES},
        SHORTLIST_NODE: bind_scout_node(SHORTLIST_NODE, model_port, tracer, node=editor, creative=creative),
    }
