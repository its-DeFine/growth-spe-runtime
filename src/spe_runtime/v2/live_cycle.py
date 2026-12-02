"""Run or resume one private, local SPE cycle. The qualified runtime owns every stage."""

import argparse
import asyncio
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.contrib.opentelemetry import OpenTelemetryPlugin, create_tracer_provider
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ..contracts import canonical, digest
from ..public_sources import saved_snapshots
from ..source_catalog import DEFAULT_CATALOG, GPU_MARKET_CATALOG, source_ids
from .claim_preview import DESK_RESULTS_NAME, DRAFT_NAME, CycleDeskResults, Draft, SourceCheckCounts, proposal_duplicate_groups
from .contracts import Pin
from .hypothesis_check import check_hypotheses
from .live_inputs import collect, knowledge, knowledge_context, opportunity, plan
from .live_prompts import source_duplicate_report
from .native_state import decode
from .native_worker import make_worker
from .native_workflow import SPEWorkflow
from .opportunity_scouts import SCOUT_ROLES, SHORTLIST_NODE
from .private_context import (
    PROFILE, IncompleteContext, binding_path, bound_pin, external_location, freeze_packet, pinned_packet, route_identity,
)
from . import edition_progress
from .provider_routing import RoutedAdapter
from .qualified_worker import (
    Runtime,
    edition_budget_port,
    edition_content,
    load_admission,
    open_worker_ledgers,
    private_dir,
    verify_edition_budget,
    worker_lease,
    workflow_identity,
    write_immutable,
)
from .receipt_verifier import OPERATOR_ROLE
from .research_notebook import Notebook
from .plan_outbox import selected_plan_approved
from .research_review import cycle_report
from .routes import FinalReviewOutcome
from .run_report import replace_file, temporal_link
from .runtime_config import RuntimeConfig, Server, Trust, parse_private_document
from .source_selection import select_sources
from .truth_loop import scope_of
from .world_research import prepare_world_research

COMPLETED_CYCLES = {"approved", "approved research plan", "no new opportunities", "no actionable opportunities"}
MACOS_OPEN = "/usr/bin/open" if sys.platform == "darwin" else None


def scheduled_terminal(current):
    finished = current.get("finished")
    return finished in COMPLETED_CYCLES or (
        finished in {"knowledge: rejected", "opportunity: rejected", "plan: rejected"}
        and bool(current.get("rejection_receipt"))
    )


def completed_plan_outcome(result, sections):
    draft = result["draft"]
    selective = selected_plan_approved(result)
    if selective:
        row = result.get("owner_plan")
        if not row or row.payload_sha256 != result["approved_digest"]:
            raise ValueError("The selected plan differs from its private outbox.")
    plan = sections.get("plan", {})
    tests = [gap.model_dump(mode="json", by_alias=True) for gap in draft.research
             if gap.discriminator == "conditional_research"]
    if selective:
        gaps = [gap.resume_condition if gap.discriminator == "conditional_research" else gap.knowledge_request
                for gap in draft.research if gap.status != "resolved"]
        if plan.get("research", []) != tests or plan.get("gaps") != gaps:
            raise ValueError("The reported research differs from the selected Plan.")
    research_only = bool(draft.research and not draft.ideas and not draft.decision_line
                         and plan.get("research", []) == tests and (tests or selective))
    if not (all(sections.get(k, {}).get("phase") == "completed"
                and sections[k].get("decision") in ("approve", "change") for k in ("knowledge", "opportunity", "plan"))
            and plan["decision"] == ("change" if selective else "approve")
            and plan["plans"] == [idea.model_dump(mode="json", by_alias=True) for idea in draft.ideas]
            and (plan["plans"] or research_only)):
        raise ValueError("The final report does not confirm the signed private plan.")
    return "approved research plan" if research_only else "approved"


def rejection_receipt(runtime, workflow_id, kind, result):
    decision = result["edition_decision"].model_dump() if kind == "knowledge" else result
    if decision.get("approved_digest") is not None:
        return None
    for row in runtime.journal.receipt_ledger(workflow_id + "/review").records():
        if row.receipt_id == decision.get("receipt_id") and row.envelope_digest == decision.get("receipt_digest"):
            return row.receipt_id
    return None


class RunnerBusy(ValueError):
    pass


@contextmanager
def runner_lease(state):
    with (state / "runner.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunnerBusy("A cycle runner already owns this state directory") from None
        yield


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    replace_file(path, canonical(data))


def load_cycle(state, *, new=False, source_catalog=DEFAULT_CATALOG, private_v1=False):
    path = state / "current.json"
    current = read(path) if path.exists() else {}
    if new and current and not current.get("finished"):
        raise ValueError("This cycle is still active. Resume it with the original command.")
    if not new and current.get("finished") and current["finished"] not in COMPLETED_CYCLES:
        raise ValueError(
            f"The last cycle stopped at {current['finished']}. Inspect its report before starting another."
        )
    expired_intake = (
        current
        and not current.get("stages")
        and datetime.now(UTC) >= datetime.fromisoformat(current["started"]) + timedelta(days=1)
    )
    if new or not current or current.get("finished") in COMPLETED_CYCLES or expired_intake:
        source_ids(source_catalog)
        now = datetime.now(UTC)
        current = {
            "cycle": now.strftime("live-%Y%m%dT%H%M%SZ-") + uuid4().hex[:8],
            "started": now.isoformat(),
            "source_catalog": source_catalog,
            **({"profile": PROFILE, "private_context_state": "incomplete_context"} if private_v1 else {}),
        }
        save(path, current)
    return current


def bind_cycle_context(template, config, state, current):
    """Under the runner lease, bind once before any collection, model call or owner action."""
    external_location(template)
    external_location(state)
    content = edition_content(state)
    journal = binding_path(state, current["cycle"])
    try:
        private_dir(journal.parent)
        if journal.exists():
            pin = bound_pin(journal, current["cycle"], config["models"], current.get("private_context"))
            pinned_packet(content, pin)
        elif "private_context" in current:
            raise IncompleteContext("Incomplete context: the original cycle binding is unavailable.")
        else:
            location = config.get("private_context_file")
            if not isinstance(location, str) or not location.strip():
                raise IncompleteContext("Incomplete context: configure private_context_file for this v1 cycle.")
            private_dir(state / "content")
            routes = route_identity(config["models"])
            pin = freeze_packet(content, template.parent / location)
            binding = {"cycle": current["cycle"], "models": routes,
                       "private_context": pin.model_dump(mode="json")}
            if (config.get("phoenix_grading") or {}).get("enabled") is True:
                from .phoenix_grading import previous_role_grades

                settings = RuntimeConfig.model_validate_json(json.dumps(config))
                before = datetime.fromisoformat(current["started"])
                scope = scope_of(settings.server.namespace, knowledge_context(current["cycle"], before))
                grades = previous_role_grades(state, config=settings, cycle=current["cycle"], scope=scope, before=before)
                binding["role_coaching"] = {
                    "scope": scope, "settings": digest(settings.phoenix_grading.model_dump(mode="json")), "stages": grades,
                }
            write_immutable(journal, canonical(binding).encode())
    except (ValueError, KeyError, TypeError, OSError) as error:
        changed = {**current, "private_context_state": "incomplete_context"}
        if changed != current:
            save(state / "current.json", changed)
        if isinstance(error, IncompleteContext):
            raise
        raise IncompleteContext("Incomplete context: the private binding could not be recorded or verified.") from None
    changed = {**current, "private_context_state": "bound", "private_context": pin.model_dump(mode="json")}
    if current != changed:
        current.update(changed)
        save(state / "current.json", current)


def prepare_cycle_draft(state, current, namespace):
    path = state / DRAFT_NAME
    cycle = current["cycle"]
    with (state / "claim-review-draft.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            return
        if read(state / "current.json")["cycle"] != cycle:
            raise ValueError("The cycle changed before its review draft was prepared.")
        raw = path.read_bytes()
        draft = Draft.model_validate_json(raw)
        if draft.cycle == cycle:
            return
        archive = private_dir(state / "review-drafts")
        write_immutable(archive / (sha256(raw).hexdigest() + ".json"), raw)
        context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
        scope = scope_of(namespace, context)
        # Source choices have stable keys. Desk proposals are specific to one cycle.
        fresh = Draft(scope=scope, cycle=cycle, choices=draft.choices if draft.scope == scope else {})
        replace_file(path, fresh.model_dump_json())


def admit(root, config, current, manifest):
    state = root / config["state_dir"]
    body = manifest.model_dump_json(by_alias=True).encode()
    key = sha256(body).hexdigest()
    write_immutable(state / "admissions" / f"{key}.json", body)
    current.setdefault("stages", {})[manifest.kind] = key
    save(state / "current.json", current)
    return key


def freeze_yt_funding(root, state, current, content):
    """Read the opted-in wallet once, including an incomplete observation on a failed read."""
    from .contracts import Pin
    from .yt_funding import WalletFunding, read_wallet_funding

    if current.get("yt_funding"):
        ref = Pin.model_validate(current["yt_funding"])
        content.get(ref, WalletFunding)
        return ref
    try:
        wallet = (root / "yt-receiving-wallet.txt").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        observed = WalletFunding(as_of=datetime.now(UTC), basis="matured_net_interest",
                                 status="incomplete", budget_usd=None, positions=(),
                                 coverage="unavailable", issues=("Private receiving-wallet setting could not be read.",))
    else:
        observed = read_wallet_funding(wallet)
    ref = content.put("yt-funding", observed)
    current["yt_funding"] = ref.model_dump(mode="json")
    save(state / "current.json", current)
    return ref


def trace_settings():
    endpoint = "http://127.0.0.1:4318/v1/traces"
    try:
        # An empty OTLP protobuf message is a valid export with zero spans.
        with httpx.Client(timeout=1, trust_env=False, follow_redirects=False) as client:
            response = client.post(endpoint, content=b"", headers={"Content-Type": "application/x-protobuf"})
            if response.status_code == 200 and response.headers.get("content-type", "").startswith(
                "application/x-protobuf"
            ):
                return {"enabled": True, "endpoint": endpoint}
    except httpx.HTTPError:
        pass
    return {"enabled": False}


def open_review_report(state, current, report, kind, run, binding):
    review = {"run": run, "binding": binding}
    if MACOS_OPEN is None or current.get("opened_review") == review:
        return
    try:
        stage = read(report.with_name("stages.json")).get(kind, {})
        if not report.is_file() or stage.get("phase") != "awaiting_review" or stage.get("binding_digest") != binding:
            raise ValueError("The report does not match the pending review.")
        subprocess.run([MACOS_OPEN, str(report)], check=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Could not open the {kind} report automatically. {exc}", file=sys.stderr, flush=True)
        return
    current["opened_review"] = review
    save(state / "current.json", current)


async def wait_stage(runtime, handle, key, report, current, owner_review=None, *, open_report=True):
    result = asyncio.create_task(handle.result())
    last = None
    query_failures = 0
    try:
        while not result.done():
            done, _ = await asyncio.wait({result}, timeout=2)
            if done:
                break
            try:
                gate = await handle.query(SPEWorkflow.pending, rpc_timeout=timedelta(seconds=5))
                if gate and gate.token != last:
                    values = decode(await handle.query(SPEWorkflow.state, rpc_timeout=timedelta(seconds=5)))
                query_failures = 0
            except RPCError as exc:
                # A query to a replaced poller can expire with CANCELLED on the loopback server.
                query_failures += 1
                if query_failures < 4 and exc.status in (
                    RPCStatusCode.CANCELLED, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.FAILED_PRECONDITION,
                ):
                    continue
                raise
            if gate and gate.token != last:
                if gate.channel != "human_approval":
                    raise ValueError(f"Unexpected pending input: {gate.channel}")
                last = gate.token
                path = report.parent / "pending-review.json"
                subject = (
                    values["artifact"].pin
                    if values.get("artifact")
                    else Pin(
                        id="opportunities", version="1", sha256=gate.payload["binding"]["artifact_digest"]
                    )
                )
                kind = runtime.admissions[key].kind
                if kind == "knowledge":
                    checked = source_duplicate_report(runtime.content, runtime.admissions[key])
                    counts = None
                    if checked is not None:
                        counts = {field: checked["counts"][field] for field in SourceCheckCounts.model_fields}
                    desks = CycleDeskResults(cycle=current["cycle"], desk_results=values["desk_results"],
                                             source_check=counts)
                    # The bookmarked research may have reviewed proposals and source-check notes.
                    # The formal stage still uses its own native result and report.
                    if (not owner_review or not owner_review.artifact_click
                            or cycle_report(runtime.state, current["cycle"], DESK_RESULTS_NAME) is None):
                        save(runtime.state / DESK_RESULTS_NAME, desks.model_dump(mode="json"))
                    repeats = proposal_duplicate_groups(desks.desk_results)
                    print(f"Agent suggestions checked for repeats: {sum(len(group) - 1 for group in repeats.values())} repeated.",
                          flush=True)
                save(
                    path,
                    dict(
                        workflow=handle.id,
                        run=handle.result_run_id,
                        admission=key,
                        subject=subject.model_dump(),
                        **gate.payload,
                    ),
                )
                edition_progress.emit(stage=kind, operation="awaiting_owner_review")
                edition_progress.milestone(f"{kind}/review", f"{kind.title()} is ready for your review. "
                                          "The edition is waiting for your decision.")
                if not owner_review and open_report:
                    open_review_report(runtime.state, current, report, kind, handle.result_run_id,
                                       gate.payload["binding_digest"])
                if owner_review and owner_review.artifact_click:
                    print(f"Opening the bound {kind.title()} review. Waiting for your decision.", flush=True)
                else:
                    print(
                        f"Signed review required. Read {report}\nReview binding: {path}\n"
                        "Review individual items: scripts/review.sh items\n"
                        f"Inspect: scripts/review.sh show --cli\n"
                        f"Whole stage: scripts/review.sh approve or scripts/review.sh reject",
                        flush=True,
                    )
                if owner_review:
                    await owner_review.gate(kind, path, handle)
        return decode(await result)
    finally:
        if not result.done():
            result.cancel()
            await asyncio.gather(result, return_exceptions=True)


def finish_empty_opportunity(runtime, current, handle, result, *, open_report=False):
    """Under the runner lease, close only the current stage's completed, empty native result."""
    if result.get("shortlist") != () or current.get("finished") not in (
        None, "opportunity: no signed output", "no new opportunities",
    ):
        return False
    stages = current["stages"]
    manifest = runtime.admissions.get(stages.get("opportunity"))
    if (set(stages) != {"knowledge", "opportunity"} or not manifest or manifest.kind != "opportunity"
            or manifest.cycle_id != current["cycle"] or runtime.workflow_id(manifest) != handle.id
            or result.get("bundle") != manifest.bundle or result.get("world_digest") != manifest.edition.edition.sha256):
        return False
    decision = result.get("decision")
    if decision is None:
        # A successful editor can shortlist zero ideas even on the first cycle. Require the
        # four bound model calls and the completed triage body, including the native error fields.
        body = result.get("draft_body") or {}
        calls = sorted(row.step_id for row in result.get("usage", ()) if row.model_call)
        if (calls != sorted((*SCOUT_ROLES, SHORTLIST_NODE)) or result.get("failures") != ()
                or result.get("refusals") != () or result.get("case_refusals") != {}
                or body.get("world") != result["world_digest"] or body.get("candidates") != []
                or any(result.get(field, "missing") is not None for field in (
                    "decision", "interrupt_payload", "committed_digest", "approved_digest", "receipt_id"
                ))):
            return False
    elif decision not in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE) or not result.get("committed_digest"):
        return False

    report = runtime.reports.path / digest(runtime.cycle_key(manifest)) / "report.html"
    stage = read(report.with_name("stages.json")).get("opportunity", {})
    history = temporal_link(runtime.config.temporal_ui_base, runtime.config.server.namespace, handle.id,
                            handle.result_run_id)
    if (not handle.result_run_id or read(runtime.state / "current.json") != current or not report.is_file()
            or stage.get("phase") != "completed" or stage.get("temporal") != history
            or stage.get("decision") != decision or stage.get("opportunities") != []):
        raise ValueError("The current cycle and its completed Opportunity report must match the native result.")
    current["finished"] = "no new opportunities"
    save(runtime.state / "current.json", current)
    edition_progress.milestone("opportunity/empty",
                              "The editor kept no opportunities. There was nothing to send to planning." if decision is None
                              else "No opportunities remained after review. There was nothing to send to planning.")
    print(f"No new opportunities to plan. Private report: {report}", flush=True)
    if open_report and MACOS_OPEN:
        try:
            subprocess.run([MACOS_OPEN, str(report)], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Could not open the completed Opportunity report. {exc}", file=sys.stderr, flush=True)
    return True


def usage(runtime, workflow):
    with closing(runtime.ledger.connect()) as db:
        rows = db.execute("SELECT usage,refusal FROM provider_calls WHERE scope=?", (workflow,)).fetchall()
    measured = [
        json.loads(raw)["tokens"]
        for raw, _ in rows
        if raw and json.loads(raw)["tokens"]["state"] == "measured"
    ]
    return {
        "calls_reserved": len(rows),
        "measured": len(measured),
        "input_tokens": sum(t["input_tokens"] for t in measured),
        "output_tokens": sum(t["output_tokens"] for t in measured),
        "refused": sum(bool(r) for _, r in rows),
    }


def prepare_source_review(template, state, current, snapshots, *, discovery=False, existing_only=False):
    """Pin each research step's released inputs and outputs under the Knowledge stage budget."""
    config = parse_private_document(template.read_bytes(), RuntimeConfig.model_validate_json, "runtime configuration")
    cycle = current["cycle"]
    context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
    scope = workflow_identity(config.server.namespace, "knowledge", context)
    step = "source-discovery" if discovery else "source-selection"
    edition_progress.emit(stage="knowledge", operation="source_discovery" if discovery else "source_selection",
                          scope=scope)
    if existing_only:
        path = state / "activity-journal.db"
        if not path.is_file():
            if (state / "provider-ledger.db").exists() or path.with_suffix(".db.locks").exists():
                raise ValueError("incomplete worker state: missing activity-journal.db")
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as existing:
            if not existing.execute("SELECT 1 FROM effects WHERE operation=? AND stage=?", (scope, step)).fetchone():
                return None
    adapter = RoutedAdapter(config.models, enabled=config.live_models)
    journal, ledger = open_worker_ledgers(state, adapter, config.budget)
    content = private_dir(state / "content")

    def frozen(db, stage, make):
        receipt = db.execute("SELECT digest FROM effects WHERE operation=? AND stage=?", (scope, stage)).fetchone()
        if receipt:
            data = (content / receipt[0]).read_bytes()
            if sha256(data).hexdigest() != receipt[0]:
                raise ValueError("Source review differs from its recorded digest")
            return json.loads(data)
        data = make()
        body = canonical(data).encode()
        key = sha256(body).hexdigest()
        write_immutable(content / key, body)
        with db:
            db.execute("INSERT INTO effects VALUES(?,?,?)", (scope, stage, key))
        return data

    with closing(journal.connect()) as db:
        if not existing_only:
            inventory = digest(snapshots)

            def guidance():
                notebook = Notebook(state, scope_of(config.server.namespace, context))
                released = notebook.source_review_inputs(cycle, discovery=discovery)
                return {"cycle": cycle, "inventory": inventory, **released,
                        **({"private_context": current["private_context"]} if "private_context" in current else {})}

            inputs = frozen(db, step + "-inputs", guidance)
            if (inputs["cycle"] != cycle or inputs["inventory"] != inventory
                    or inputs.get("private_context") != current.get("private_context")):
                raise ValueError("Saved source intake differs from the frozen source review inputs")

        def search(engine, query):
            from .public_search import PublicSearchError, search_public
            from .source_discovery import PublicSearchOutcomeError

            key = digest([engine, query])
            reserved = "source-discovery-reserved/" + key
            results = "source-discovery-response/" + key

            def fetch():
                prior = db.execute(
                    "SELECT stage FROM effects WHERE operation=? AND stage GLOB 'source-discovery-reserved/*'",
                    (scope,),
                ).fetchall()
                if (reserved,) in prior:
                    return {"status": "uncertain", "detail": "The search was dispatched without a recorded response."}
                if len(prior) >= 3:
                    raise ValueError("This cycle has already dispatched its three public searches")
                frozen(db, reserved, lambda: {"engine": engine, "query": query})
                try:
                    hits = search_public(engine, query)
                except PublicSearchError as exc:
                    # The public client reports fixed service/HTTP errors without response bodies.
                    return {"status": "failed", "detail": str(exc)}
                return {"status": "completed", "hits": hits}

            response = frozen(db, results, fetch)
            if response["status"] != "completed":
                raise PublicSearchOutcomeError(response["status"], response["detail"])
            return response["hits"]

        def review():
            packet = (pinned_packet(edition_content(state), inputs["private_context"])
                      if "private_context" in inputs else None)
            with db:
                verify_edition_budget(db, config, context, cycle, enroll=True)
            port = edition_budget_port(ledger, config.server.namespace, "knowledge", context, cycle, config=config)
            if discovery:
                from .source_discovery import discover_sources

                guided = inputs.get("discovery_version", 1) >= 2
                result = discover_sources(port, cycle, snapshots, feedback=inputs["feedback"], search=search,
                                          guided_planning=guided, working_context=inputs.get("working_context", ()),
                                          private_context=packet)
                if guided:
                    from itertools import zip_longest
                    from .public_search import read_discovery_lead

                    # Give each search a first read before taking another result from the same search.
                    groups = [[(row, hit) for hit in row["links"]] for row in result["searches"]]
                    candidates = (pair for group in zip_longest(*groups) for pair in group if pair)
                    evidence = []
                    for row, hit in candidates:
                        if len(evidence) >= 3:
                            break
                        observed = frozen(db, "source-discovery-read/" + digest(hit["url"]),
                                          lambda: read_discovery_lead(hit))
                        evidence.append({**observed, "lead_url": hit["url"], "title": hit["title"],
                                         "gap": row["gap"], "query": row["query"], "why": hit["reason"]})
                    result["evidence"] = evidence
                return result
            selected = select_sources(port, cycle, snapshots, coaching=inputs["coaching"], context=inputs["hypotheses"],
                                      working_context=inputs.get("working_context", ()), private_context=packet)
            selected["claim_coaching"] = [row for row in inputs["coaching"] if row["item_kind"] == "claim"]
            selected["checks"] = check_hypotheses(port, cycle, snapshots, inputs["hypotheses"])
            return selected

        result = frozen(db, step, review)
    save(state / (step + ".json"), result)
    if edition_progress.writer is not None:
        summary = edition_progress.discovery_summary(result) if discovery else edition_progress.selection_summary(result)
        edition_progress.milestone(step, summary)
    return result


async def run_cycle(template, *, collect_only=False, select_sources_only=False, discover_sources_only=False, new=False,
                    owner_review=None, v1=False, expected_cycle=None):
    root = template.resolve().parent
    config = read(template)
    required = v1 or "private_context_file" in config
    if required:
        external_location(template)
        external_location(root / config["state_dir"])
    state = private_dir(root / config["state_dir"])
    server = Server.model_validate(config["server"])
    if server.auth != "local-dev":
        raise ValueError("The live runner requires the local Temporal development server")
    with runner_lease(state):
        if expected_cycle is not None:
            if new or select_sources_only or discover_sources_only or collect_only or owner_review:
                raise ValueError("A scheduled resume must run only its reserved cycle.")
            current = read(state / "current.json")
            if current["cycle"] != expected_cycle:
                raise ValueError("The scheduled cycle is no longer current.")
            if scheduled_terminal(current):
                return
            if current.get("finished"):
                raise ValueError("The scheduled cycle stopped and needs inspection.")
        elif select_sources_only or discover_sources_only:
            if new or collect_only or (select_sources_only and discover_sources_only):
                raise ValueError("Choose one research step on the saved cycle, after collection")
            if not (state / "current.json").exists():
                raise ValueError("No saved cycle. First run scripts/run_live_cycle.sh --collect-only")
            current = read(state / "current.json")
        elif owner_review:
            # Keep the owner's exact reviewed intake. Ordinary scheduler runs may start a fresh one.
            current = read(state / "current.json")
        else:
            current = load_cycle(state, new=new, source_catalog=config.get("source_catalog", DEFAULT_CATALOG),
                                 private_v1=required)
        if current.get("profile") == PROFILE:
            bind_cycle_context(template, config, state, current)
        elif required:
            raise IncompleteContext("Incomplete context: this existing cycle predates v1. Use a separate private v1 state.")
        if owner_review:
            owner_review.prepare(current)
        cycle = current["cycle"]
        if not (select_sources_only or discover_sources_only):
            prepare_cycle_draft(state, current, server.namespace)
        print(f"Cycle {cycle}", flush=True)
        catalog = current.get("source_catalog", DEFAULT_CATALOG)
        if discover_sources_only:
            admitted = bool(current.get("stages"))
            snapshots = None if admitted else saved_snapshots(state, cycle, catalog)
            result = prepare_source_review(template, state, current, snapshots, discovery=True, existing_only=admitted)
            if result is None:
                print("This existing Knowledge admission predates public discovery.")
            else:
                searches = result["searches"]
                leads = sum(len(row["links"]) for row in searches)
                print(f"Public discovery: {len(searches)} searches, {leads} leads. "
                      f"Review: {state / 'source-discovery.json'}", flush=True)
            return
        if select_sources_only:
            if current.get("stages"):
                admitted = load_admission(state, current["stages"]["knowledge"])
                if admitted.source_selection is None:
                    print("This existing Knowledge admission predates source selection.")
                    return
                raw = edition_content(state).read(admitted.source_selection)
                if sha256(raw).hexdigest() != admitted.source_selection.sha256:
                    raise ValueError("Admitted source selection differs from its digest")
                save(state / "source-selection.json", json.loads(raw))
            else:
                snapshots = saved_snapshots(state, cycle, catalog)
                selection = prepare_source_review(template, state, current, snapshots)
                print(f"Reviewed {len(selection['rows'])} saved public records.", flush=True)
            print(f"Source review: {state / 'source-selection.json'}", flush=True)
            return
        client = None
        provider = None
        if not collect_only:
            provider = create_tracer_provider()
            trace.set_tracer_provider(provider)
            client = await server.connect(plugins=[OpenTelemetryPlugin()])
            await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=server.namespace), timeout=timedelta(seconds=5)
            )
            print(
                f"Temporal namespace {server.namespace} is up. Dashboard: {config['temporal_ui_base']}",
                flush=True,
            )
        if not current.get("stages"):
            edition_progress.emit(stage="knowledge", operation="source_collection")
            edition_progress.milestone("knowledge/intake", "Knowledge is checking the public sources for this edition.")
            prior_reviews = (state / "source-selection.json", state / "source-discovery.json")
            if owner_review or any(path.exists() and read(path)["cycle"] == cycle for path in prior_reviews):
                snapshots = saved_snapshots(state, cycle, catalog)
            else:
                snapshots = collect(state, cycle, datetime.fromisoformat(current["started"]), catalog)
            if collect_only:
                print("Collection complete. Run scripts/review.sh items to review the proposed claims and save your choices before signing.")
                return
            trust = Trust.model_validate(config["trust"])
            operator_trust = trust.verifier(root, None, role=OPERATOR_ROLE)
            operators = [
                issuer.issuer
                for issuer in operator_trust.registry.issuers
                if OPERATOR_ROLE in issuer.roles and trust.audience in issuer.audiences
            ]
            trust.verifier(root, None)
            prior = state / "approved-edition.json"
            selection = prepare_source_review(template, state, current, snapshots)
            discovery = prepare_source_review(template, state, current, snapshots, discovery=True)
            if owner_review:
                owner_review.check_cycle(current)
            context = knowledge_context(cycle, datetime.fromisoformat(current["started"]))
            if catalog == GPU_MARKET_CATALOG:
                edition_progress.emit(stage="knowledge", operation="world_research")
                ballot = prepare_world_research(template, state, current, snapshots, selection, context)
                if edition_progress.writer is not None and ballot is not None:
                    edition_progress.milestone("knowledge/world", edition_progress.world_summary(ballot))
            manifest = knowledge(
                state,
                cycle,
                snapshots,
                operators,
                Pin.model_validate(read(prior)) if prior.exists() else None,
                selection=selection, source_catalog=catalog,
                private_context=(Pin.model_validate(current["private_context"]) if "private_context" in current else None),
                discovery_evidence=(discovery or {}).get("evidence", ()),
                working_context=Notebook(state, scope_of(server.namespace, context)).working_context(),
            )
            admit(root, config, current, manifest)
        elif collect_only:
            print("Source inputs are already pinned for this cycle.")
            return

        config["trace"] = trace_settings()
        if config["trace"]["enabled"]:
            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=config["trace"]["endpoint"]))
            )
        print("Local OTLP export " + ("enabled" if config["trace"]["enabled"] else "off"), flush=True)
        try:
            result = previous = None
            for kind in ("knowledge", "opportunity", "plan"):
                edition_progress.emit(stage=kind, operation="stage_workflow")
                if kind == "opportunity":
                    edition_progress.milestone("opportunity/scouting", "Opportunity is checking the approved edition for ideas.")
                elif kind == "plan":
                    edition_progress.milestone("plan/drafting", "Planning is preparing a draft from the reviewed opportunities.")
                key = current["stages"].get(kind)
                if key is None:
                    if owner_review:
                        owner_review.preparing(kind)
                    # The owner can cite facts in the new edition while reviewing Knowledge.
                    # Freeze these terms with Opportunity so Plan and retries use the same inputs.
                    content = edition_content(state)
                    if kind == "opportunity":
                        funding = freeze_yt_funding(root, state, current, content)
                        projections = state / "planning.json"
                        current["planning"] = read(projections) if projections.exists() else {}
                        manifest = opportunity(content, previous, result, current["planning"], yt_funding=funding)
                    else:
                        manifest = plan(content, previous, result, current["planning"])
                    key = admit(root, config, current, manifest)
                previous = load_admission(state, key)
                active = root / "active.json"
                save(active, {**config, "admissions": list(current["stages"].values())})
                runtime = Runtime(active, tracer=provider.get_tracer("spe-runtime"))
                runtime.reports.preview_config = template.resolve()
                runtime.check()
                edition_progress.emit(scope=runtime.workflow_id(previous))
                report = runtime.reports.path / digest(runtime.cycle_key(previous)) / "report.html"
                with worker_lease(state):
                    async with make_worker(client, server.task_queue, runtime.handler()):
                        try:
                            handle = await runtime.start(client, key)
                        except WorkflowAlreadyStartedError as exc:
                            handle = client.get_workflow_handle(
                                runtime.workflow_id(previous), run_id=exc.run_id
                            )
                        print(
                            f"{kind}: {handle.id} {handle.result_run_id}\n"
                            f"{temporal_link(config['temporal_ui_base'], server.namespace, handle.id, handle.result_run_id)}"
                            f"\nReport: {report}",
                            flush=True,
                        )
                        result = await wait_stage(runtime, handle, key, report, current, owner_review,
                                                  open_report=expected_cycle is None)
                counts = usage(runtime, handle.id)
                print(f"{kind} model usage: {canonical(counts)}", flush=True)
                outcome = result.get("decision")
                if kind == "knowledge":
                    decision = result.get("edition_decision")
                    outcome = decision.decision if decision else None
                    approved = (
                        decision
                        and outcome in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE)
                        and decision.artifact.pin.sha256 == decision.approved_digest
                        and decision.artifact.review
                    )
                    if approved:
                        save(state / "approved-edition.json", decision.artifact.pin.model_dump())
                        edition_progress.milestone("knowledge/decision", "You approved Knowledge. Opportunity can now use "
                                                  "the approved edition." if outcome == FinalReviewOutcome.APPROVE else
                                                  "You approved changes to Knowledge. Opportunity can now use the revised edition.")
                elif kind == "opportunity":
                    approved = outcome in (FinalReviewOutcome.APPROVE, FinalReviewOutcome.CHANGE) and result.get(
                        "committed_digest"
                    )
                    if finish_empty_opportunity(runtime, current, handle, result,
                                                open_report=bool(owner_review and owner_review.artifact_click)):
                        return
                    if (result.get("shortlist") == () and result.get("failures") and not outcome
                            and "plan" not in current["stages"]):
                        edition_progress.emit(no_shortlist=True)
                    tested_leads = {row.idea.id for row in result.get("shortlist", ())}
                    research = any(gap.discriminator == "conditional_research" and gap.candidate.id in tested_leads
                                   for gap in result.get("gaps", ()))
                    if approved and previous.edition.offer_evidence is not None and not (result.get("cases") or research):
                        current["finished"] = "no actionable opportunities"
                        save(state / "current.json", current)
                        edition_progress.milestone("opportunity/empty", "The reviewed opportunities supported no plan actions. "
                                                  "The edition ended at Opportunity.")
                        print(f"The reviewed opportunities have no supported plan actions. Read the gaps in {report}.", flush=True)
                        return
                else:
                    approved = result.get("draft") and (outcome == FinalReviewOutcome.APPROVE or selected_plan_approved(result))
                if not approved:
                    explicit = expected_cycle or (owner_review and owner_review.artifact_click)
                    # A signed item ballot can decline every Plan item on either review entry point.
                    plan_items_declined = kind == "plan" and result.get("draft") is None
                    if (explicit or plan_items_declined) and outcome == FinalReviewOutcome.REJECT:
                        receipt = rejection_receipt(runtime, handle.id, kind, result)
                        if receipt:
                            current.update(finished=f"{kind}: rejected", rejection_receipt=receipt)
                            save(state / "current.json", current)
                            edition_progress.milestone(f"{kind}/decision", f"You declined {kind.title()}. "
                                                      "The edition ended at your decision.")
                            print(f"You rejected {kind.title()}. Private report: {report}", flush=True)
                            return
                    current["finished"] = f"{kind}: no signed output"
                    save(state / "current.json", current)
                    raise ValueError(
                        f"{current['finished']}. Inspect {report} for the decision, gaps or missing inputs."
                    )
            sections = read(report.parent / "stages.json")
            if not report.is_file():
                raise ValueError("The final private report is missing.")
            current["finished"] = completed_plan_outcome(result, sections)
            research_only = current["finished"] == "approved research plan"
            save(state / "current.json", current)
            edition_progress.milestone("plan/approved", "You approved a plan for further research." if research_only else
                                      "You approved the plan. The edition is complete.")
            print(f"Three stages approved. Private report: {report}", flush=True)
        finally:
            provider.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--collect-only", action="store_true", help="Collect this cycle's public inputs without models")
    operation.add_argument("--select-sources", action="store_true",
                           help="Review the saved public inputs using the Knowledge model budget before signing")
    operation.add_argument("--discover-sources", action="store_true",
                           help="Find new public leads with up to three searches for the saved cycle")
    parser.add_argument("--v1", action="store_true", help="Require a bound private context before starting or resuming")
    parser.add_argument("--expected-cycle", help="Resume only this reserved cycle, including older pending intake")
    parser.add_argument("--new", action="store_true", help="Start a fresh cycle after inspecting a closed run")
    parser.add_argument("--progress-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    edition_progress.writer = args.progress_fd
    os.umask(0o077)
    try:
        asyncio.run(run_cycle(args.config, collect_only=args.collect_only, select_sources_only=args.select_sources,
                              discover_sources_only=args.discover_sources, new=args.new, v1=args.v1,
                              expected_cycle=args.expected_cycle))
    except KeyboardInterrupt:
        sys.exit("Stopped local worker. Rerun the command to resume the same pending cycle.")
    except (ValueError, OSError, RuntimeError, RPCError) as exc:
        edition_progress.emit(reason=edition_progress.failure(exc))
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
