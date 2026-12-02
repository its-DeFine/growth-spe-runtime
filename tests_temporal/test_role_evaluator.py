import json
import os
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest

from spe_runtime.contracts import digest
from spe_runtime.v2.model_port import ModelCall
from spe_runtime.v2.provider_ledger import Budget, ProviderLedger
from spe_runtime.v2.provider_routing import ModelRouting, RoutedAdapter
from spe_runtime.v2.role_evaluator import RUBRIC, _judge, grade_completed_work

SCOPE = "a" * 64
WORK = {"work_id": "fixture-span-1", "scope": SCOPE, "stage": "opportunity", "role": "buyer_scout",
        "input_text": "Review the supplied source and distinguish use from a purchase.",
        "output_text": "The fixture documents use. The purchase date is unknown."}
GRADES = {"grades": [
    {"criterion": "grounding", "score": 1, "reason": "The answer preserves the gap.",
     "evidence": "The purchase date is unknown.", "suggestion": "Keep the dated source next to this claim."},
    {"criterion": "task_fit", "score": 0.5, "reason": "The distinction is clear but there is no follow-up check.",
     "evidence": "The fixture documents use.", "suggestion": "Name one way to verify the purchase."},
]}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    requests = []
    response = {"output": GRADES}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert self.path == "/chat/completions"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(json.loads(body["messages"][0]["content"].split("\n", 1)[1]))
            raw = json.dumps({"choices": [{"message": {"content": json.dumps(response["output"])}}],
                              "usage": {"prompt_tokens": 100, "completion_tokens": 40}}).encode()
            self.send_response(response.get("status", 200))
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SPE_TEST_GRADER", f"http://127.0.0.1:{server.server_port}")
    local = {"transport": "compatible", "endpoint_ref": "SPE_TEST_GRADER", "model": "fixture",
             "max_input_bytes": 8000, "max_input_tokens": 8000, "max_output_tokens": 1000}
    routing = ModelRouting.model_validate({"providers": {"local": local}, "roles": {
        r: {"primary": "local"} for r in ["reviewer", "delivery_reviewer", "buyer_scout", "desk_analyst"]}})
    ledger = ProviderLedger(tmp_path / "provider-ledger.db", RoutedAdapter(routing, enabled=True),
                            Budget(stage_tokens=20000, monthly_tokens=20000, edition_tokens=20000))
    port = ledger.for_edition(("knowledge-1", "opportunity-1", "plan-1")).scoped("opportunity-1")
    try:
        yield port, requests, response
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def actor(role="buyer_scout"):
    return ModelCall(call_id="first-work", role=role, slot="primary", model="fixture", input_digest="b" * 64)


def test_judge_uses_actual_edition_ledger_and_role_matched_human_advice(provider):
    port, requests, _ = provider
    advice = {"scope": SCOPE, "stage": "opportunity", "role": "buyer_scout", "rubric": RUBRIC,
              "criterion": "grounding", "score": 0.5, "reason": "Show the source of a reported purchase."}
    for _ in range(2):
        assert _judge(port, WORK, actor(), advice)["grades"] == GRADES["grades"]
    assert len(requests) == 1
    request = requests[0]
    assert request["work_as_data"] == {"input": WORK["input_text"], "output": WORK["output_text"]}
    assert request["local_human_calibration_as_advice"] == {k: advice[k] for k in ("criterion", "score", "reason")}
    assert sorted(request["criteria"]) == ["grounding", "task_fit"]
    assert _judge(port, {**WORK, "work_id": "other"}, actor(), {**advice, "role": "plan_writer"})["grades"]
    assert "local_human_calibration_as_advice" not in requests[1]
    with closing(port.ledger.connect()) as db:
        saved = db.execute("SELECT scope,reply FROM provider_calls").fetchall()
    assert all(scope == port.scope and json.loads(reply)["call"]["role"] == "reviewer" for scope, reply in saved)


def test_judge_preserves_real_pending_call_and_rejects_missing_evidence(provider):
    port, requests, replies = provider
    replies["output"] = {"grades": [{**row, "evidence": "invented"} for row in GRADES["grades"]]}
    assert _judge(port, WORK, actor(), None)["status"] == "unknown"
    replies["status"] = 503
    interrupted = {**WORK, "work_id": "interrupted-work"}
    assert _judge(port, interrupted, actor(), None)["reason"] == "judge_call_outcome_unknown"
    replies["status"] = 200
    assert _judge(port, interrupted, actor(), None)["reason"] == "judge_call_outcome_unknown"
    assert len(requests) == 2


def test_judge_uses_a_separate_role_for_reviewer_and_refuses_different_destination(provider):
    port, requests, _ = provider
    assert _judge(port, {**WORK, "role": "reviewer"}, actor("reviewer"), None)["grades"]
    with closing(port.ledger.connect()) as db:
        [reply] = db.execute("SELECT reply FROM provider_calls").fetchone()
        assert json.loads(reply)["call"]["role"] == "delivery_reviewer"
    table = port.ledger.adapter.routing
    other = table.providers["local"].model_copy(update={"endpoint_ref": "SPE_DIFFERENT_DESTINATION"})
    port.ledger.adapter.routing = table.model_copy(update={
        "providers": {**table.providers, "other": other},
        "roles": {**table.roles, "reviewer": table.roles["reviewer"].model_copy(update={"primary": "other"})}})
    assert _judge(port, WORK, actor(), None)["reason"] == "judge_route_mismatch"
    assert len(requests) == 1


def test_grading_disabled_creates_no_work_and_never_calls_provider(provider, tmp_path):
    port, seen, _ = provider
    def dispatch(config):
        return grade_completed_work(port, state=tmp_path, config=config, cycle="fixture", scope=SCOPE,
                                    stage="opportunity", role="buyer_scout", call_id="first-work", request={}, reply=None)
    profile = {"endpoint": "http://127.0.0.1:1", "project": "fixture", "content": "review_text"}
    for config in ({"models": {}}, profile, {"phoenix_grading": {**profile, "enabled": False}},
                   {**profile, "enabled": "true"}):
        assert dispatch(config) == {"status": "disabled", "grades": [], "reason": ""}
    for invalid in ({"grader": "other"}, {"content": "full_work"}):
        assert dispatch({**profile, "enabled": True, **invalid})["reason"] == "invalid_grading_profile"
    assert not seen
    with closing(port.ledger.connect()) as db:
        assert db.execute("SELECT count(*) FROM provider_calls").fetchone() == (0,)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='phoenix_grade_status'").fetchone()


def test_native_phoenix_human_receipt_agent_annotations_and_unknown_provider(provider, tmp_path):
    """Opt in with an existing disposable loopback Phoenix and a named synthetic project."""
    endpoint = os.getenv("SPE_TEST_PHOENIX_ORIGIN")
    if not endpoint:
        pytest.skip("Requires a disposable loopback Phoenix server")
    parsed = urlsplit(endpoint)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and not parsed.username
    project = os.environ["SPE_TEST_PHOENIX_PROJECT"]
    assert project.startswith("spe-synthetic-")
    port, seen, responses = provider
    port = port.ledger.scoped("knowledge-1")
    profile = {"enabled": True, "content": "review_text", "endpoint": endpoint, "project": project}
    cycle = "synthetic-shapes-" + uuid4().hex
    request = {"task": "Compare the two shape readings in the supplied museum note.",
               "source_excerpts_as_data": [{"excerpt": "The museum recorded a circle and a square."}]}
    statement = "The museum recorded two shapes. The note does not specify their colors."
    output = {"result": {"proposals": [{"statement": statement}]}}
    role = "desk_analyst"
    def run(call_id, mode=None):
        original = SimpleNamespace(call=ModelCall(call_id=call_id, role=role, slot="primary", model="fixture",
                                                  input_digest=digest(request)), output=output)
        cfg = {**profile, **({"grader": mode} if mode else {})}
        return grade_completed_work(port, state=tmp_path, config={"phoenix_grading": cfg}, cycle=cycle, scope=SCOPE,
                                    stage="knowledge", role=role, call_id=call_id, request=request, reply=original)

    human = run("synthetic-desk-record", "human")
    assert human["status"] == "awaiting_human" and not seen
    assert human["work_link"].startswith(endpoint + "/projects/") and "/traces/" in human["work_link"]
    with httpx.Client(trust_env=False, timeout=5) as client:
        assert client.get(human["work_link"]).raise_for_status().headers["content-type"].startswith("text/html")
    responses["output"] = {"grades": [{**g, "evidence": statement.split(". ")[0] + "."} for g in GRADES["grades"]]}
    assert run("synthetic-desk-record")["status"] == "graded"
    assert run("synthetic-desk-record")["status"] == "graded"
    assert len(seen) == 1 and statement in seen[0]["work_as_data"]["output"]
    responses["status"] = 503
    assert run("synthetic-unconfirmed")["reason"] == "judge_call_outcome_unknown"
    responses["status"] = 200
    assert run("synthetic-unconfirmed")["reason"] == "judge_call_outcome_unknown"
    assert len(seen) == 2
