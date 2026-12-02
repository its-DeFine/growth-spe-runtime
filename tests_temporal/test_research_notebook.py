"""The private review store releases only an owner's explicit research guidance."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from test_factbook_form import authority, private_knowledge_config  # noqa: F401
from test_factbook_form import book as native_book  # noqa: F401

from spe_runtime.contracts import digest
from spe_runtime.v2.claim_preview import DRAFT_NAME, Draft, DraftChoice, read_draft
from spe_runtime.v2.research_notebook import Notebook, coaching_id


def test_old_choices_are_independent_and_private_release_is_editable(tmp_path):
    state = tmp_path / "state"
    book = Notebook(state, digest("project"))
    empty = {"coaching": [], "hypotheses": []}
    assert book.model_context() == empty
    assert not state.exists()
    state.mkdir(mode=0o700)
    key = digest("claim")
    legacy = Draft(scope=digest("project"), cycle="old", choices={
        key: DraftChoice(selected=True, comment="Legacy private Yes reason."),
        digest("other"): DraftChoice(selected=False, comment="Legacy private No reason."),
    })
    draft_file = state / DRAFT_NAME
    draft_file.write_text(legacy.model_dump_json())
    original = draft_file.read_bytes()
    assert book.read() == {"revision": 0, "notes": {}, "coaching": {}}
    assert book.model_context() == empty

    private = book.save_note(0, scope="spe", text="Local budget discussion.")
    book.save_note(1, scope="market", text="Awaiting signature.", mode="premise")
    hypothesis = book.save_note(2, scope="livepeer", text="Check release adoption.", mode="hypothesis")
    source = {"cycle": "new", "scope": "market", "item_kind": "source", "item_key": "forum/12",
                  "subject": "A public forum post", "decision": "uncited", "rating": "should_use",
                  "reason": "Check the published date."}
    item = book.save_coaching(3, **source)
    assert item == coaching_id("new", "source", "forum/12")
    claim = {"cycle": "old", "scope": "livepeer", "item_kind": "claim", "item_key": key,
                 "subject": "Release announcement", "decision": "proposed", "rating": "low_value",
                 "reason": "It says little about adoption."}
    book.save_coaching(4, **claim, share=True)
    assert book.model_context() == {
        "hypotheses": [{"scope": "livepeer", "text": "Check release adoption."}],
        "coaching": [{k: claim[k] for k in ("scope", "item_kind", "subject", "decision", "rating", "reason")}],
    }
    with pytest.raises(ValueError, match="changed"):
        book.save_note(2, note_id=private, scope="spe", text="Stale edit.")
    book.save_note(5, note_id=hypothesis, scope="market", text="Check pilot pricing.", mode="hypothesis")
    assert book.model_context()["hypotheses"] == [{"scope": "market", "text": "Check pilot pricing."}]
    book.save_note(6, note_id=hypothesis, scope="market", text="Check pilot pricing.", mode="local")
    book.save_coaching(7, **claim)
    assert book.model_context() == empty
    assert book.read()["coaching"][item] == {**source, "share": False}
    book.save_coaching(8, **{**source, "reason": "Look for usage evidence."}, share=True)
    assert book.model_context()["coaching"][0]["reason"] == "Look for usage evidence."
    book.delete_coaching(9, item)
    book.delete_note(10, private)
    assert book.model_context() == empty
    assert Notebook(state, digest("another project")).read()["notes"] == {}
    assert read_draft(draft_file) == legacy and draft_file.read_bytes() == original


def test_concurrent_revision_conflict_and_explicit_boolean(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    start = Barrier(2)

    def submit(text):
        start.wait()
        try:
            return book.save_note(0, scope="spe", text=text)
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(submit, ["One.", "Two."]))
    assert sum("changed" in item for item in results) == 1
    assert book.read()["revision"] == 1 and len(book.read()["notes"]) == 1
    fields = {"scope": "spe", "cycle": "one", "item_kind": "claim", "item_key": "1",
                  "subject": "A claim.", "decision": "proposed", "rating": "useful"}
    with pytest.raises(ValueError):
        book.save_coaching(1, **fields, share="false")
    with pytest.raises(ValueError):
        book.save_coaching(1, **{**fields, "rating": "yes"}, share=True)
    with pytest.raises(ValueError):
        book.save_note(1, scope="spe", text="Some account api_key=example-credential", mode="hypothesis")
    assert book.read()["revision"] == 1 and book.model_context()["coaching"] == []


def test_only_earmarked_notes_can_link_a_private_verified_receipt(tmp_path, native_book):  # noqa: F811
    book = Notebook(tmp_path, digest("project"))
    note = book.save_note(0, scope="spe", text="A premise.")
    with pytest.raises(ValueError), book.signing_note(note):
        pytest.fail("A local note reached the signer")
    book.save_note(1, note_id=note, scope="market", text="A premise.", mode="premise")
    now = datetime.now(UTC)
    draft = native_book.draft({"view": "world", "kind": "truth", "statement": "A premise.",
                               "source": "Owner’s private notebook"}, now)
    ordinary_truth = native_book.sign_draft(draft, now, channel="local_command")
    draft["claims"][0]["value"]["basis"] = "owner_premise"
    signed = native_book.sign_draft(draft, now, channel="local_command")
    draft["claims"][0].update(model="spe", slot="spe.truth")
    different_topic = native_book.sign_draft(draft, now, channel="local_command")
    raw = signed.model_dump_json(by_alias=True)
    receipt = signed.statement_id + "#0"
    # A crash between prepare and native submission leaves one exact, private resume point.
    with book.signing_note(note) as (premise, prepare, link):
        assert premise["text"] == "A premise."
        with pytest.raises(ValueError):
            link(receipt)
        with pytest.raises(ValueError, match="premise"):
            prepare(ordinary_truth.model_dump_json(by_alias=True))
        with pytest.raises(ValueError, match="premise"):
            prepare(different_topic.model_dump_json(by_alias=True))
        prepare(raw)
    visible = book.read()
    assert visible["notes"][note]["submission_pending"] is True
    assert signed.mark.signature not in json.dumps(visible)
    assert book.model_context() == {"coaching": [], "hypotheses": []}
    with pytest.raises(ValueError):
        book.delete_note(3, note)
    with book.signing_note(note) as (premise, prepare, link):
        assert premise["prepared_statement"] == raw
        prepare(raw)
        different = signed.model_copy(update={"statement_id": "another"})
        with pytest.raises(ValueError):
            prepare(different.model_dump_json(by_alias=True))
        native_book.submit(signed, now)
        link(receipt)
    assert book.read()["notes"][note]["receipt_key"] == receipt
    with book.signing_note(note) as (premise, _, link):
        assert premise["receipt_key"] == receipt
        link(receipt)
    assert book.read()["revision"] == 4
    with pytest.raises(ValueError):
        book.save_note(4, note_id=note, scope="spe", text="Different.", mode="hypothesis")
    with pytest.raises(ValueError):
        book.delete_note(4, note)
    assert book.model_context() == {"hypotheses": [], "coaching": []}


def test_failed_release_preserves_the_entire_saved_note(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    words = "Check this.\n\n" + "界" * 3900
    book.save_note(0, scope="market", text=words, mode="hypothesis")
    local = book.save_note(1, scope="spe", text=words)
    with pytest.raises(ValueError, match="16 KiB"):
        book.save_note(2, note_id=local, scope="spe", text=words, mode="hypothesis")
    assert book.read()["notes"][local] == {"scope": "spe", "text": words, "mode": "local"}
    assert book.read()["revision"] == 2
    assert book.model_context() == {"coaching": [], "hypotheses": [{"scope": "market", "text": words}]}
    assert book.path.stat().st_mode & 0o077 == 0


def test_should_context_is_explicit_source_coaching(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    fields = {"scope": "market", "cycle": "one", "item_kind": "source", "item_key": "forum/12",
              "subject": "Earlier pilot report", "decision": "use", "rating": "should_context",
              "reason": "This pilot ended last year."}
    key = book.save_coaching(0, **fields)
    assert book.read()["coaching"][key]["rating"] == "should_context"
    assert book.model_context()["coaching"] == []
    book.save_coaching(1, **fields, share=True)
    assert Notebook(tmp_path, digest("project")).model_context()["coaching"] == [
        {"source": "forum", **{k: fields[k] for k in ("scope", "item_kind", "subject", "decision", "rating", "reason")}}
    ]
    with pytest.raises(ValueError, match="rating"):
        book.save_coaching(2, **{**fields, "item_kind": "claim"}, share=True)


def test_shared_source_ratings_distinguish_same_title_from_two_feeds(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    fields = {"scope": "market", "cycle": "one", "item_kind": "source", "subject": "v0.9.3",
              "decision": "use", "reason": ""}
    book.save_coaching(0, **fields, item_key="akash/record-12", rating="should_use", share=True)
    book.save_coaching(1, **fields, item_key="node/record-12", rating="should_context", share=True)
    book.save_coaching(2, **fields, item_key="venice/record-12", rating="should_skip")
    rows = book.model_context()["coaching"]
    assert [(row["source"], row["subject"], row["rating"]) for row in rows] == [
        ("akash", "v0.9.3", "should_use"), ("node", "v0.9.3", "should_context")
    ]
    assert "record-12" not in json.dumps(rows)


def test_discovery_ratings_reopen_and_release_only_to_a_later_private_selector(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    search = {"cycle": "first", "scope": "market", "item_kind": "search", "item_key": "search-1",
              "origin": "github", "subject": "video encoding", "decision": "searched",
              "rating": "try_another_route", "reason": "Look for actual workloads."}
    link = {"cycle": "first", "scope": "market", "item_kind": "link", "item_key": "result-1",
            "origin": "hn", "url": "https://news.ycombinator.com/item?id=123",
            "subject": "A pilot report", "decision": "kept", "rating": "useful",
            "reason": "This names the pilot."}
    search_id = book.save_coaching(0, **search)
    assert book.discovery_feedback("second") == []
    book.save_coaching(1, **search, share=True)
    book.save_coaching(2, **link, share=True)
    book.save_note(3, scope="market", text="A private hypothesis.", mode="hypothesis")
    book.save_coaching(4, cycle="first", scope="market", item_kind="source", item_key="node/1",
                       decision="use", subject="A node release", rating="good_choice", share=True)
    book.save_coaching(5, **{**search, "cycle": "second", "rating": "effective"}, share=True)
    reopened = Notebook(tmp_path, digest("project"))
    assert reopened.read()["coaching"][search_id]["origin"] == "github"
    assert reopened.discovery_feedback("second") == [
        {k: v for k, v in row.items() if k not in {"cycle", "item_key"}} for row in (search, link)
    ]
    assert [r["item_kind"] for r in reopened.model_context()["coaching"]] == ["source"]
    ordinary_input = json.dumps(reopened.model_context())
    assert "video encoding" not in ordinary_input and link["url"] not in ordinary_input
    reopened.save_coaching(6, **search, share=False)
    reopened.delete_coaching(7, coaching_id("first", "link", "result-1"))
    assert reopened.discovery_feedback("second") == []
    assert search_id in reopened.read()["coaching"]
    assert Notebook(tmp_path, digest("another project")).discovery_feedback("second") == []


def test_standalone_source_updates_are_private_until_released_and_never_become_premises(tmp_path):
    book = Notebook(tmp_path, digest("project"))
    private = book.save_source_update(0, text="Skip the old index; it has no dates.")
    words = "Favor dated reports from https://public.example/reports.\n\nSkip copies that omit the original date."
    shared = book.save_source_update(1, text=words, share=True)
    reopened = Notebook(tmp_path, digest("project"))
    assert reopened.read()["source_updates"] == {
        private: {"text": "Skip the old index; it has no dates.", "share": False},
        shared: {"text": words, "share": True},
    }
    assert reopened.read()["notes"] == {} and reopened.read()["coaching"] == {}
    expected = {"id": shared, "item_kind": "source_update", "authority": "owner_source_guidance", "text": words}
    frozen_ordinary = reopened.model_context()
    frozen_discovery = reopened.discovery_feedback("next")
    assert frozen_ordinary == {"hypotheses": [], "coaching": [expected]}
    assert frozen_discovery == [expected]
    with pytest.raises(ValueError), reopened.signing_note(shared):
        pytest.fail("Source guidance reached the premise signer")
    amended = words + "\nCompare the date with the first announcement."
    assert reopened.save_source_update(2, text=amended, share=True, update_id=shared) == shared
    assert reopened.discovery_feedback("later") == [{**expected, "text": amended}]
    with pytest.raises(ValueError, match="changed"):
        reopened.delete_source_update(2, shared)
    reopened.save_source_update(3, text=amended, update_id=shared)
    assert reopened.model_context() == {"hypotheses": [], "coaching": []}
    assert reopened.discovery_feedback("later") == []
    assert frozen_ordinary["coaching"] == frozen_discovery == [expected]
    reopened.delete_source_update(4, private)
    assert list(reopened.read()["source_updates"]) == [shared]
