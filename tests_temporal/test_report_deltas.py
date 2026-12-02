"""A recorded edition delta with both a new and a changed sourced fact."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_qualified_worker import authority  # noqa: F401
from test_reviewed_research import knowledge_review, research  # noqa: F401

from spe_runtime.contracts import digest
from spe_runtime.v2.contracts import Pin
from spe_runtime.v2.knowledge_edition import CATALOGUE, Charter, EditionDraft, FactReason, UpdateRecord
from spe_runtime.v2.operator_intake import Fact
from spe_runtime.v2.run_report import RunReports, stage_snapshot

STAMP = datetime(2026, 11, 27, tzinfo=UTC)


def pin(name):
    return Pin(id=name, version="1", sha256=digest(name))


@pytest.mark.parametrize("stage", ["opportunity", "plan"])
def test_conditional_research_report_shows_the_source_test_and_stop(tmp_path, knowledge_review, stage):  # noqa: F811
    from spe_runtime.v2.interfaces import PlanDraft, ResearchTest, ScoutIdea
    from spe_runtime.v2.live_inputs import opportunity
    from spe_runtime.v2.opportunity_triage import triage

    runtime, manifest, record = knowledge_review
    packet = research()
    citation = packet.rows[0].source
    lead = packet.rows[0].model_copy(update={"source": citation + "?access=private-test-parameter"})
    packet = packet.model_copy(update={"rows": (lead, *packet.rows[1:])})
    admitted = opportunity(runtime.content, manifest, record(packet), {})
    test = ResearchTest(lead_id=lead.id, hypothesis="Buyers renew captioning after free credits end.",
                        missing_evidence="A buyer must report their first paid renewal.",
                        free_test="Read three public event follow-ups.", stop_rule="Stop after three without a renewal.")
    scout = ScoutIdea(idea=pin("caption-renewal"), evidence=(), world_digest=admitted.edition.edition.sha256,
                      research_test=test)
    state = {**admitted.state(), "shortlist": (scout,)}
    state.update(triage(state, context=admitted.context, model_port=None, edition=admitted.edition, ideas={}))
    gap, = state["gaps"]
    if stage == "plan":
        draft = PlanDraft(schema="spe.plan.v1", dated_at=STAMP, world_digest=scout.world_digest, goal_id=None,
                          decision_line=(), unknown_slots=1, ideas=(), research=(gap,), rejected_count=0,
                          rejection_reasons=(), limits=(), operator_fact_refs=())
        state = {"draft": draft}
    snapshot = stage_snapshot(stage, state, runtime.content)
    report = RunReports(tmp_path).write("report-cycle", "fixture workflow", stage, "awaiting_review", snapshot)
    for name in ("report.html", "report.md"):
        output = (report / name).read_text()
        assert all(value in output for value in
                   (test.hypothesis, test.missing_evidence, test.free_test, test.stop_rule, citation))
        assert "Spending authorized" in output and "None" in output
        assert packet.rows[23].source not in output
        assert "private-test-parameter" not in output
    assert "private-test-parameter" not in (report / "stages.json").read_text()
    if stage == "plan":
        assert snapshot["plans"] == [] and snapshot["research"] == [gap.model_dump(mode="json", by_alias=True)]
        assert "No plans recorded" not in (report / "report.md").read_text()
        ordinary_gap = gap.model_copy(update={"discriminator": "resources", "research_lead_id": None})
        prior_draft = draft.model_copy(update={"goal_id": "previous-goal", "research": (ordinary_gap,)})
        prior = stage_snapshot("plan", {"draft": prior_draft}, runtime.content)
        assert "research" not in prior and prior["gaps"] == [ordinary_gap.knowledge_request]
        prior_report = RunReports(tmp_path).write("prior-cycle", "prior workflow", "plan", "completed", prior)
        assert "Research-only plan" not in (prior_report / "report.html").read_text()
    else:
        empty = {**admitted.state(), "shortlist": ()}
        empty.update(triage(empty, context=admitted.context, model_port=None, edition=admitted.edition, ideas={}))
        snapshot = stage_snapshot(stage, empty, runtime.content)
        empty_report = RunReports(tmp_path).write("empty-cycle", "empty workflow", stage, "completed", snapshot)
        assert "This Opportunity draft contains no candidates." in (empty_report / "report.html").read_text()


def test_recorded_delta_names_the_desk_date_change_and_citation(tmp_path):
    source = pin("published-fact")
    tech = Fact(fact_id="world-tech", model="world", slot="world.technology.video", value="Version 2",
                as_of=STAMP, provenance="sourced", source_pin=source.sha256)
    spe = Fact(fact_id="spe-tools", model="spe", slot="spe.tools.runtime", value="Pilot open",
               as_of=STAMP, provenance="sourced", source_pin=source.sha256)
    parent = pin("previous-approved-edition")
    update = UpdateRecord(parent_digest=parent.sha256, new_inputs=(source.sha256,), changes=(
        FactReason(fact_id=tech.fact_id, before=tech.model_copy(update={"value": "Version 1"}),
                   after=tech, inputs=(source.sha256,), reason="New release"),
        FactReason(fact_id=spe.fact_id, before=None, after=spe, inputs=(source.sha256,), reason="Pilot opened"),
    ))
    edition = EditionDraft(
        parent=parent, catalogue=pin(CATALOGUE.version), facts=(pin(tech.fact_id), pin(spe.fact_id)),
        accepted=(), questions=(), charter=Charter(), coverage=pin("coverage"), update_record=pin("update"),
    )
    record = SimpleNamespace(
        url="https://source.example/recorded-release", content=SimpleNamespace(pin=source), published_at=STAMP,
    )
    content = SimpleNamespace(get=lambda _, schema: {EditionDraft: edition, UpdateRecord: update}[schema])
    state = {"artifact": SimpleNamespace(pin=pin("edition")),
             "intake": [SimpleNamespace(pin=pin("source-batch"), records=[record])]}
    snapshot = stage_snapshot("knowledge", state, content)
    output = RunReports(tmp_path).write("run-key", "workflow", "knowledge", "completed", snapshot)
    for name in ("report.html", "report.md"):
        text = (output / name).read_text()
        assert "1 new and 1 changed facts" in text
        assert "Before: Version 1" in text and "Now: Version 2" in text
        assert "New: Pilot open" in text and "2026-11-27" in text
        assert "https://source.example/recorded-release" in text
        assert parent.sha256 in text
    assert set(snapshot["facts"]) == {"world_technology", "spe"}


def test_two_public_fetches_of_same_record_add_zero_facts(tmp_path):
    from datetime import timedelta

    import httpx

    from spe_runtime.contracts import SourcePolicy
    from spe_runtime.public_sources import PublicCollector
    from spe_runtime.store import Store
    from spe_runtime.v2.interfaces import ScoutIdea
    from spe_runtime.v2.item_review import Choice, ItemReview, opportunity_links, review_items, selection
    from spe_runtime.v2.knowledge_edition import EditionSealNode
    from spe_runtime.v2.live_inputs import knowledge
    from spe_runtime.v2.qualified_worker import edition_content, private_dir

    state = private_dir(tmp_path / "state")
    content = edition_content(state)
    store = Store(state / "sources.db")
    document = "Video pipeline version one"
    policy = SourcePolicy("docs", "a" * 64, "Recorded public source", True,
                          expires_at=(STAMP + timedelta(days=1)).isoformat())
    parent = None
    rejected = frozenset()
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=document))) as client:
            collector = PublicCollector(store, {"docs": policy}, client)
            cases = (
                ("Video pipeline version one", "1 new and 0 changed"),
                ("Video pipeline  version one", "0 new and 0 changed"),
                ("Video pipeline version two", "0 new and 1 changed"),
                ("Video pipeline version two", "0 new and 0 changed"),
                ("Video pipeline version three", "0 new and 1 changed"),
            )
            for i, (document, expected) in enumerate(cases):
                cycle = f"cycle-{i}"
                snap = collector.collect(cycle, "docs", (STAMP + timedelta(hours=i)).isoformat())
                admitted = knowledge(state, cycle, [snap], (), parent)
                seal = EditionSealNode(content, admitted.rights, lambda _, rows=admitted.source_facts: rows,
                                       rejected=rejected)
                result = seal(admitted.state(), context=admitted.context)
                parent = result["artifact"].pin
                snapshot = stage_snapshot("knowledge", {**result, "intake": admitted.batches}, content)
                report = RunReports(tmp_path).write(cycle, cycle, "knowledge", "completed", snapshot)
                assert expected in (report / "report.md").read_text()
                if i == 2:
                    item, = review_items(content, admitted, result).values()
                    import pytest
                    pending = ItemReview(subject=parent, choices={item.id: Choice(selected=None)})
                    with pytest.raises(ValueError, match="at least one"):
                        selection(content, admitted, result, pending)
                    approved = ItemReview(subject=parent, choices={item.id: Choice(selected=True, comment="Good date.")})
                    assert selection(content, admitted, result, approved)[:2] == ("approve", parent)
                    ballot = approved.model_copy(update={"choices": {
                        item.id: Choice(selected=False, comment="Keep the previous value.")}})
                    commented = selection(content, admitted, result, ballot)
                    assert commented[3][0]["note"] == "Keep the previous value."
                    ballot = ItemReview(subject=parent, choices={item.id: Choice(selected=False)})
                    action, parent, _, feedback = selection(content, admitted, result, ballot)
                    assert action == "change"
                    assert parent == commented[1]
                    assert feedback == [{**commented[3][0], "note": ""}]
                    assert item.source_links == (("docs/llms-index", "https://docs.livepeer.org/llms.txt"),)
                    fact, = admitted.source_facts
                    cited = content.put("fact", fact).model_copy(update={"id": fact.fact_id})
                    scout = ScoutIdea(idea=pin("check-docs"), world_digest=parent.sha256, evidence=(cited,))
                    assert opportunity_links(content, (cited,), scout, {}) == item.source_links
                    assert opportunity_links(content, (), scout, {}) == ()
                    rejected = frozenset(r["key"] for r in feedback)
                    facts = [content.get(ref, Fact) for ref in content.get(parent, EditionDraft).facts]
                    assert next(f for f in facts if f.slot == item.slot).value.endswith("version one")
    finally:
        store.db.close()
