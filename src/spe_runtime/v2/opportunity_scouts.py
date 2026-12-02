"""S13a scout dispatch and shortlist join with bound snapshot checks."""

import json
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import nullcontext

from opentelemetry.trace import Tracer
from pydantic import ValidationError

from ..contracts import digest
from .execution import ActivityContext as Runtime, Workload
from .contracts import ID, Closed, Context
from .interfaces import OpportunityGraphInput, OpportunityState, ProposedTerms, ScoutIdea, ScoutNode, ShortlistUpdate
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


class _ScoutReply(Closed):
    ideas: tuple[ScoutIdea, ...]


class _EditorReply(Closed):
    idea_ids: tuple[ID, ...]
    proposed_terms: dict[ID, ProposedTerms] = {}


def _model_request(role: str, state: OpportunityState) -> dict[str, object]:
    world_digest = state["world_digest"]
    if role == SHORTLIST_NODE:
        rows = [idea.model_dump(mode="json") for idea in state.get("scout_ideas", ())]
        names = Counter(row["idea"]["id"] for row in rows)
        request = {"task": EDITOR_TASK, "world_digest": world_digest, "ideas": rows,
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
        "task": SCOUT_TASKS[role] + " Cite the supplied world digest for every idea.",
        "world_digest": world_digest,
        "bundle": state["bundle"].model_dump(mode="json", by_alias=True),
    }


def _model_update(
    role: str, state: OpportunityState, context: Context, model_port: MeteredCallPort, tracer: Tracer | None
) -> ShortlistUpdate:
    # The call covers the whole batch, not one idea. Hash the identity so even
    # a maximum-length run ID, or one with spaces, fits the port contract.
    request = _model_request(role, state)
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
            selected = editor.idea_ids
            candidates = {row.get("selection_id", idea.idea.id): idea for row, idea in
                          zip(request["ideas"], state.get("scout_ideas", ()), strict=True)}
            if not set(selected) <= candidates.keys() or not editor.proposed_terms.keys() <= set(selected):
                update["failures"] = (
                    _failure(role, FailureRoute.PIN_MISMATCH, "invalid shortlist selection"),
                )
            else:
                update["shortlist"] = tuple(candidates[idea_id] for idea_id in selected)
                if editor.proposed_terms:
                    update["proposed_terms"] = {candidates[key].idea.id: terms
                                                for key, terms in editor.proposed_terms.items()}
        else:
            update["scout_ideas"] = _ScoutReply.model_validate_json(raw).ideas
    except (TypeError, ValueError):
        update["failures"] = (_failure(role, FailureRoute.MODEL_UNCERTAIN, "model response refused"),)
    return update


def _failure(node: str, route: FailureRoute, detail: str) -> Failure:
    return Failure(node=node, route=route, detail=detail)


def bind_scout_node(
    name: str,
    model_port: MeteredCallPort,
    tracer: Tracer | None = None,
    *,
    node: ScoutNode | None = None,
    already_proposed: Callable[[ScoutIdea], bool] | None = None,
    reviewed_leads: Callable[[], set[str]] | None = None,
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
        try:
            if node is None:
                update = _model_update(name, state, runtime.context, model_port, tracer)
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
            return {"failures": (_failure(name, FailureRoute.MODEL_UNCERTAIN, "model call timed out"),)}
        except (ModelPortError, ValidationError):
            return {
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
            selected_ids = {idea.idea.id for idea in shortlist}
            if (
                not set(shortlist) <= set(candidates)
                or len(selected_ids) != len(shortlist)
                or (node is not None and any(candidate_counts[idea_id] != 1 for idea_id in selected_ids))
            ):
                shortlist = ()
                failures += (_failure(name, FailureRoute.PIN_MISMATCH, "invalid shortlist selection"),)
            # Keep the editor's preferred version when scouts return the same hypothesis or test.
            hypotheses, tests, distinct = set(), set(), []
            for scout in shortlist:
                if check := scout.research_test:
                    hypothesis = " ".join(check.hypothesis.casefold().split())
                    test = " ".join(check.free_test.casefold().split())
                    if hypothesis in hypotheses or test in tests:
                        continue
                    hypotheses.add(hypothesis)
                    tests.add(test)
                distinct.append(scout)
            shortlist = tuple(distinct)
            result["shortlist"] = shortlist
            if shortlist and update.get("proposed_terms"):
                result["proposed_terms"] = {
                    item.idea.id: update["proposed_terms"][item.idea.id] for item in shortlist
                    if not item.research_test and item.idea.id in update["proposed_terms"]
                }
        else:
            ideas = update.get("scout_ideas", ())
            result["scout_ideas"] = tuple(idea for idea in ideas if idea.world_digest == world_digest)
            if len(result["scout_ideas"]) != len(ideas):
                failures += (_failure(name, FailureRoute.PIN_MISMATCH, "scout idea digest mismatch"),)
            if any(i.research_test for i in result["scout_ideas"]):
                selected = reviewed_leads() if reviewed_leads else set()
                accepted = tuple(i for i in result["scout_ideas"] if not i.research_test or i.research_test.lead_id in selected)
                if len(accepted) != len(result["scout_ideas"]):
                    failures += (_failure(name, FailureRoute.PIN_MISMATCH, "research lead was not selected"),)
                result["scout_ideas"] = accepted
            if already_proposed:
                result["scout_ideas"] = tuple(i for i in result["scout_ideas"] if not already_proposed(i))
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
) -> dict[str, Callable]:
    if scouts is not None and set(scouts) != set(SCOUT_ROLES):
        raise ValueError("exactly the three scout roles are required")
    return {
        **{role: bind_scout_node(role, model_port, tracer, node=scouts[role] if scouts else None,
                                 already_proposed=already_proposed, reviewed_leads=reviewed_leads)
           for role in SCOUT_ROLES},
        SHORTLIST_NODE: bind_scout_node(SHORTLIST_NODE, model_port, tracer, node=editor),
    }
