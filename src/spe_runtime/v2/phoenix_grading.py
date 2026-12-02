"""Publish opt-in review text to a pinned Phoenix project and read its role annotations."""

import argparse
import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from ..contracts import digest
from .role_evaluator import CRITERIA, RUBRIC
from .runtime_config import PhoenixGrading

# Only these fields from a model request or reply may supply review text. The
# full request and response remain in the worker; their hashes identify them.
_FIELDS = {
    'excerpt', 'statement', 'proposal', 'beneficiary', 'constraint', 'exchange', 'demand_path',
    'basis', 'conjecture', 'hypothesis', 'free_test', 'missing_evidence', 'stop_rule',
    'requested_scope', 'knowledge_request', 'resume_condition', 'revisit_trigger', 'detail', 'reason',
    'counter_reason', 'response', 'action', 'measure', 'checkpoint', 'disposition', 'test_resources',
    'integration', 'continuity', 'outcome', 'verdict', 'idea_ids', 'text',
}
_CHILDREN = {
    'result', 'ideas', 'research', 'research_test', 'design', 'findings', 'proposals', 'decisions',
    'candidates', 'actions', 'returns', 'reasons', 'counter_reasons', 'gaps', 'shortlist', 'plans',
    'cases', 'targets', 'coverage', 'challenge',
}
_PRIVATE = re.compile(
    r"private|working_context|owner_premise|operator_statement|wallet|treasury|funding|budget|feedback|comment|calibration|secret|credential|api_key|auth_token|password",
    re.IGNORECASE,
)
_SECRET = re.compile(
    r"(?:-----BEGIN [^-]*(?:KEY|CERTIFICATE)|(?:bearer|password|api[_ -]?key|secret|token)\s*[:=]|\b(?:sk-|gh[pousr]_|xox[baprs]-)[\w-]{8,}|\b0x[0-9a-f]{40,}\b|https?://[^\s]+[?@]|/(?:Users|home)/)",
    re.IGNORECASE,
)
_ROLES = {
    "knowledge": {"desk_analyst", "reviewer"},
    "opportunity": {
        "buyer_scout",
        "capability_scout",
        "market_transfer_scout",
        "synthesis_editor",
        "challenger",
        "reviewer",
    },
    "plan": {"plan_writer", "reviewer"},
}


def _values(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _values(item)
    elif isinstance(obj, dict):
        for item in obj.values():
            yield from _values(item)


def _private_values(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _PRIVATE.search(key):
                yield from _values(value)
            else:
                yield from _private_values(value)
    elif isinstance(obj, (list, tuple)):
        for row in obj:
            yield from _private_values(row)


def review_text(request, output, role):
    hidden = {word.casefold() for word in _private_values(request) if len(word.strip()) >= 8}
    for value in tuple(hidden):
        words = value.split()
        hidden.update(" ".join(words[i : i + 6]) for i in range(len(words) - 5))

    def clean(value):
        if not isinstance(value, str):
            return ""
        text = " ".join(value.split())
        if not text or _SECRET.search(text) or any(word in text.casefold() for word in hidden):
            return ""
        return text[:600]

    def rows(value, *, depth=0):
        if depth > 7:
            return
        if isinstance(value, (list, tuple)):
            for item in value[:16]:
                yield from rows(item, depth=depth + 1)
        elif isinstance(value, dict):
            for key, part in value.items():
                if key in _FIELDS:
                    for leaf in part if isinstance(part, (tuple, list)) else [part]:
                        if safe := clean(leaf):
                            yield f"{key}: {safe}"
                if key == "actions" and isinstance(part, dict):
                    for actions in part.values():
                        yield from rows(actions, depth=depth + 1)
                elif key in _CHILDREN:
                    yield from rows(part, depth=depth + 1)

    evidence = []
    for entry in request.get("source_excerpts_as_data", ()):
        if isinstance(entry, dict) and (excerpt := clean(entry.get("excerpt"))):
            citation = clean(entry.get("citation_id")) or clean(entry.get("url"))
            evidence.append("source" + (f" {citation}" if citation else "") + ": " + excerpt)
    for lead in request.get("owner_reviewed_research_as_data", ()):
        if (isinstance(lead, dict) and re.search(r"https?://", str(lead.get("source", "")))
                and (safe := clean(lead.get("statement")))):
            evidence.append("reviewed source: " + safe)
    for key in ("ideas", "draft", "candidates", "cases"):
        evidence.extend(rows(request.get(key)))
    for row in request.get("reviewed_facts_as_data", ()):
        if (isinstance(row, dict) and str((row.get("pin") or {}).get("id", "")).startswith("observation:")
                and (safe := clean(row.get("text")))):
            evidence.append("reviewed observation: " + safe)
    public_facts = [row.get("fact") for row in request.get("facts", ()) if isinstance(row, dict)]
    for row in [*public_facts, *request.get("observations_as_data", ())]:
        if (isinstance(row, dict) and row.get("provenance") == "sourced"
                and not _PRIVATE.search(str(row.get("slot", ""))) and (safe := clean(row.get("value")))):
            evidence.append("observation: " + safe)
    for group in (request.get("reasons") or {}).values() if isinstance(request.get("reasons"), dict) else ():
        evidence.extend(rows(group))
    for key in ("verified_terms",):
        for item in (request.get(key) or {}).values() if isinstance(request.get(key), dict) else ():
            evidence.extend(rows(item))
    result = list(rows(output))
    task = clean(request.get("task")) or clean(request.get("output_instruction")) or role
    left = "\n".join(dict.fromkeys(evidence))[:6000]
    right = "\n".join(dict.fromkeys(result))[:6000]
    substantive = any(
        not line.startswith(("outcome:", "verdict:", "disposition:", "integration:", "idea_ids:"))
        for line in result
    )
    return f"Task: {task}\nSupplied material:\n{left}", right, bool(left and substantive)


def _config(config):
    if config is None:
        return None
    if hasattr(config, "model_dump"):
        config = config.model_dump(mode="json")
    if "project" not in config:
        config = config.get("phoenix_grading")
    return PhoenixGrading.model_validate(config) if config and config.get("enabled") is True else None


def _journal(state):
    db = sqlite3.connect(Path(state) / "phoenix-role-work.sqlite", timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS work(id TEXT PRIMARY KEY, destination TEXT NOT NULL,
               scope TEXT NOT NULL, cycle TEXT NOT NULL, created TEXT NOT NULL, packet TEXT NOT NULL,
               project_id TEXT, agent_grades TEXT)""")
    return db


def _destination(config):
    return digest([config.endpoint.rstrip("/"), config.project])


def _client(config):
    key = os.environ.get(config.api_key_ref) if config.api_key_ref else None
    if config.api_key_ref and not key:
        raise ValueError("The configured Phoenix credential reference is unavailable.")
    return httpx.Client(
        base_url=config.endpoint.rstrip("/") + "/v1/",
        timeout=3,
        follow_redirects=False,
        trust_env=False,
        headers={"Authorization": "Bearer " + key} if key else {},
    )


def _project(client, config):
    row = client.get("projects/" + quote(config.project, safe="")).raise_for_status().json()["data"]
    if row["name"] != config.project:
        raise ValueError("Phoenix project readback differs.")
    return row["id"]


def _checked_span(client, path, work):
    context = {"trace_id": work["trace_id"], "span_id": work["span_id"]}
    body = client.get(path + "/spans", params={**context, "limit": 2}).raise_for_status().json()
    if not body["data"]:
        return False
    (span,) = body["data"]
    attrs = span["attributes"]
    if (
        body.get("next_cursor")
        or span["context"] != context
        or span["name"] != "SPE " + work["role"]
        or attrs.get("spe.work.id") != work["work_id"]
        or attrs.get("spe.grader") != work.get("grader")
        or attrs.get("input.value") != work["input_text"]
        or attrs.get("output.value") != work["output_text"]
        or attrs.get("spe.scope") != work["scope"]
        or attrs.get("spe.cycle") != work["cycle"]
        or attrs.get("spe.stage") != work["stage"]
        or attrs.get("spe.input.sha256") != work["input_digest"]
        or attrs.get("spe.output.sha256") != work["output_digest"]
    ):
        raise ValueError("Phoenix span did not match the locally recorded result.")
    return True


def _publish(client, path, work):
    if _checked_span(client, path, work):
        return True
    attrs = {
        "input.value": work["input_text"],
        "output.value": work["output_text"],
        "spe.work.id": work["work_id"],
        "spe.scope": work["scope"],
        "spe.stage": work["stage"],
        "spe.cycle": work["cycle"],
        "spe.input.sha256": work["input_digest"],
        "spe.output.sha256": work["output_digest"],
        "spe.gradeability": work["status"],
        "openinference.span.kind": "CHAIN",
    }
    if "grader" in work:
        attrs["spe.grader"] = work["grader"]
    span = {
        "name": "SPE " + work["role"],
        "context": {"trace_id": work["trace_id"], "span_id": work["span_id"]},
        "start_time": work["created"],
        "end_time": work["created"],
        "status_code": "OK",
        "span_kind": "CHAIN",
        "attributes": attrs,
    }
    response = client.post(path + "/spans", json={"data": [span]})
    if response.status_code not in (400, 409):  # A concurrent submission can win; verify exact bytes below.
        response.raise_for_status()
    for delay in (0.1, 0.2, 0.4, 0.8, 1.5):
        time.sleep(delay)
        if _checked_span(client, path, work):
            return True
    return False


def _located(db, client, cfg, work, *, publish):
    key = work["work_id"]
    row = db.execute(
        "SELECT packet, project_id FROM work WHERE id=? AND destination=?", (key, _destination(cfg))
    ).fetchone()
    if not row or json.loads(row[0]) != {k: v for k, v in work.items() if k != "project_id"}:
        raise ValueError("Unknown local role work.")
    ident = _project(client, cfg)
    if row[1] not in (None, ident):
        raise ValueError("Phoenix project identity changed.")
    path = "projects/" + quote(ident, safe="")
    if not (_publish(client, path, work) if publish else _checked_span(client, path, work)):
        return None
    with db:
        db.execute(
            "UPDATE work SET project_id=? WHERE id=? AND (project_id IS NULL OR project_id=?)", (ident, key, ident)
        )
    return path


def capture_and_read(state, *, config, cycle, scope, stage, role, call_id, request, reply):
    cfg = _config(config)
    if (
        not cfg
        or role not in _ROLES.get(stage, ())
        or reply.call.slot != "primary"
        or reply.call.role != role
        or reply.call.input_digest != digest(request)
        or reply.call.call_id != call_id
    ):
        return None
    left, right, gradeable = review_text(request, reply.output, role)
    dest = _destination(cfg)
    output_digest = digest(reply.output)
    key = digest([dest, scope, cycle, stage, role, call_id, reply.call.input_digest, output_digest])
    created = datetime.now(UTC).isoformat()
    work = {
        "work_id": key,
        "trace_id": key[:32],
        "span_id": key[32:48],
        "created": created,
        "grader": cfg.grader,
        "scope": scope,
        "cycle": cycle,
        "stage": stage,
        "role": role,
        "input_digest": reply.call.input_digest,
        "output_digest": output_digest,
        "input_text": left,
        "output_text": right,
        "gradeable": gradeable,
        "status": "ready" if gradeable else "insufficient_gradeable_evidence",
    }
    with closing(_journal(state)) as db:
        with db:
            db.execute(
                "INSERT OR IGNORE INTO work(id,destination,scope,cycle,created,packet) VALUES(?,?,?,?,?,?)",
                (key, dest, scope, cycle, created, json.dumps(work)),
            )
        work = json.loads(db.execute("SELECT packet FROM work WHERE id=?", (key,)).fetchone()[0])
        try:
            with _client(cfg) as client:
                path = _located(db, client, cfg, work, publish=True)
                return (
                    {
                        **work,
                        "project_id": db.execute("SELECT project_id FROM work WHERE id=?", (key,)).fetchone()[0],
                    }
                    if path
                    else None
                )
        except (httpx.HTTPError, ValueError, KeyError):
            return None


def _annotations(client, path, span):
    data = client.get(path + "/span_annotations", params={"span_ids": span, "limit": 100}).raise_for_status().json()
    if data.get("next_cursor"):
        raise ValueError("Too many annotations for one role result.")
    return data["data"]


def _grade(row, work, evaluator, previous=None):
    # Phoenix's native form uses its configuration name as a literal field key.
    names = {RUBRIC + "." + criterion: criterion for criterion in CRITERIA}
    if evaluator == "human":
        names.update({"SPE grounding v1": "grounding", "SPE task fit v1": "task_fit"})
    criterion = names.get(row["name"])
    if (
        criterion is None
        or row["span_id"] != work["span_id"]
        or row["annotator_kind"] != ("LLM" if evaluator == "agent" else "HUMAN")
    ):
        return None
    result = row.get("result") or {}
    score = result.get("score")
    if isinstance(score, bool) or score not in (0, 0.5, 1):
        return None
    meta = row.get("metadata") or {}
    if evaluator == "agent":
        if not previous or row.get("identifier") != work["work_id"] or meta.get("work_id") != work["work_id"]:
            return None
        reason, evidence, suggestion = result.get("explanation"), meta.get("evidence"), meta.get("suggestion")
        if (
            {"criterion": criterion, "score": score, "reason": reason, "evidence": evidence, "suggestion": suggestion}
            not in previous
        ):
            return None
    else:
        if (
            row.get("source") != "APP"
        ):  # Native Phoenix UI; do not classify an arbitrary API label as owner feedback.
            return None
        reason = result.get("explanation")
        evidence = suggestion = ""
    required = (reason, evidence, suggestion) if evaluator == "agent" else (reason,)
    if (
        not all(isinstance(t, str) and 0 < len(t.strip()) <= 1200 and not _SECRET.search(t) for t in required)
        or evidence not in work["output_text"]
    ):
        return None
    return {
        "evaluator": evaluator,
        "rubric": RUBRIC,
        "criterion": criterion,
        "score": score,
        "reason": reason,
        "evidence": evidence,
        "suggestion": suggestion,
        "source_cycle": work["cycle"],
        "work_id": work["work_id"],
        "annotation_id": row["id"],
    }


def _post_grades(client, path, work, grades):
    def confirmed():
        return {
            r["criterion"]
            for row in _annotations(client, path, work["span_id"])
            if (r := _grade(row, work, "agent", grades))
        } == {g["criterion"] for g in grades}

    if confirmed():
        return True
    payload = [
        {
            "span_id": work["span_id"],
            "name": RUBRIC + "." + g["criterion"],
            "annotator_kind": "LLM",
            "identifier": work["work_id"],
            "result": {"score": g["score"], "explanation": g["reason"]},
            "metadata": {
                "work_id": work["work_id"],
                "rubric": RUBRIC,
                "evidence": g["evidence"],
                "suggestion": g["suggestion"],
            },
        }
        for g in grades
    ]
    client.post("span_annotations", params={"sync": "true"}, json={"data": payload}).raise_for_status()
    return confirmed()


def store_agent_grades(state, *, config, work, grades):
    cfg = _config(config)
    if (
        not cfg
        or cfg.grader != "agent"
        or not work["gradeable"]
        or len(grades) != len(CRITERIA)
        or {g["criterion"] for g in grades} != set(CRITERIA)
        or any(
            type(g["score"]) not in (int, float)
            or g["score"] not in (0, 0.5, 1)
            or not all(
                isinstance(g[k], str) and 0 < len(g[k].strip()) <= 1200 and not _SECRET.search(g[k])
                for k in ("reason", "evidence", "suggestion")
            )
            or g["evidence"] not in work["output_text"]
            for g in grades
        )
    ):
        return False
    with closing(_journal(state)) as db:
        row = db.execute(
            "SELECT packet, project_id FROM work WHERE id=? AND destination=?", (work["work_id"], _destination(cfg))
        ).fetchone()
        local_work = {k: v for k, v in work.items() if k != "project_id"}
        if not row or not row[1] or row[1] != work.get("project_id") or json.loads(row[0]) != local_work:
            return False
        encoded = json.dumps(grades, sort_keys=True)
        with db:
            db.execute(
                "UPDATE work SET agent_grades=? WHERE id=? AND agent_grades IS NULL", (encoded, work["work_id"])
            )
        (saved,) = db.execute("SELECT agent_grades FROM work WHERE id=?", (work["work_id"],)).fetchone()
        try:
            with _client(cfg) as client:
                path = _located(db, client, cfg, work, publish=False)
                return bool(path and saved == encoded and _post_grades(client, path, work, grades))
        except (ValueError, KeyError, httpx.HTTPError):
            return False


def previous_role_grades(state, *, config, cycle, scope, before):
    cfg = _config(config)
    if not cfg or not (Path(state) / "phoenix-role-work.sqlite").is_file():
        return {}
    result = defaultdict(dict)
    with closing(_journal(state)) as db:
        prior = db.execute(
            "SELECT packet, agent_grades FROM work WHERE destination=? AND scope=? AND cycle!=? AND created<? "
            "ORDER BY created DESC LIMIT 64",
            (_destination(cfg), scope, cycle, before.astimezone(UTC).isoformat()),
        )
        try:
            with _client(cfg) as client:
                for packet, saved in prior:
                    work = json.loads(packet)
                    if not work["gradeable"]:
                        continue
                    rows = result[work["stage"]].setdefault(work["role"], [])
                    if len(rows) >= 4:
                        continue
                    path = _located(db, client, cfg, work, publish=False)
                    if path:
                        grades = json.loads(saved) if saved else None
                        for item in _annotations(client, path, work["span_id"]):
                            if datetime.fromisoformat(item["updated_at"]) >= before:
                                continue
                            # Older packets omit the chosen grader. For these, _grade independently
                            # requires native UI origin for a human or the original local agent result.
                            evaluator = work.get("grader") or ("human" if item["annotator_kind"] == "HUMAN" else "agent")
                            if (grade := _grade(item, work, evaluator, grades)) and len(rows) < 4:
                                rows.append(grade)
        except (ValueError, KeyError, httpx.HTTPError):
            return {}
    return {s: {r: v for r, v in roles.items() if v} for s, roles in result.items() if any(roles.values())}


def sync(state, config):
    cfg = _config(config)
    if not cfg:
        raise ValueError("Enable a private Phoenix grading project first.")
    verified = pending = 0
    with closing(_journal(state)) as db, _client(cfg) as client:
        records = db.execute(
            "SELECT packet,agent_grades FROM work WHERE destination=? ORDER BY created", (_destination(cfg),)
        )
        for packet, grades in records:
            work = json.loads(packet)
            path = _located(db, client, cfg, work, publish=True)
            if path and (
                not grades or cfg.grader != "agent" or _post_grades(client, path, work, json.loads(grades))
            ):
                verified += 1
            else:
                pending += 1
    return {"verified": verified, "pending": pending}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["sync"])
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    from .edition_budget import read_config

    runtime = read_config(args.config)
    print(json.dumps(sync(args.config.resolve().parent / runtime.state_dir, runtime)))
