"""Substantive role text and native Phoenix annotations. The remote fixture is always opt-in."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from spe_runtime.contracts import digest
from spe_runtime.v2.model_port import MeteredReply, ModelCall
from spe_runtime.v2.phoenix_grading import (
    capture_and_read,
    previous_role_grades,
    review_text,
    store_agent_grades,
    sync,
)
from spe_runtime.v2.provider_routing import ProviderRoute, usage_for

SOURCE = "The museum tested two lenses on Friday; one lens fogged."
SUPPORTED = "One of the two museum lenses fogged on Friday."
UNSUPPORTED = "All of the museum lenses passed Friday's test."


def material(claim):
    request = {
        "task": "Report the lens trial.",
        "source_excerpts_as_data": [{"excerpt": SOURCE, "url": "https://museum.example/report"}],
        "private_context_as_data": {"notebook": "Only the archivist holds the spare cabinet pin."},
        "yt_funding_as_data": {"wallet": "0x" + "d" * 40, "available": "9012.81"},
    }
    output = {
        "result": {
            "proposals": [{"statement": claim}, {"statement": request["private_context_as_data"]["notebook"]}],
            "operator_statements_as_data": ["private memo that must stay on the host"],
        }
    }
    return request, output


def test_grading_requires_real_role_text_and_explicit_opt_in(tmp_path):
    left, right, usable = review_text(*material(SUPPORTED), role="desk_analyst")
    second_left, second_right, second_usable = review_text(*material(UNSUPPORTED), role="desk_analyst")
    assert usable and second_usable and SOURCE in left == second_left
    assert SUPPORTED in right and UNSUPPORTED in second_right and right != second_right
    assert not any(s in left + right for s in ("9012.81", "0x" + "d" * 40, "cabinet pin", "private memo"))
    assert not review_text({"task": "Check these notes."}, {"outcome": "pass"}, "reviewer")[2]
    assert (
        capture_and_read(
            tmp_path,
            config={"project": "dummy", "enabled": False},
            cycle="cycle",
            scope="scope",
            stage="knowledge",
            role="desk_analyst",
            call_id="x",
            request={},
            reply=None,
        )
        is None
    )
    assert not list(tmp_path.iterdir())


def test_native_phoenix_role_annotations_round_trip(tmp_path):
    endpoint = os.environ.get("SPE_TEST_PHOENIX")
    project = os.environ.get("SPE_TEST_PHOENIX_PROJECT")
    if not endpoint or not project:
        pytest.skip("Set SPE_TEST_PHOENIX and SPE_TEST_PHOENIX_PROJECT to a disposable loopback Phoenix project")
    assert httpx.URL(endpoint).host in {"localhost", "127.0.0.1", "::1"}
    config = {
        "enabled": True,
        "endpoint": endpoint,
        "project": project,
        "content": "review_text",
        "grader": "agent",
    }
    ident = uuid.uuid4().hex
    scope = digest(["fictional-museum-grading-test", ident])
    route = ProviderRoute(
        transport="codex", model="fixture", max_input_bytes=8000, max_input_tokens=8000, max_output_tokens=1024
    )
    start = datetime.now(UTC)
    for i, claim in enumerate((SUPPORTED, UNSUPPORTED)):
        request, output = material(claim)
        call = ModelCall(
            call_id="role-" + str(i),
            role="desk_analyst",
            slot="primary",
            model="fixture",
            input_digest=digest(request),
        )
        reply = MeteredReply(call=call, output=output, usage=usage_for(call, route, (30, 16)))
        args = {
            "config": config,
            "cycle": "source-edition",
            "scope": scope,
            "stage": "knowledge",
            "role": call.role,
            "call_id": call.call_id,
            "request": request,
            "reply": reply,
        }
        if i == 0:
            unavailable = {**config, "api_key_ref": "SPE_UNUSED_TEST_CREDENTIAL"}
            assert capture_and_read(tmp_path, **{**args, "config": unavailable}) is None
            assert sync(tmp_path, config) == {"verified": 1, "pending": 0}
        work = capture_and_read(tmp_path, **args)
        assert work["gradeable"] and SOURCE in work["input_text"] and claim in work["output_text"]
        assert capture_and_read(tmp_path, **args) == work
        reason = (
            "The result matches the one recorded failure."
            if not i
            else "The result contradicts the recorded failure."
        )
        grades = [
            {
                "criterion": criterion,
                "score": 1 if not i else 0,
                "reason": reason,
                "evidence": claim,
                "suggestion": "Identify the failed lens.",
            }
            for criterion in ("grounding", "task_fit")
        ]
        assert store_agent_grades(tmp_path, config=config, work=work, grades=grades)
        assert store_agent_grades(tmp_path, config=config, work=work, grades=grades)

    def previous(cfg, **updates):
        opts = {
            "config": cfg,
            "cycle": "next-edition",
            "scope": scope,
            "before": datetime.now(UTC) + timedelta(seconds=1),
        }
        return previous_role_grades(tmp_path, **{**opts, **updates})

    rows = previous(config)["knowledge"]["desk_analyst"]
    assert {(r["evidence"], r["score"]) for r in rows} == {(SUPPORTED, 1), (UNSUPPORTED, 0)}
    assert len({r["annotation_id"] for r in rows}) == 4
    assert not previous(config, cycle="source-edition") and not previous(config, before=start)
    assert not previous(config, scope=digest("another-scope"))
    human_config = {**config, "grader": "human"}
    assert previous(human_config)["knowledge"]["desk_analyst"] == rows
    assert not previous({**config, "project": "another-project"})
    # Use a separate role scope to observe only this actual human-reviewed work.
    scope = digest([scope, "human"])
    work = capture_and_read(tmp_path, **{**args, "scope": scope, "config": human_config})
    assert work["grader"] == "human"
    # A HUMAN label self-asserted via the bulk API is distinct from a native human UI annotation.
    saved = httpx.post(
        endpoint + "/v1/span_annotations",
        params={"sync": "true"},
        json={
            "data": [
                {
                    "name": "spe.role-quality.v1.grounding",
                    "annotator_kind": "HUMAN",
                    "span_id": work["span_id"],
                    "result": {"score": 0.5, "explanation": "A project API annotation."},
                }
            ]
        },
    )
    saved.raise_for_status()
    assert not previous({**config, "grader": "human"})
    # Phoenix's native annotation form uses these project configuration names as field keys.
    span, = httpx.get(endpoint + "/v1/projects/" + project + "/spans",
                      params={"trace_id": work["trace_id"], "span_id": work["span_id"]}).raise_for_status().json()["data"]
    explanation = "The source describes one failed lens. Check the wording before reporting success."
    mutation = "mutation($input:[CreateSpanAnnotationInput!]!){createSpanAnnotations(input:$input){__typename}}"
    for name in ("SPE grounding v1", "SPE task fit v1"):
        values = {"spanId": span["id"], "name": name, "annotatorKind": "HUMAN", "score": 0.5,
                  "explanation": explanation, "source": "APP", "metadata": {}}
        native = httpx.post(endpoint + "/graphql", json={"query": mutation, "variables":{"input":[values]}})
        assert "errors" not in native.raise_for_status().json()
    human = previous({**config,"grader":"human"})["knowledge"]["desk_analyst"]
    assert {(r["criterion"], r["score"], r["reason"]) for r in human} == {
        ("grounding", 0.5, explanation), ("task_fit", 0.5, explanation)}
    assert all(r["evaluator"] == "human" and not r["evidence"] for r in human)
    assert previous(config)["knowledge"]["desk_analyst"] == human
