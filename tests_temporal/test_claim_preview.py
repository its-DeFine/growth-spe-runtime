"""Exercise the owner launcher against snapshots written by the real collector."""

import json
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from test_qualified_worker import authority  # noqa: F401 - reusable public trust fixture

from spe_runtime.contracts import SourcePolicy, digest
from spe_runtime.public_sources import ENDPOINTS, PublicCollector
from spe_runtime.store import Store
from spe_runtime.v2.claim_preview import DRAFT_NAME, Preview, suggestions
from spe_runtime.v2.qualified_worker import private_dir

ROOT = Path(__file__).resolve().parents[1]
REVIEW = ROOT / "scripts/review.sh"


def capture(config, cycle, release_text, *, second_release=False):
    state = private_dir(config.parent / "state")
    now = datetime.now(UTC) - timedelta(minutes=1)
    policies = {s: SourcePolicy(s, "fixture", "test", True, expires_at="2099-01-01T00:00:00Z")
                for s in ENDPOINTS}

    def recorded(request):
        source = next(s for s, url in ENDPOINTS.items() if url == str(request.url))
        if source == "docs":
            return httpx.Response(200, text="Verified fixture pipeline documentation.")
        if source == "releases":
            body = [{"id": 42, "tag_name": "v1", "prerelease": False, "body": release_text,
                     "html_url": "https://github.com/livepeer/go-livepeer/releases/tag/v1",
                     "published_at": "2026-11-09T10:00:00Z"}]
            if second_release:
                body.append({**body[0], "id": 43, "tag_name": "v2",
                             "html_url": "https://github.com/livepeer/go-livepeer/releases/tag/v2"})
        elif source == "chain":
            method = json.loads(request.content)["method"]
            body = {"id": 1, "result": ("0xa4b1" if method == "eth_chainId" else
                                        {"hash": "0x1", "number": "0x1", "timestamp": "0x1"})}
        elif source == "forum":
            body = {"topic_list": {"topics": [{"id": 1, "title": "Test topic"}]}}
        else:
            body = {"id": 1, "title": "Test", "post_stream": {"posts": [
                {"id": 1, "cooked": "<p>A dated report.</p>", "post_number": 1}]}}
        return httpx.Response(200, json=body)

    store = Store(state / "public-sources.db")
    try:
        with httpx.Client(transport=httpx.MockTransport(recorded)) as client:
            collector = PublicCollector(store, policies, client)
            for source in ENDPOINTS:
                collector.collect(cycle, source, now.isoformat())
    finally:
        store.db.close()
    (state / "current.json").write_text(json.dumps({"cycle": cycle, "started": now.isoformat()}))


@pytest.fixture
def config(tmp_path):
    config = tmp_path / "runtime.json"
    config.write_bytes((ROOT / "deploy/local-live/runtime.json").read_bytes())
    capture(config, "first", "Release was announced.")
    return config


@contextmanager
def preview(config, *args):
    env = {**os.environ, "SPE_RUNTIME_CONFIG": str(config), "UV_OFFLINE": "1"}
    with subprocess.Popen([REVIEW, *args], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            url = process.stdout.readline().strip()
            assert url.startswith("http://127.0.0.1:"), process.stderr.read()
            origin = "http://" + urlsplit(url).netloc
            with httpx.Client(trust_env=False, base_url=url, headers={"Origin": origin}) as client:
                yield client
                assert client.post("close").status_code == 200
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.terminate()


def revision(html):
    return re.search(r'name="revision" value="([a-f0-9]+)"', html)[1]


def test_preview_saves_reopens_and_only_matches_exact_reviewed_claims(config):
    state = config.parent / "state"
    path = state / DRAFT_NAME
    # The no-argument launcher is also the first review entry point before enrollment.
    with preview(config) as client:
        page = client.get("").raise_for_status().text
        assert page.count('value="pending" selected') == 2
        assert 'href="https://docs.livepeer.org/llms.txt"' in page and "2026-11-09T10:00:00Z" in page
        assert "Source date unknown" in page and "Release was announced." in page
        assert not path.exists()
        data = {"revision": revision(page), "choice-0": "pending", "note-0": "Check this first.",
                "choice-1": "no", "note-1": "", "action": "all-yes"}
        response = client.post("edit", data=data).raise_for_status()
        assert response.text.count('value="yes" selected') == 2 and not path.exists()
        data["action"] = "all-no"
        assert client.post("edit", data=data).text.count('value="no" selected') == 2
        data["action"] = "save"
        assert client.post("edit", data=data, headers={"Origin": "https://wrong.test"}).status_code == 403
        response = client.post("edit", data=data)
        assert response.status_code == 303
        saved_url = response.headers["Location"]
        assert "Unsigned draft saved" in client.get(saved_url).raise_for_status().text
        assert client.get(saved_url).status_code == 200  # A browser reload repeats GET, including after saving.
        saved = path.read_bytes()
        assert client.post("edit", data={**data, "choice-1": "yes"}).status_code == 400
        assert path.read_bytes() == saved and path.stat().st_mode & 0o077 == 0
        assert not (state / "admissions").exists() and not (state / "approved-edition.json").exists()
    with preview(config, "items") as client:
        restored = client.get("").raise_for_status().text
        assert restored.count('value="pending" selected') == restored.count('value="no" selected') == 1
        assert "Check this first." in restored
        bad = {**data, "revision": revision(restored), "note-1": "password=should-never-appear"}
        refused = client.post("edit", data=bad)
        assert refused.status_code == 400 and "should-never-appear" not in refused.text and path.read_bytes() == saved

    # A fresh enrolled root creates fresh observation IDs. Match the issuer record, value and citation.
    enrolled = config.parent / "enrolled" / "runtime.json"
    enrolled.parent.mkdir()
    enrolled.write_bytes(config.read_bytes())
    capture(enrolled, "next", "Release was announced.")
    next_book = Preview.load(enrolled)
    carried, unmatched = suggestions(path, next_book.items, scope=next_book.scope)
    assert not unmatched and len(carried) == 2
    assert sorted(x.comment for x in carried.values()) == ["", "Check this first."]
    assert {x.selected for x in carried.values()} == {False, None}
    capture(enrolled, "changed", "Release was withdrawn.")
    changed = Preview.load(enrolled)
    carried, unmatched = suggestions(path, changed.items, scope=changed.scope)
    assert unmatched == 1 and len(carried) == 1 and next(iter(carried.values())).selected is None
    assert suggestions(path, changed.items, scope="0" * 64) == ({}, 2)


def test_registered_failure_does_not_fall_back_to_unsigned(config):
    active = config.with_name("active.json")
    active.write_text("{}")
    result = subprocess.run([REVIEW, "items", "--cli"], cwd=ROOT,
                            env={**os.environ, "SPE_RUNTIME_CONFIG": str(config), "UV_OFFLINE": "1"},
                            capture_output=True, text=True, check=False)
    assert result.returncode and "Unsigned claim preview" not in result.stdout


def test_review_dispatch_uses_companion_active_config(config, monkeypatch):
    from spe_runtime.v2 import claim_preview, review_form

    active = config.with_name("active.json")
    active.write_text('{"admissions":["active-fixture"]}')
    received = []
    monkeypatch.setattr(review_form, "main", received.extend)
    claim_preview.main(["items", "--config", str(config), "--cli"])
    assert received[received.index("--config") + 1] == str(active)


def test_desk_output_extends_saved_unsigned_form_for_its_cycle(config):
    from spe_runtime.v2.research_choices_summary import formal_desk_choices

    state = config.parent / "state"
    path = state / DRAFT_NAME
    desk_path = state / "claim-review-desk-results.json"
    proposals = [
        {"statement": "The sample clip contains captions.", "source": "https://example.org/clips/one (sample) and reviewer context"},
        {"statement": "The second clip uses a different codec.", "source": "https://example.org/clips/two"},
        {"statement": "The reviewer marked the clip <complete>.", "source": "https://example.org/clips/three"},
    ]
    output = {"cycle": "first", "desk_results": [
        {"desk": "livepeer", "coverage": {"status": "partial", "scope": "clips", "missing": []},
         "fact_ids": [], "proposals": proposals},
        {"desk": "spe", "coverage": {"status": "partial", "scope": "samples", "missing": []}, "fact_ids": []},
    ]}
    with preview(config, "preview") as client:
        original = client.get("").raise_for_status().text
        fields = {"action": "save", "revision": revision(original),
                  "choice-0": "no", "note-0": "Keep this note.", "choice-1": "yes", "note-1": ""}
        assert client.post("edit", data=fields).status_code == 303
        before = path.read_bytes()
        original = client.get("").raise_for_status().text
        fields["revision"] = revision(original)
        desk_path.write_text(json.dumps(output))
        page = client.get("").raise_for_status().text
        assert page.count("<fieldset>") == 5
        assert before == path.read_bytes()
        assert page.count('value="pending" selected') == 3
        assert page.count('value="no" selected') == page.count('value="yes" selected') == 1
        assert "Keep this note." in page and "unsigned" in page.lower()
        for row in proposals:
            assert row["statement"] in unescape(page)
        assert "https://example.org/clips/one" in page and "(sample) and reviewer context" in page
        assert "<complete>" not in page
        assert client.post("edit", data=fields).status_code == 400 and before == path.read_bytes()
        fields.update({"revision": revision(page), "choice-2": "yes", "note-2": "Captions checked.",
                       "choice-3": "no", "note-3": "", "choice-4": "pending", "note-4": "Check source."})
        for action in ("yes", "no", "pending"):
            bulk = client.post("edit", data={**fields, "action": "all-" + action}).raise_for_status().text
            assert bulk.count(f'value="{action}" selected') == 5 and "Keep this note." in bulk
            assert path.read_bytes() == before
        assert client.post("edit", data=fields).status_code == 303
        saved = path.read_bytes()
        assert json.loads(saved)["choices"] == json.loads(before)["choices"]
    with preview(config, "preview") as client:
        restored = client.get("").raise_for_status().text
        assert 'name="choice-2"><option value="pending">Pending</option><option value="yes" selected' in restored
        assert restored.count('value="no" selected') == restored.count('value="yes" selected') == 2
        assert restored.count('value="pending" selected') == 1
        for note in ("Keep this note.", "Captions checked.", "Check source."):
            assert note in restored
        book = Preview.load(config)
        matched, unmatched = suggestions(path, book.items, scope=book.scope)
        assert len(matched) == 2 and unmatched == 3
        assert {entry.comment for entry in matched.values()} == {"Keep this note.", ""}
        desk_keys = list(json.loads(saved)["desk_choices"])
        retained = formal_desk_choices(state, scope=book.scope, cycle=book.cycle)
        assert {r.id for r in retained.rows} == set(desk_keys)
        assert path.read_bytes() == saved
        assert [r.statement for r in retained.rows] == [p["statement"] for p in proposals]
        assert [r.source for r in retained.rows] == [p["source"] for p in proposals]
        assert [(r.selected, r.comment) for r in retained.rows] == [
            (True, "Captions checked."), (False, ""), (None, "Check source."),
        ]
        checked = {**output, "proposal_notes": {retained.rows[0].id: "The source covers only the first sample clip."}}
        desk_path.write_text(json.dumps(checked))
        revised = formal_desk_choices(state, scope=book.scope, cycle=book.cycle)
        assert revised.rows[0].source_check == ("The source covers only the first sample clip.",)
        assert revised.digest != retained.digest
        with pytest.raises(ValueError, match="3 saved desk choices or comments belong to a different"):
            formal_desk_choices(state, scope=digest("another scope"), cycle=book.cycle)
        with pytest.raises(ValueError, match="3 saved desk choices or comments belong to a different"):
            formal_desk_choices(state, scope=book.scope, cycle="another-cycle")
        fields["revision"] = revision(restored)
        desk_path.write_text(json.dumps({**output, "cycle": "past-cycle"}))
        with pytest.raises(ValueError, match="3 saved desk choices or comments have no matching proposal"):
            formal_desk_choices(state, scope=book.scope, cycle=book.cycle)
        other = client.get("").raise_for_status().text
        assert other.count("<fieldset>") == 2 and "different cycle" in other
        assert proposals[0]["statement"] not in other
        assert client.post("edit", data=fields).status_code == 400 and path.read_bytes() == saved
        desk_path.write_text(json.dumps({**output, "desk_results": [{"desk": "livepeer"}]}))
        invalid = client.get("")
        assert invalid.status_code == 400 and "desk results" in invalid.text
        desk_path.write_text(json.dumps(output))
        (state / "current.json").write_text(json.dumps({"cycle": "new-cycle"}))
        assert client.post("edit", data=fields).status_code == 400 and path.read_bytes() == saved


def test_preview_checks_repeated_proposals_without_merging_owner_choices(config):
    capture(config, "expanded", "A release was published.", second_release=True)
    state = config.parent / "state"
    output_path = state / "claim-review-desk-results.json"
    draft_path = state / DRAFT_NAME
    original = {"statement": "Revenue was 20 USDC.", "source": "https://example.org/a"}
    common = {"coverage": {"status": "partial", "scope": "revenue", "missing": []}, "fact_ids": []}
    desks = [{**common, "desk": "livepeer", "proposals": [original]}]
    output = {"cycle": "expanded", "desk_results": desks}
    output_path.write_text(json.dumps(output))
    with preview(config, "preview") as client:
        before = client.get("").raise_for_status().text
        data = {"revision": revision(before), "action": "save", "choice-0": "yes", "note-0": "",
                "choice-1": "no", "note-1": "", "choice-2": "yes", "note-2": "Original vote."}
        assert client.post("edit", data=data).status_code == 303
        original_votes = json.loads(draft_path.read_bytes())["desk_choices"]
        assert len(original_votes) == 1
        desks.append({**common, "desk": "spe", "proposals": [
            {**original, "statement": "Revenue   was 20 USDC."},
            {**original, "source": "https://example.org/b"},
            {**original, "statement": "Revenue was 21 USDC.", "source": original["source"] + " (funding terms)"},
            {**original, "statement": "Revenue was not 20 USDC."},
        ]})
        # The first output has no stored full-pass count. Its original seven samples remain authoritative.
        output_path.write_text(json.dumps(output))
        page = client.get("").raise_for_status().text
        assert "1 repeated agent proposal" in page
        assert page.count("Matching desks: Livepeer, SPE.") == 2
        assert page.count("Other claims cite this source.") == 4
        assert "Other claims cite this source." not in next(
            row for row in re.findall(r"<fieldset>.*?</fieldset>", page, re.DOTALL) if "https://example.org/b" in row)
        assert "8 records collected" in page and "First pass used 7 records" in page and "Original vote." in page
        assert page.count("<fieldset>") == 7
        data.update({"revision": revision(page), "choice-3": "no", "note-3": "Different desk vote."})
        for index in range(4, 7):
            data.update({f"choice-{index}": "pending", f"note-{index}": ""})
        assert client.post("edit", data=data).status_code == 303
        saved = draft_path.read_bytes()
        marks = json.loads(saved)["desk_choices"]
        assert all(marks[k] == mark for k, mark in original_votes.items())
        assert any(row == {"selected": False, "comment": "Different desk vote."} for row in marks.values())
        latest = client.get("").raise_for_status().text
        data["revision"] = revision(latest)
        output.update({"reviewed_records": 6, "source_check": {
            "records": 8, "unique_records": 7, "exact_duplicate_groups": 1, "exact_duplicate_rows": 1,
            "revision_groups": 1, "related_threads": 2}})
        output_path.write_text(json.dumps(output))
        checked = client.get("").raise_for_status().text
        assert "6 records reviewed" in checked
        assert "7 distinct records out of 8" in checked and "1 extra copy" in checked
        assert "1 source URL had multiple versions" in checked and "2 related forum threads" in checked
        assert "Original vote." in checked and "Different desk vote." in checked
        assert client.post("edit", data=data).status_code == 400 and draft_path.read_bytes() == saved
        del output["reviewed_records"]
        desks.append({**common, "desk": "livepeer", "proposals": [original]})
        output_path.write_text(json.dumps(output))
        repeated = client.get("").raise_for_status().text
        assert "Model coverage not measured" in repeated and "First pass used" not in repeated
        assert "2 repeated agent proposals" in repeated and repeated.count("<fieldset>") == 7
        assert repeated.count("Original vote.") == repeated.count("Different desk vote.") == 1
        assert output_path.read_text() == json.dumps(output) and draft_path.read_bytes() == saved
        cli = subprocess.run([REVIEW, "preview", "--config", str(config), "--cli"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        assert "7 distinct records out of 8" in cli and "2 repeated agent proposals" in cli
        assert "Model coverage not measured" in cli and "Matching desks: Livepeer, SPE." in cli
        # An older form could save a different choice for the second exact same-desk occurrence.
        prior = json.loads(saved)
        alias = digest(["desk-proposal", "expanded", "livepeer", original["statement"], original["source"], 1])
        prior["desk_choices"][alias] = {"selected": False, "comment": "Older independent decision."}
        draft_path.write_text(json.dumps(prior))
        conflicting = client.get("").raise_for_status().text
        assert conflicting.count("<fieldset>") == 8
        assert "Older independent decision." in conflicting and "Original vote." in conflicting
        # A formal review binds each saved occurrence, including two with identical answers.
        from spe_runtime.v2.research_choices_summary import formal_desk_choices

        primary = next(iter(original_votes))
        prior["desk_choices"][alias] = prior["desk_choices"][primary]
        draft_path.write_text(json.dumps(prior))
        formal = formal_desk_choices(state, scope=prior["scope"], cycle=prior["cycle"])
        assert {r.id for r in formal.rows if r.comment == "Original vote."} == {primary, alias}


def test_source_check_note_is_visible_without_editing_saved_proposal(config):
    state = config.parent / "state"
    source = "https://example.org/clips/one"
    statement = "A sample clip has a caption."
    note = "Compare <caption timing> across clips & samples."
    desk = {"desk": "livepeer", "coverage": {"status": "partial", "scope": "pilot", "missing": []},
            "fact_ids": [], "proposals": [{"statement": statement, "source": source}]}
    payload = {"cycle": "first", "desk_results": [desk]}
    path = state / "claim-review-desk-results.json"
    path.write_text(json.dumps(payload))
    with preview(config, "preview") as client:
        page = client.get("").raise_for_status().text
        data = {"revision": revision(page), "action": "save", "choice-0": "pending", "note-0": "",
                "choice-1": "pending", "note-1": "", "choice-2": "yes", "note-2": "Saved owner view."}
        assert client.post("edit", data=data).status_code == 303
        saved = (state / DRAFT_NAME).read_bytes()
        key, = json.loads(saved)["desk_choices"]
        data["revision"] = revision(client.get("").raise_for_status().text)
        payload["proposal_notes"] = {key: note}
        path.write_text(json.dumps(payload))
        checked = client.get("").raise_for_status().text
        row, = [x for x in re.findall(r"<fieldset>.*?</fieldset>", checked, re.DOTALL) if statement in x]
        assert (row.index(statement) < row.index(source)
                < row.index("Check against source") < row.index("Keep in this draft?"))
        assert "&lt;caption timing&gt; across clips &amp; samples" in row and "<caption timing>" not in row
        assert 'value="yes" selected' in row and "Saved owner view." in row
        assert client.post("edit", data=data).status_code == 400 and (state / DRAFT_NAME).read_bytes() == saved
        cli = subprocess.run([REVIEW, "preview", "--config", str(config), "--cli"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        assert f"Check against source: {note}" in cli and "Your note: Saved owner view." in cli


def save_existing_claim_draft(config, client):
    state = config.parent / 'state'
    desk = {'desk': 'livepeer', 'coverage': {'status': 'partial', 'scope': 'pilot', 'missing': []},
            'fact_ids': [], 'proposals': [{'statement': f'Pilot question {i}', 'source':
                'https://github.com/livepeer/go-livepeer/releases/tag/v1'} for i in range(28)]}
    desks = [{**desk, 'desk': name, 'proposals': desk['proposals'][i:i+10]}
             for name, i in [('livepeer', 0), ('spe', 10), ('world_technology', 20)]]
    (state / 'claim-review-desk-results.json').write_text(json.dumps({'cycle': 'first', 'desk_results': desks}))
    first = client.get('').raise_for_status().text
    fields = {'revision': revision(first), 'action': 'save'}
    for i in range(30):
        fields.update({f'choice-{i}': 'yes' if i % 2 else 'no',
                       f'note-{i}': f'Original comment {i}' if i < 24 else ''})
    assert client.post('edit', data=fields).status_code == 303
    return (state / DRAFT_NAME).read_bytes()


def test_private_notebook_and_ratings_reopen_without_changing_old_claim_draft(config):
    state = config.parent / 'state'
    with preview(config, 'preview') as client:
        before = save_existing_claim_draft(config, client)
        page = client.get('').raise_for_status().text
        assert 'href="#notebook"' in page and 'href="#source-decisions"' in page
        assert page.count('<fieldset>') == 30 and 'Earlier proposal citations' in page
        assert 'No selection reason was recorded' in page and 'No rating yet' in page
        draft = json.loads(before)
        claim_key = next(iter(draft['desk_choices']))
        claim = research_form(page, 'rate', claim_key)
        assert 'Original comment' not in claim['reason'] and not claim['rating']
        copied = client.post('rate', data={**claim, 'rating': 'low_value', 'action': 'copy'}).raise_for_status()
        loaded = research_form(copied.text, 'rate', claim_key)
        assert loaded['reason'] == draft['desk_choices'][claim_key]['comment'] and loaded['rating'] == 'low_value'
        assert not list(state.glob('research-notebook-*.json')) and before == (state / DRAFT_NAME).read_bytes()
        claim.update(rating='low_value', reason='Low relevance to our budget.', action='share')
        assert client.post('rate', data=claim, headers={'Origin': 'https://wrong.test'}).status_code == 403
        assert client.post('rate', data=claim).status_code == 303
        note = research_form(page, 'note', scope='market')
        note.update(scope='market', text='Check demand.\nBring an independent source.', action='hypothesis')
        stale = client.post('note', data=note)
        assert stale.status_code == 400 and note['text'] in stale.text  # unsaved text survives a stale tab
        page = client.get('').raise_for_status().text
        note['notebook_revision'] = research_form(page, 'note')['notebook_revision']
        assert client.post('note', data=note).status_code == 303
        page = client.get('').raise_for_status().text
        source = research_form(page, 'rate', 'releases/42')
        source.update(rating='should_skip', reason='Background release.', action='local')
        assert client.post('rate', data=source).status_code == 303
        assert (state / DRAFT_NAME).read_bytes() == before
    with preview(config, 'preview') as client:
        page = client.get('').raise_for_status().text
        assert page.count('<fieldset>') == 30 and 'Original comment 23' in page
        assert 'Check demand.\nBring an independent source.' in page
        assert 'Low relevance to our budget.' in page and 'Background release.' in page
        stored = research_form(page, 'note', match='Check demand.')
        stored.update(text='Owner context\nSecond line', action='premise')
        assert client.post('note', data=stored).status_code == 303
        page = client.get('').raise_for_status().text
        assert 'sign-note' in page and '--notebook-config' in page and 'Owner context' in page
        claim = research_form(page, 'rate', claim_key)
        claim.update(action='local', rating='useful', reason='')
        assert client.post('rate', data=claim).status_code == 303
        assert (state / DRAFT_NAME).read_bytes() == before
        assert not (state / 'approved-edition.json').exists()


def test_review_shows_actual_source_choices_and_checked_questions(config):
    from types import SimpleNamespace

    from spe_runtime.public_sources import saved_snapshots
    from spe_runtime.v2.hypothesis_check import check_hypotheses
    from spe_runtime.v2.source_selection import select_sources

    state = config.parent / "state"
    snapshots = saved_snapshots(state, "first")

    class RecordedDesk:
        def call(self, role, request, **_):
            if role == "reviewer":
                row = next(r for r in request["source_excerpts_as_data"] if "A dated report." in r["excerpt"])
                return SimpleNamespace(output={"status": "supported", "reason": "The saved post states this.",
                    "evidence": [{"citation_id": row["citation_id"], "url": row["url"], "quote": "A dated report."}]})
            return SimpleNamespace(output={"rows": [[r["index"], "skip" if r["source"] == "releases" else "use",
                "livepeer", f'Choice for {r["source"]}.'] for r in request["candidates_as_data"]]})

    port = RecordedDesk()
    selection = select_sources(port, "first", snapshots)
    selection["checks"] = check_hypotheses(port, "first", snapshots, [{"scope": "market", "text": "A dated report?"}])
    with preview(config, "preview") as client:
        old = client.get("").raise_for_status().text
        stale = research_form(old, "rate", "releases/42")
        (state / "source-selection.json").write_text(json.dumps(selection))
        html = client.get("").raise_for_status().text
        assert "Selection for this cycle" in html and "Choice for releases." in html
        assert "Historical background only." in html and "A proposal documents suggested work." in html
        assert "Source checks from this cycle" in html and "Supported" in html and "A dated report." in html
        assert ' · 6 records' in html and ' · 1 record' in html
        assert html.count('<fieldset>') == 1  # only the selected docs record can propose a claim
        assert client.post("rate", data={**stale, "action": "share", "rating": "good_choice"}).status_code == 400
        for key, rating in (("releases/42", "should_use"), ("docs/llms-index", "should_skip"),
                            ("forum-demand/1", "should_context")):
            form = research_form(client.get("").raise_for_status().text, "rate", key)
            assert client.post("rate", data={**form, "action": "share", "rating": rating}).status_code == 303
        html = client.get("").raise_for_status().text
        assert all(label + " · shared" in html for label in ("Should use", "Should skip", "Should be background"))
        assert not (state / DRAFT_NAME).exists()


def test_notebook_preserves_pasted_text_when_share_limit_is_full(config):
    from spe_runtime.v2.research_notebook import Notebook

    book = Preview.load(config)
    notebook = Notebook(book.state, book.scope)
    for i in range(4):
        notebook.save_note(i, scope="spe", text=f"{i}" + "a" * 3980, mode="hypothesis")
    original = notebook.path.read_bytes()
    with preview(config, "preview") as client:
        note = research_form(client.get("").raise_for_status().text, "note", scope="market")
        text = "Keep this exact paragraph.\n" + "World context. " * 80
        failed = client.post("note", data={**note, "scope": "market", "text": text, "action": "hypothesis"})
        assert failed.status_code == 400 and "16 KiB" in failed.text and notebook.path.read_bytes() == original
        recovered = research_form(failed.text, "note")
        assert recovered["text"] == text and recovered["scope"] == "market"
        assert client.post("note", data={**recovered, "action": "local"}).status_code == 303
        assert all(row["text"] != text.strip() for row in notebook.model_context()["hypotheses"])
        assert text.strip() in client.get("").raise_for_status().text


def research_form(page, action, key=None, *, match=None, scope=None):
    """Read the actual HTML form's submitted values, including hidden optimistic locks."""
    from html.parser import HTMLParser

    class Form(HTMLParser):
        def __init__(self):
            super().__init__()
            self.fields = self.name = None
            self.forms = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'form':
                self.fields = {} if attrs.get('action') == action else None
            if self.fields is None:
                return
            if tag == 'input' and 'name' in attrs:
                self.fields[attrs['name']] = attrs.get('value', '')
            if tag in ('textarea', 'select'):
                self.name = attrs['name']
                self.fields[self.name] = ''
            if tag == 'option' and 'selected' in attrs:
                self.fields[self.name] = attrs['value']
            self.in_textarea = tag == 'textarea'

        def handle_data(self, data):
            if self.fields is not None and self.name and self.in_textarea:
                self.fields[self.name] += data

        def handle_endtag(self, tag):
            if tag == 'form' and self.fields is not None:
                self.forms.append(self.fields)
                self.fields = None
            if tag in ('textarea', 'select'):
                self.name = None

    parsed = Form()
    parsed.feed(page)
    return next(row for row in parsed.forms if (key is None or row.get('item_key') == key)
                and (match is None or match in row.get('text', '')) and (scope is None or row.get('scope') == scope))


def test_discovery_feedback_on_search_and_link_stays_separate(config):
    from types import SimpleNamespace

    from spe_runtime.public_sources import saved_snapshots
    from spe_runtime.v2.public_search import PublicSearchError
    from spe_runtime.v2.research_notebook import Notebook
    from spe_runtime.v2.source_discovery import PublicSearchOutcomeError, discover_sources

    class RecordedDesk:
        def __init__(self):
            self.selected = [0, 1, 2]
            self.shortlist = [[0, "Check compatibility with the video workload."]]

        def call(self, role, request, **_):
            if request["task"] == "plan_public_discovery":
                menu = [{"engine": engine, "gap": "Does this workload have paying users?",
                         "why": "Find public evidence on customer demand.", "query": f"video inference {engine}"}
                        for engine in ("hn", "github", "crossref")]
                return SimpleNamespace(output={"menu": menu, "selected": self.selected})
            assert request["task"] == "assess_discovery_leads"
            return SimpleNamespace(output={"keep": self.shortlist})

    def lookup(engine, _query):
        if engine == "hn":
            raise PublicSearchError("No usable response.")
        if engine == "crossref":
            raise PublicSearchOutcomeError("uncertain", "Transport outcome unknown.")
        return [{"url": f"https://github.com/example/{slug}", "title": title, "snippet": "Video lookup excerpt."}
                for slug, title in (("runtime", "Video runtime <GPU>"), ("library", "Video library"))]

    state = config.parent / "state"
    snapshots = saved_snapshots(state, "first")
    sidecar = state / "source-discovery.json"
    port = RecordedDesk()
    result = discover_sources(port, "first", snapshots, search=lookup)
    failed, search, uncertain = result["searches"]
    lead, = search["links"]
    other, = search["other_links"]
    book = Preview.load(config)
    notebook = Notebook(book.state, book.scope)
    with preview(config, "preview") as client:
        before = save_existing_claim_draft(config, client)
        html = client.get("").raise_for_status().text
        assert 'href="#discovery"' in html and "No completed discovery report for this cycle." in html
        sidecar.write_text(json.dumps({**result, "cycle": "older"}))
        assert search["query"] not in client.get("").raise_for_status().text
        port.selected = []
        sidecar.write_text(json.dumps(discover_sources(port, "first", snapshots, search=lookup)))
        empty = client.get("").raise_for_status().text
        assert "Planning completed. No new searches" in empty and search["query"] not in empty
        port.selected = [0, 1, 2]
        zero = discover_sources(port, "first", snapshots, search=lambda *_: [])
        sidecar.write_text(json.dumps(zero))
        assert "0 returned" in client.get("").raise_for_status().text
        sidecar.write_text(json.dumps(result))
        html = client.get("").raise_for_status().text
        assert html.count("<fieldset>") == 30 and "Original comment 23" in html
        for item in (search["gap"], search["query"], search["why"], lead["reason"],
                     failed["error"], uncertain["error"], "Hacker News · community links",
                     "GitHub · public repositories", "Crossref · research literature"):
            assert item in html
        assert "<strong>Uncertain</strong>" in html and "<strong>Failed</strong>" in html and "0 returned" not in html
        assert "2 returned · 0 already seen · 1 shortlisted" in html
        assert f'href="{lead["url"]}"' in html and "Video runtime &lt;GPU&gt;" in html
        assert '<details><summary>Other returned links · 1' in html and f'href="{other["url"]}"' in html
        assert "No individual reason was recorded." in html and "Share rating for future discovery" in html
        search_form = research_form(html, "rate", failed["id"])
        search_form.update(action="local", rating="try_another_route", reason="Try a first-hand customer source.")
        assert client.post("rate", data=search_form).status_code == 303
        assert notebook.discovery_feedback("later") == []
        for row, rating in ((failed, "try_another_route"), (lead, "low_relevance"), (other, "useful")):
            form = research_form(client.get("").raise_for_status().text, "rate", row["id"])
            assert client.post("rate", data={**form, "action": "share", "rating": rating}).status_code == 303
        exported = notebook.discovery_feedback("later")
        assert {(row["item_kind"], row["decision"], row["rating"]) for row in exported} == {
            ("search", "failed", "try_another_route"), ("link", "shortlisted", "low_relevance"),
            ("link", "passed over", "useful"),
        }
        assert notebook.model_context()["coaching"] == [] and notebook.discovery_feedback("first") == []
        assert (state / DRAFT_NAME).read_bytes() == before
    with preview(config, "preview") as client:
        html = client.get("").raise_for_status().text
        assert "Try another search route · shared" in html and "Useful link · shared" in html
        assert "Try a first-hand customer source." in html
        stale = research_form(html, "rate", lead["id"])
        port.shortlist = []  # Same public item, changed shortlist decision.
        sidecar.write_text(json.dumps(discover_sources(port, "first", snapshots, search=lookup)))
        assert client.post("rate", data={**stale, "action": "local", "rating": "low_relevance"}).status_code == 400
        withdrawn = research_form(client.get("").raise_for_status().text, "withdraw")
        assert client.post("withdraw", data=withdrawn).status_code == 303
        assert len(notebook.discovery_feedback("later")) == 2 and (state / DRAFT_NAME).read_bytes() == before


def test_preview_opens_only_requested_section_once_after_binding(config, monkeypatch, capsys):
    from spe_runtime.v2 import claim_preview

    opened = []
    monkeypatch.setattr(claim_preview.sys, "platform", "darwin")
    monkeypatch.setattr(claim_preview.subprocess, "run", lambda argv, **_: opened.append(argv))
    def stop(server):
        assert server.socket.getsockname()[1] == server.server_port
        server.book.done = True
    monkeypatch.setattr(claim_preview.FormServer, "handle_request", stop)
    claim_preview.main(["preview", "--config", str(config)])
    assert not opened and "#" not in capsys.readouterr().out
    claim_preview.main(["preview", "--config", str(config), "--open-section", "discovery"])
    printed = capsys.readouterr().out.strip()
    assert printed.startswith("http://127.0.0.1:") and printed.endswith("/#discovery")
    assert opened == [["/usr/bin/open", printed]]
    claim_preview.main(["preview", "--config", str(config), "--open-section", "next-step"])
    printed = capsys.readouterr().out.strip()
    assert printed.endswith("/#next-step") and opened[-1] == ["/usr/bin/open", printed]


def test_topic_and_source_editors_save_separately(config):
    from urllib.parse import parse_qs, urlsplit

    from spe_runtime.v2.factbook_form import FormHandler
    from spe_runtime.v2.research_notebook import Notebook

    book = Preview.load(config)
    notebook = Notebook(book.state, book.scope)
    values = {"spe": "SPE costs pending", "livepeer": "Livepeer data to verify",
              "market": "Market context in two lines.\nSecond part.", "source-updates": "Review https://example.test/report next."}
    with preview(config, "preview") as client:
        before = save_existing_claim_draft(config, client)
        response = client.get("").raise_for_status()
        html = response.text
        assert "script-src 'self'" in response.headers["Content-Security-Policy"] and "script-src" not in FormHandler.content_policy
        assert client.get("notebook-buffers.js").raise_for_status().headers["Content-Type"].startswith("application/javascript")
        assert html.count('action="note"') == 3 and html.count('action="source-update"') == 1
        assert 'href="#source-updates"' in html and 'No completed discovery report for this cycle.' in html
        fields = {scope: research_form(html, "note", scope=scope) for scope in ("spe", "livepeer", "market")}
        fields["source-updates"] = research_form(html, "source-update")
        assert {form["editor"] for form in fields.values()} == {topic + "-new" for topic in values}
        wrong = {**fields["spe"], "scope": "livepeer", "text": values["spe"], "action": "hypothesis"}
        assert client.post("note", data=wrong).status_code == 400 and not notebook.read()["notes"]

        receipt = "11111111-1111-4111-8111-111111111111"
        for scope, action in (("spe", "local"), ("livepeer", "hypothesis"), ("market", "premise"), ("source-updates", "local")):
            route = "source-update" if scope == "source-updates" else "note"
            form = {**fields[scope], "action": action, "text": values[scope], "buffer_receipt": receipt}
            if scope != "spe":
                rejected = client.post(route, data=form)
                assert rejected.status_code == 400 and values[scope] in rejected.text
                assert rejected.text.count('data-editor=') == 1 and f'data-editor="{scope}-new"' in rejected.text
                form = {**research_form(rejected.text, route), "action": action, "buffer_receipt": receipt}
            saved = client.post(route, data=form)
            assert saved.status_code == 303
            location = urlsplit(saved.headers["Location"])
            assert parse_qs(location.query) == {"research": ["saved"], "editor": [scope + "-new"], "receipt": [receipt]}
            assert values[scope] not in location.query
        html = client.get("").raise_for_status().text
        for scope, text in values.items():
            anchor = scope if scope == "source-updates" else "notebook-" + scope
            section = html.partition(f'<section id="{anchor}">')[2].partition('</section>')[0]
            assert text in section and all(other not in section for other in values.values() if other != text)
        assert notebook.model_context() == {"hypotheses": [{"scope": "livepeer", "text": values["livepeer"]}], "coaching": []}
        source = research_form(html, "source-update", match=values["source-updates"])
        assert client.post("source-update", data={**source, "action": "share"}).status_code == 303
        coaching = notebook.model_context()["coaching"]
        assert len(coaching) == 1 and coaching[0]["item_kind"] == "source_update" and coaching[0]["text"] == values["source-updates"]
        source = research_form(client.get("").raise_for_status().text, "source-update", match=values["source-updates"])
        assert client.post("source-update", data={**source, "action": "local"}).status_code == 303
        assert notebook.model_context()["coaching"] == [] and (book.state / DRAFT_NAME).read_bytes() == before


def test_saved_notes_show_scope_destination_and_real_selection_cutoff(config):
    from spe_runtime.v2.live_cycle import prepare_source_review
    from spe_runtime.v2.model_port import AdapterNotConfigured
    from spe_runtime.v2.research_notebook import Notebook

    book = Preview.load(config)
    notebook = Notebook(book.state, book.scope)
    for idx, scope in enumerate(("spe", "livepeer", "market")):
        notebook.save_note(idx, scope=scope, text=f"My saved {scope} question")
    before = notebook.path.read_bytes()
    with preview(config, "preview") as client:
        response = client.get("").raise_for_status()
        assert 'href="#next-step"' in response.text
        assert '3 private' in response.text
        assert 'This cycle can still receive questions' in response.text
        assert all(f'<th scope="row">{label}</th><td>1</td>' in response.text
                   for label in ("SPE", "Livepeer", "Market / world"))
        assert notebook.path.read_bytes() == before and not notebook.model_context()["hypotheses"]
        form = research_form(response.text, "note", match="My saved market question")
        assert client.post("note", data={**form, "action": "hypothesis"}).status_code == 303
        html = client.get("").raise_for_status().text
        assert "2 private" in html and "1 shared for source checks" in html
        assert notebook.model_context()["hypotheses"] == [{"scope": "market", "text": "My saved market question"}]

        # Fail at the real provider boundary after the production runner has frozen its inputs.
        # Disabling live model calls keeps this test offline.
        cfg = json.loads(config.read_bytes())
        cfg["live_models"] = False
        config.write_text(json.dumps(cfg))
        with pytest.raises(AdapterNotConfigured, match="disabled"):
            prepare_source_review(config, book.state, json.loads((book.state / "current.json").read_bytes()),
                                  list(book.sources.values()))
        html = client.get("").raise_for_status().text
        assert "This cycle already fixed its source-check inputs" in html
        assert "the next fresh source selection" in html
        assert "Share now to include your context in this cycle" in html
        assert not (book.state / "source-selection.json").exists()


def test_continue_requires_trusted_local_launcher_and_keeps_editor_tab(config):
    with preview(config, "preview") as client:
        html = client.get("").raise_for_status().text
        assert "Continue to signed Knowledge review" in html and "trusted terminal" in html
        assert client.post("continue", headers={"Origin": "https://wrong.test"}).status_code == 403
        result = client.post("continue", data={"action": "continue"})
        assert result.status_code == 400 and "trusted terminal" in result.text
        assert not (config.parent / "state" / DRAFT_NAME).exists()


def test_open_preview_follows_only_current_private_browser_stage(config):
    from spe_runtime.v2.factbook_form import FormServer
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_inputs import knowledge
    from spe_runtime.v2.run_report import replace_file

    book = Preview.load(config)
    descriptor = book.state / "artifact-review.json"
    registration = {"cycle": book.cycle, "stage": "knowledge", "url": None}
    with preview(config, "preview") as client, FormServer(book, 0) as stage:
        saved = save_existing_claim_draft(config, client)
        assert "Continue to signed Knowledge review" in client.get("").raise_for_status().text
        replace_file(descriptor, json.dumps(registration))
        waiting = client.get("").raise_for_status().text
        assert "Waiting for the current stage review" in waiting and "YubiKey" not in waiting
        # A Continue button in an older tab is navigation only once browser mode is active.
        old_button = client.post("continue", data={"action": "continue"})
        assert old_button.status_code == 303 and old_button.headers["Location"].endswith("/#next-step")

        current_path = book.state / "current.json"
        current = json.loads(current_path.read_bytes())
        admission = knowledge(book.state, book.cycle, book.sources.values(), ())
        admit(config.parent, json.loads(config.read_bytes()), current, admission)
        url = stage.origin + stage.prefix
        ready = {**registration, "url": url, "run": "this-run", "subject": "a" * 64}
        replace_file(descriptor, json.dumps(ready))
        html = client.get("").raise_for_status().text
        assert html.index("Open current stage review") < html.index('<h2 id="claims">')
        assert f'href="{url}"' in html and "YubiKey" not in html
        assert book.path.read_bytes() == saved

        for invalid in (url.replace("127.0.0.1", "127.0.0.1.example.test"),
                        url.replace("http://", "https://"), url + "?x=1",
                        url.replace(stage.prefix, "/wrong/"), url.replace(str(stage.server_port), "99999", 1)):
            replace_file(descriptor, json.dumps({**ready, "url": invalid}))
            html = client.get("").raise_for_status().text
            assert "Open current stage review" not in html and "YubiKey" not in html

        replace_file(descriptor, json.dumps({**ready, "cycle": "old-cycle"}))
        assert "Continue to signed Knowledge review" in client.get("").raise_for_status().text
        replace_file(descriptor, json.dumps(ready))
        descriptor.chmod(0o644)
        assert "Open current stage review" not in client.get("").raise_for_status().text
        private = descriptor.rename(descriptor.with_suffix(".private"))
        private.chmod(0o600)
        descriptor.symlink_to(private)
        assert "Open current stage review" not in client.get("").raise_for_status().text

        replace_file(descriptor, json.dumps({**ready, "url": None}))
        waiting = client.get("").raise_for_status().text
        assert "Waiting for the current stage review" in waiting and url not in waiting
        replace_file(descriptor, json.dumps(ready))
        current["stages"]["opportunity"] = "b" * 64
        replace_file(current_path, json.dumps(current))
        assert url not in client.get("").raise_for_status().text
        replace_file(descriptor, json.dumps({**ready, "stage": "opportunity"}))
        assert url in client.get("").raise_for_status().text
        current["finished"] = "no new opportunities"
        replace_file(current_path, json.dumps(current))
        finished = client.get("").raise_for_status().text
        assert "This cycle has finished" in finished and url not in finished
        assert book.path.read_bytes() == saved


def test_continue_post_opens_only_fixed_private_command(config, monkeypatch, authority):  # noqa: F811
    from threading import Thread

    from spe_runtime.v2 import claim_preview
    from spe_runtime.v2.factbook_form import FormServer

    book = Preview.load(config)
    launcher = book.state / "Continue-to-Knowledge.command"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    opened = []
    monkeypatch.setattr(claim_preview.sys, "platform", "darwin")
    monkeypatch.setattr(claim_preview.subprocess, "run", lambda argv, **_: opened.append(argv))
    with FormServer(book, 0, claim_preview.PreviewHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(trust_env=False, base_url=server.origin + server.prefix,
                              headers={"Origin": server.origin}) as client:
                html = client.get("").raise_for_status().text
                assert 'action="continue" target="_blank"' in html
                assert "Set up YubiKey and continue" in html and "Save any edits" in html
                assert client.get("continue").status_code == 404 and opened == []

                # Simulate later enrollment using this fixture's actual public trust registry.
                enrolled = config.with_name("enrolled.json")
                cfg = json.loads(config.read_bytes())
                cfg["trust"] = {"audience": "test-audience", "registry": authority[2].name,
                                "revocations": "revocations.json"}
                cfg["truth"].update(operator="test-issuer", key_id="test-public-key")
                cfg["review_signer"] = {"issuer": "test-issuer", "key_id": "test-public-key", "sign_with": ["false"]}
                enrolled.write_text(json.dumps(cfg))
                (book.state / "knowledge-signing-runtime.json").symlink_to(enrolled)
                assert "Set up YubiKey and continue" in client.get("").raise_for_status().text
                # The enrolled signer must also belong to this preview's operator, audience and state.
                preview_cfg = json.loads(config.read_bytes())
                preview_cfg["trust"]["audience"] = cfg["trust"]["audience"]
                preview_cfg["truth"]["operator"] = cfg["truth"]["operator"]
                config.write_text(json.dumps(preview_cfg))
                ready = client.get("").raise_for_status().text
                assert '>Continue to signed Knowledge review</button>' in ready
                assert f"--signing-config {enrolled} --cycle first" in ready
                assert client.post("continue", data={"action": "continue", "command": "ignored"}).status_code == 400
                assert client.post("continue", data={"action": "continue"},
                                   headers={"Origin": "https://other.test"}).status_code == 403 and opened == []
                sent = client.post("continue", data={"action": "continue"})
                assert sent.status_code == 303 and opened == [
                    ["/usr/bin/open", "-na", "Ghostty", "--args", "-e", "/usr/bin/env", str(launcher)]
                ]
                assert "Check Ghostty" in client.get(sent.headers["Location"]).raise_for_status().text
                assert client.get("").status_code == 200 and not book.done and not book.path.exists()
                launcher.chmod(0o755)
                assert client.post("continue", data={"action": "continue"}).status_code == 400
                launcher.rename(book.state / "another.command")
                launcher.symlink_to(book.state / "another.command")
                assert client.post("continue", data={"action": "continue"}).status_code == 400 and len(opened) == 1
        finally:
            server.shutdown()
            thread.join()


def test_context_choice_uses_next_knowledge_admission(config):
    from spe_runtime.v2.live_cycle import admit
    from spe_runtime.v2.live_inputs import knowledge
    from spe_runtime.v2.research_notebook import Notebook

    book = Preview.load(config)
    notebook = Notebook(book.state, book.scope)
    for index, scope in enumerate(("spe", "livepeer", "market")):
        notebook.save_note(index, scope=scope, text=f"Fixture {scope} working context")
    with preview(config, "preview") as client:
        html = client.get("").raise_for_status().text
        form = research_form(html, "note", match="Fixture market")
        assert client.post("note", data={**form, "action": "context"}).status_code == 303
        assert html.count('value="context">Share with SPE as context') == 6
        assert "Share now to include your context in this cycle" in html
        assert "Factual claims still need evidence" in html and "Actions need separate approval" in html

        html = client.get("").raise_for_status().text
        assert "2 private" in html and "1 shared with SPE" in html
        assert {note["scope"]: note["mode"] for note in notebook.read()["notes"].values()} == {
            "spe": "local", "livepeer": "local", "market": "context"}
        assert notebook.working_context() == [{"scope": "market", "text": "Fixture market working context"}]
        assert not notebook.model_context()["hypotheses"] and not notebook.discovery_feedback("first")
        assert not (book.state / DRAFT_NAME).exists()

        # Admit through the same builder and current-cycle writer used by the live runner.
        current = json.loads((book.state / "current.json").read_bytes())
        admitted = knowledge(book.state, book.cycle, book.sources.values(), (),
                             working_context=notebook.working_context())
        admit(config.parent, json.loads(config.read_bytes()), current, admitted)
        html = client.get("").raise_for_status().text
        assert "Knowledge already fixed the context for all three stages" in html
        assert "Changes now apply to the next Knowledge cycle" in html
        form = research_form(html, "note", match="Fixture market")
        assert client.post("note", data={**form, "action": "local"}).status_code == 303
        assert "3 private" in client.get("").raise_for_status().text and not notebook.working_context()
        assert admitted.working_context and (book.state / "content" / admitted.working_context.sha256).is_file()


def test_new_cycle_archives_previous_desk_choices_before_knowledge_review(config, monkeypatch):
    import asyncio

    from spe_runtime.public_sources import saved_snapshots
    from spe_runtime.v2 import live_cycle
    from spe_runtime.v2.claim_preview import Draft, DraftChoice, matching_key
    from spe_runtime.v2.research_choices_summary import formal_desk_choices

    book = Preview.load(config)
    source_key = matching_key(next(iter(book.items.values())))
    old = Draft(scope=book.scope, cycle="previous", choices={source_key: DraftChoice(selected=True)},
                desk_choices={digest("previous proposal"): DraftChoice(selected=False, comment="Reviewed earlier.")})
    book.path.write_text(old.model_dump_json())
    original = book.path.read_bytes()
    desk = {"desk": "spe", "coverage": {"status": "partial", "scope": "pilot", "missing": []},
            "fact_ids": [], "proposals": [{"statement": "Fresh proposal.", "source": "https://example.org/pilot"}]}
    (book.state / "claim-review-desk-results.json").write_text(json.dumps({"cycle": book.cycle, "desk_results": [desk]}))
    version, _, proposals, _ = book.current()
    with pytest.raises(ValueError, match="preparing its review draft"):
        book.save(version, {key: DraftChoice(selected=True) for key in proposals})
    assert book.path.read_bytes() == original
    monkeypatch.setattr(live_cycle, "collect", lambda state, cycle, started, catalog: saved_snapshots(state, cycle, catalog))
    asyncio.run(live_cycle.run_cycle(config, collect_only=True))

    review = formal_desk_choices(book.state, scope=book.scope, cycle=book.cycle)
    assert [(r.statement, r.selected, r.comment) for r in review.rows] == [("Fresh proposal.", None, "")]
    current = Draft.model_validate_json(book.path.read_bytes())
    assert current.cycle == book.cycle and current.choices == old.choices and not current.desk_choices
    archives = list((book.state / "review-drafts").iterdir())
    assert len(archives) == 1 and archives[0].read_bytes() == original
    updated = current.model_copy(update={"desk_choices": {review.rows[0].id: DraftChoice(selected=True)}})
    book.path.write_text(updated.model_dump_json())
    asyncio.run(live_cycle.run_cycle(config, collect_only=True))
    assert book.path.read_text() == updated.model_dump_json() and archives[0].read_bytes() == original
