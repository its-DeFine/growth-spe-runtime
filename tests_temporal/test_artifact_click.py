"""Exercise the final artifact's actual loopback form with a disposable draft."""

import json
import re
from contextlib import contextmanager
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from spe_runtime.v2 import review_form
from spe_runtime.v2.factbook_form import FormServer
from spe_runtime.v2.interfaces import PlanDraft
from spe_runtime.v2.item_review import ReviewItem
from spe_runtime.v2.live_inputs import pin
from spe_runtime.v2.qualified_worker import edition_content, private_dir


@pytest.fixture
def book(tmp_path):
    state = private_dir(tmp_path / 'state')
    private_dir(state / 'content')
    runtime = SimpleNamespace(state=state, content=edition_content(state),
                              config=SimpleNamespace(temporal_ui_base='http://localhost:8233',
                                                     server=SimpleNamespace(namespace='default')))
    ref = pin('public-release', 'sample evidence')
    row = ReviewItem('release', 'release version', 'public release', 'a' * 64, 'b' * 64,
                     'version 1 (supported)', (('Release', 'https://example.org/v1'),))
    book = object.__new__(review_form.PendingReview)
    book.__dict__.update(
        config=tmp_path / 'config.json', runtime=runtime, admission=SimpleNamespace(kind='knowledge', cycle_id='cycle'),
        items={row.id: row}, subject=ref, pending={'run': 'run', 'workflow': 'research/example'}, state={}, artifact_click=True,
        draft_fields={'keep-0': 'no', 'note-0': 'Check date'}, draft_notice='', research=None,
        review_scope='b' * 64, draft_path=state / 'claim-review-draft.json',
        record=AsyncMock(), submit=AsyncMock(return_value='Recorded change.'),
    )
    from spe_runtime.v2.claim_preview import Draft, DraftChoice, matching_key

    book.draft_path.write_text(Draft(scope=book.review_scope, cycle='cycle', choices={
        matching_key(row): DraftChoice(selected=False, comment='Check date'),
    }).model_dump_json())
    return book


@contextmanager
def serve(book):
    with FormServer(book, 0, review_form.ReviewHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=server.origin + server.prefix, headers={'Origin': server.origin},
                              trust_env=False) as client:
                yield client
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize('stage', ['knowledge', 'opportunity'])
def test_artifact_items_pin_explicit_post_and_retain_edited_choices(book, stage):
    book.admission.kind = stage
    data = {'draft': book.subject.sha256, 'keep-0': 'no', 'note-0': 'Check date'}
    with serve(book) as client:
        html = client.get('').raise_for_status().text
        assert 'href="http://localhost:8233/namespaces/default/workflows/research%2Fexample/run/history"' in html
        if stage == 'knowledge':
            data['research-digest'] = re.search(r'name="research-digest" value="([0-9a-f]+)"', html)[1]
        assert 'Go to the next stage' in html and 'value="advance"' in html and 'value="reject"' in html
        assert 'value="no" selected' in html and 'Check date' in html
        assert 'version 1' in html and 'https://example.org/v1' in html
        assert 'scripts/review.sh' not in html
        assert client.get('submit?action=advance').status_code == 404
        assert client.post('submit', data={**data, 'action': 'all'}).raise_for_status().text.count('value="yes" selected') == 1
        for altered in ({'Origin': 'https://other.test'}, {'Host': 'other.test'}):
            assert client.post('submit', data={**data, 'action': 'advance'}, headers=altered).status_code == 403
        assert client.post('submit', data={**data, 'action': 'advance', 'draft': 'c' * 64}).status_code == 400
        assert client.post('submit', data={**data, 'action': 'advance', 'keep-0': 'pending'}).status_code == 400
        assert client.post('submit', data={**data, 'action': 'sign'}).status_code == 400
        book.record.assert_not_awaited()
        book.submit.assert_not_awaited()
        edited = {**data, 'action': 'advance', 'keep-0': 'yes', 'note-0': 'Keep the date.'}
        assert 'Decision recorded' in client.post('submit', data=edited).raise_for_status().text
        choice = book.submit.await_args.args[0]['release']
        assert choice.selected is True and choice.comment == 'Keep the date.'
        assert 'Decision recorded' in client.post('submit', data={'draft': book.subject.sha256, 'action': 'reject'}).text
        book.record.assert_awaited_once_with('reject', None, None)


def test_review_and_saved_report_show_the_same_wallet_budget(book):
    from spe_runtime.v2.run_report import RunReports, stage_snapshot, yt_budget_lines
    from spe_runtime.v2.yt_funding import WalletFunding

    value = WalletFunding.model_validate_json(json.dumps({
        'as_of': '2026-11-01T12:00:00Z', 'status': 'complete', 'budget_usd': '7.00',
        'basis': 'matured_net_interest', 'verified_matured_usd': '7.00',
        'coverage': 'Ethereum and Arbitrum', 'issues': [],
        'early_claim': {
            'status': 'verified', 'accrued_open_usd': '2.00', 'remaining_to_maturity_usd': '9.00',
            'fee_usd': '0.25', 'single_transaction_verified': True, 'basis': 'Synthetic read-only simulation.',
        },
        'positions': [{
            'chain': 'Ethereum', 'symbol': 'YT-TEST', 'maturity': '2026-12-01T00:00:00Z',
            'quantity': '100', 'unit_mark_usd': '0.42', 'mark_usd': '42.00',
            'expected_maturity_usd': '11.00', 'remaining_yield_usd': '9.00',
            'replacement_symbol': 'YT-TEST-2', 'replacement_maturity': '2027-03-01T00:00:00Z',
            'replacement_estimate_usd': '15.00', 'replacement_basis': 'Assumes the same principal.',
        }, {
            'chain': 'Ethereum', 'symbol': 'YT-PAST', 'maturity': '2026-10-01T00:00:00Z',
            'quantity': '50', 'unit_mark_usd': '0', 'mark_usd': '0', 'matured_proceeds_usd': '7.00',
            'replacement_basis': 'Matured.',
        }],
    }))
    book.admission.kind = 'opportunity'
    book.admission.context = SimpleNamespace(cutoff=value.as_of)
    ref = book.admission.yt_funding = book.runtime.content.put('yt-funding', value)
    with serve(book) as client:
        form = client.get('').raise_for_status().text
    stage = stage_snapshot('opportunity', {}, book.runtime.content)
    stage['yt_funding'] = yt_budget_lines(book.runtime.content, ref)
    report = RunReports(book.runtime.state).write('test', 'test', 'opportunity', 'completed', stage)
    for text in (form, (report / 'report.html').read_text(), (report / 'report.md').read_text()):
        assert all(s in text for s in ('YT planning budget', '$7.00 from matured YTs', 'matures 2026-12-01',
                                       'Still claimable: $7.00', 'Estimated payout then: $11.00',
                                       'next term could pay $15.00', '2027-03-01', 'same principal',
                                       '$2.00 earned so far', 'one transaction', 'Estimated net: $1.75',
                                       '$9.00 in additional earnings', 'by that date: $9.00'))
        assert '$42.00' not in text
    legacy = value.model_copy(update={'basis': 'legacy_sale_marks', 'budget_usd': value.positions[0].mark_usd,
                                      'verified_matured_usd': None, 'early_claim': None})
    book.admission.yt_funding = book.runtime.content.put('yt-funding', legacy)
    with serve(book) as client:
        legacy_form = client.get('').raise_for_status().text
    assert 'did not measure matured payouts' in legacy_form
    assert 'Available to claim' not in legacy_form


def test_artifact_plan_has_one_choice_per_recommendation_and_research_brief(book):
    ref = book.subject.model_dump()
    draft = PlanDraft.model_validate_json(json.dumps({
        'schema': 'spe.plan.v1', 'dated_at': '2026-12-01T00:00:00Z', 'world_digest': 'c' * 64,
        'goal_id': 'verify', 'unknown_slots': 0, 'rejected_count': 0, 'limits': [],
        'research': [{'schema': 'spe.gap.v1', 'pin': ref, 'candidate': {**ref, 'id': 'fixture-brief'},
                      'edition': ref, 'affected_claim': ref, 'discriminator': 'conditional_research',
                      'research_lead_id': ref['sha256'], 'requested_scope': 'Can this fixture save time?',
                      'knowledge_request': 'Time the private fixture.', 'assigned_desks': ['fixture'],
                      'answer': None, 'review': None, 'status': 'open', 'resume_condition': 'A measured result.',
                      'revisit_trigger': 'Stop after the fixture.', 'expires': '2026-12-04T00:00:00Z'}],
        'rejection_reasons': [], 'operator_fact_refs': [], 'decision_line': [{'idea_id': ref['id']}],
        'ideas': [{'idea': ref, 'goal_id': 'verify', 'reasons': [ref], 'against_reasons': [],
                   'cost': '0', 'budget': '5', 'currency': 'USD', 'owner': 'reviewer', 'stop_rule': 'after one check',
                   'actions': [{'order': 1, 'action': 'Read <release>', 'evidence_refs': [ref],
                                'measure': 'versions', 'target': '1', 'due_at': '2026-12-04T00:00:00Z'}]}],
    }))
    book.admission.kind = 'plan'
    book.subject = book.runtime.content.put('plan', draft)
    book.plan = book.runtime.content.get(book.subject, PlanDraft)
    book.state = {'artifact': SimpleNamespace(pin=book.subject), 'draft': draft}
    book.draft_fields.clear()
    book.items = review_form.review_items(book.runtime.content, book.admission, book.state)
    with serve(book) as client:
        html = client.get('').raise_for_status().text
        assert all(value in html for value in ('Finish review', 'Reject plan', 'Read &lt;release&gt;',
                                               'after one check', '0 USD', 'public-release', '2026-12-04'))
        assert html.count('<select name="keep-') == html.count('<textarea name="note-') == 2
        assert 'Time the private fixture.' in html and 'Accept all' in html and 'Accept none' in html
        data = {'draft': book.subject.sha256, 'keep-0': 'pending', 'keep-1': 'pending',
                'note-0': '', 'note-1': 'Revisit the timing.'}
        for action, vote in [('all', 'yes'), ('none', 'no')]:
            response = client.post('submit', data={**data, 'action': action}).raise_for_status().text
            assert response.count(f'value="{vote}" selected') == 2 and 'Revisit the timing.' in response
        for incomplete in ({'draft': book.subject.sha256}, data):
            assert client.post('submit', data={**incomplete, 'action': 'advance'}).status_code == 400
        book.submit.assert_not_awaited()
        client.post('submit', data={**data, 'action': 'advance', 'keep-0': 'yes'}).raise_for_status()
        choices, = book.submit.await_args.args
        assert [choice.selected for choice in choices.values()] == [True, None]
        assert list(choices.values())[1].comment == 'Revisit the timing.'
        client.post('submit', data={'draft': book.subject.sha256, 'action': 'reject'}).raise_for_status()
        book.record.assert_awaited_once_with('reject', None, None)


def test_artifact_link_only_clears_its_own_descriptor(book):
    path = book.runtime.state / 'artifact-review.json'
    with FormServer(book, 0, review_form.ReviewHandler) as server:
        url = server.origin + server.prefix
        with review_form.artifact_link(book, url):
            descriptor = json.loads(path.read_bytes())
            assert descriptor == {'cycle': 'cycle', 'stage': 'knowledge', 'run': 'run',
                                  'subject': book.subject.sha256, 'url': url}
            assert path.stat().st_mode & 0o777 == 0o600
        assert json.loads(path.read_bytes()) == {**descriptor, 'url': None}
        with review_form.artifact_link(book, url):
            newer = {**descriptor, 'stage': 'opportunity', 'url': None}
            path.write_text(json.dumps(newer))
        assert json.loads(path.read_bytes()) == newer


def test_artifact_requires_the_configured_local_signer():
    from conftest import CLONE

    from spe_runtime.v2.runtime_config import ReviewSigner, RuntimeConfig

    config = RuntimeConfig.model_validate_json((CLONE / 'deploy/local-live/runtime.json').read_bytes())
    script = str(CLONE / 'scripts/sign_local.sh')
    for command in (None, ('scripts/sign_local.sh',), ('/tmp/external-review-signer',), (script, 'argument'), (script,)):
        signer = ReviewSigner(issuer='test-owner', key_id='fixture', sign_with=command) if command else None
        bound = config.model_copy(update={'review_signer': signer})
        if command == (script,):
            review_form.require_artifact_signer(bound)
        else:
            with pytest.raises(ValueError, match='local software signer'):
                review_form.require_artifact_signer(bound)


def test_knowledge_form_signs_each_displayed_desk_choice_and_refuses_a_changed_snapshot(book):
    from urllib.parse import urlencode

    from spe_runtime.v2.claim_preview import Draft, DraftChoice, proposal_key
    from spe_runtime.v2.interfaces import ProposedFact

    scope = 'b' * 64
    book.review_scope = scope
    book.draft_path = book.runtime.state / 'claim-review-draft.json'
    rows, saved = [], {}
    for i in range(28):
        desk = ('livepeer', 'spe', 'world_technology')[i // 10]
        fact = ProposedFact(statement=f'Fixture proposal {i} <as written>', source=f'https://example.org/record/{i}')
        key = proposal_key('cycle', desk, fact)
        rows.append((desk, fact, key))
        saved[key] = DraftChoice(selected=i < 23, comment=f'Saved fixture note {i}')
    desk_path = book.runtime.state / 'claim-review-desk-results.json'
    desk_data = {'cycle': 'cycle', 'desk_results': [
        {'desk': name, 'coverage': {'scope': 'sample', 'status': 'partial', 'missing': []}, 'fact_ids': [],
         'proposals': [fact.model_dump() for desk, fact, _ in rows if desk == name]}
        for name in ('livepeer', 'spe', 'world_technology')], 'proposal_notes': {rows[0][2]: 'Check exact wording.'}}
    desk_path.write_text(json.dumps(desk_data))
    book.draft_path.write_text(Draft(scope=scope, cycle='cycle', choices={}, desk_choices=saved).model_dump_json())
    before = book.draft_path.read_bytes()
    with serve(book) as client:
        html = client.get('').raise_for_status().text
        assert 'Fixture proposal 27 &lt;as written&gt;' in html
        assert 'Check exact wording.' in html and 'Saved fixture note 23' in html
        assert html.count('data-desk-choice') >= 28 and '23</output> of 28' in html
        assert re.findall(r'<button type="button" data-select-proposals="(yes|no)" hidden>(.*?)</button>', html) == [
            ('yes', 'Select all proposals'), ('no', 'Select none'),
        ]
        snapshot = re.search(r'name="research-digest" value="([0-9a-f]+)"', html)[1]
        data = {'action': 'advance', 'draft': book.subject.sha256, 'research-digest': snapshot,
                'keep-0': 'pending', 'note-0': ''}
        for i, (_, _, key) in enumerate(rows):
            data[f'desk-{key}'] = 'no' if i < 2 else 'yes' if i < 23 else 'pending'
            data[f'desk-note-{key}'] = ('Έλεγξε τη μέτρηση. ' * 180).strip()
        assert len(urlencode(data)) > 256_000
        none = {**data, **{f'desk-{key}': 'no' for _, _, key in rows}}
        page = client.post('submit', data={**none, 'action': 'all'}).raise_for_status().text
        assert '0</output> of 28' in page and page.count('value="no" selected') == 28
        assert client.post('submit', data={**data, 'research-digest': ''}).status_code == 400
        partial = data.copy()
        del partial[f'desk-{rows[6][2]}']
        assert client.post('submit', data=partial).status_code == 400
        assert client.post('submit', data={**data, 'desk-injected': 'yes'}).status_code == 400
        assert client.post('submit', data={**data, 'research-digest': '0' * 64}).status_code == 400
        desk_data['proposal_notes'][rows[0][2]] = 'New source check.'
        desk_path.write_text(json.dumps(desk_data))
        stale = client.post('submit', data=data)
        assert stale.status_code == 400 and 'changed' in stale.text.lower()
        book.submit.assert_not_awaited()
        refreshed = client.get('').raise_for_status().text
        data['research-digest'] = re.search(r'name="research-digest" value="([0-9a-f]+)"', refreshed)[1]
        assert 'New source check.' in refreshed and data['research-digest'] != snapshot
        assert 'Decision recorded' in client.post('submit', data=data).raise_for_status().text
        choices, packet = book.submit.await_args.args
        assert choices['release'].selected is None
        assert packet.run == 'run' and packet.cycle == 'cycle' and packet.draft_digest == data['research-digest']
        assert [r.selected for r in packet.rows] == [False] * 2 + [True] * 21 + [None] * 5
        assert [r.id for r in packet.rows] == [key for _, _, key in rows]
        assert all(r.comment == data[f'desk-note-{r.id}'] for r in packet.rows)
        assert 'New source check.' in packet.rows[0].source_check
        assert book.draft_path.read_bytes() == before


def test_world_research_empty_duplicate_and_invalid_files_on_the_artifact_form(book):
    from spe_runtime.contracts import digest

    path = private_dir(book.runtime.state / "world-research") / "cycle.json"
    article = {"category": "Research papers", "title": "Repeat of a pinned fact", "date": "2026-11-28",
               "url": "https://example.org/v1", "claim": "version 1", "relevance": "Version check.",
               "limitation": "No usage measurement."}
    packet = {"cycle": "cycle", "scope": book.review_scope, "items": []}
    with serve(book) as client:
        before = client.get("").raise_for_status().text
        legacy_digest = digest([book.review_scope, "cycle", json.loads(book.draft_path.read_bytes()), []])
        assert f'name="research-digest" value="{legacy_digest}"' in before
        data = {"action": "advance", "draft": book.subject.sha256, "research-digest": legacy_digest,
                "keep-0": "no", "note-0": "Check date"}
        for articles in ([], [article]):
            path.write_text(json.dumps({**packet, "items": articles}))
            html = client.get("").raise_for_status().text
            assert html.count("No new article in this category") == 3 and 'name="desk-note-' not in html
            assert "Repeat of a pinned fact" not in html
            assert '<details><summary>Earlier Knowledge items' in html and "Check date" in html
            stale = client.post("submit", data=data)
            assert stale.status_code == 400 and "changed" in stale.text
        for changes in ({"scope": "c" * 64}, {"scope": None}, {"cycle": "different"},
                        {"items": [{**article, "category": "Unknown"}]}, {"items": [{**article, "date": "last week"}]},
                        {"items": [{**article, "url": "https://localhost/internal"}]},
                        {"items": [{**article, "url": "javascript:alert(1)"}]},
                        {"items": [{**article, "limitation": " "}]},
                        {"items": [{k: v for k, v in article.items() if k != "relevance"}]}):
            path.write_text(json.dumps({**packet, **changes}))
            for response in (client.get(""), client.post("submit", data=data)):
                assert response.status_code == 400 and "Reload Knowledge review" in response.text
        book.record.assert_not_awaited()
        book.submit.assert_not_awaited()


def test_share_one_form_comment_for_future_scouts_without_deciding_the_item(book):
    from spe_runtime.v2.claim_preview import Draft, DraftChoice, proposal_key
    from spe_runtime.v2.interfaces import ProposedFact
    from spe_runtime.v2.research_notebook import Notebook

    fact = ProposedFact(statement='Internal proposal wording', source='Internal source label')
    key = proposal_key('cycle', 'market_competitor', fact)
    (book.runtime.state / 'claim-review-desk-results.json').write_text(json.dumps({
        'cycle': 'cycle', 'desk_results': [{'desk': 'market_competitor', 'proposals': [fact.model_dump()],
        'coverage': {'scope': 'fixture', 'status': 'partial', 'missing': []}, 'fact_ids': []}]}))
    book.draft_path.write_text(Draft(scope=book.review_scope, cycle='cycle', choices={},
        desk_choices={key: DraftChoice(selected=False, comment='Existing private note')}).model_dump_json())
    original_draft = book.draft_path.read_bytes()
    notebook = Notebook(book.runtime.state, book.review_scope)
    name = f'desk-note-{key}'
    reason = 'For market research, look for measured customer use.'

    def share_action(html, field):
        match = re.search(rf'<button name="action" value="(share/\d+/{field})"', html)
        assert match, f'Missing explicit share button for {field}'
        return match[1]

    with serve(book) as client:
        html = client.get('').raise_for_status().text
        action = share_action(html, name)
        assert notebook.discovery_feedback('later') == notebook.model_context()['coaching'] == []
        data = {'action': action, 'draft': book.subject.sha256,
                'research-digest': re.search(r'name="research-digest" value="([0-9a-f]+)"', html)[1],
                'keep-0': 'pending', 'note-0': 'Private fact feedback', f'desk-{key}': 'no', name: reason}
        failed = client.post('submit', data={**data, name: ''})
        assert failed.status_code == 400 and 'Private fact feedback' in failed.text and 'value="no" selected' in failed.text
        assert client.post('submit', data={**data, 'action': 'share/0/note-99'}).status_code == 400
        assert notebook.read()['revision'] == 0
        book.submit.side_effect = ValueError('Fixture submission failed')
        failed = client.post('submit', data={**data, 'action': 'advance'})
        assert failed.status_code == 400 and reason in failed.text and 'value="no" selected' in failed.text
        assert notebook.read()['revision'] == 0
        book.submit.reset_mock(side_effect=True)

        shared = client.post('submit', data=data).raise_for_status().text
        assert 'Shared for future source selection' in shared and reason in shared
        assert 'Private fact feedback' in shared and 'value="no" selected' in shared
        assert 'Decision recorded' not in shared
        client.post('submit', data=data).raise_for_status()
        assert notebook.read()['revision'] == 1
        book.submit.assert_not_awaited()
        book.record.assert_not_awaited()
        [row] = notebook.discovery_feedback('later')
        assert notebook.model_context()['coaching'] == [row]
        assert row['text'] == reason and row['review_topic'] == 'Market competitor desk'
        assert all(secret not in json.dumps(row) for secret in
                   ('Private fact feedback', 'Existing private note', fact.statement, fact.source))

        # Withdrawing the saved update wins over a stale duplicate POST.
        notebook.save_source_update(1, update_id=row['id'], text=reason, share=False)
        failed = client.post('submit', data=data)
        assert failed.status_code == 400 and reason in failed.text
        assert notebook.discovery_feedback('later') == []
        # Every choice can remain pending when sharing a source fact's comment.
        current = client.get('').raise_for_status().text
        client.post('submit', data={**data, 'action': share_action(current, 'note-0'),
                                    f'desk-{key}': 'pending'}).raise_for_status()
        [source] = notebook.model_context()['coaching']
        assert source['text'] == 'Private fact feedback' and source['review_topic'] == 'Source fact'
        assert 'Decision recorded' in client.post('submit', data={**data, 'action': 'advance'}).raise_for_status().text
        assert notebook.discovery_feedback('later') == [source] and book.draft_path.read_bytes() == original_draft


def exercise_guest_gate(template, pending, monkeypatch, action="advance"):
    """Use the enrolled fixture signer from the owner device and a real waiting Temporal stage."""
    import sys
    from pathlib import Path
    from urllib.parse import urljoin

    from spe_runtime.v2 import guest_review, owner_review

    @contextmanager
    def running(server):
        with server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()

    signer = Path(json.loads(template.read_bytes())["review_signer"]["sign_with"][0])
    assert signer == template.parent.parent / "sign-review"
    monkeypatch.setattr(review_form, "LOCAL_SIGNER", signer)
    state = guest_review.state_for(template)
    with running(guest_review.make_server(template, 0)) as guest:
        port = guest.server_port
        url = guest_review.bookmark(state)
        with httpx.Client(trust_env=False, base_url=url, headers={"Origin": guest.origin}) as client:
            form = client.get("").raise_for_status().text
            route = re.search(r'action="([0-9a-f]{64}/submit)"', form)[1]
            data = {"action": action, "draft": pending["subject"]["sha256"]}
            if pending["binding"]["kind"] == "plan" and action == "advance":
                fields = re.findall(r'<select name="keep-(\d+)"', form)
                assert fields and "Only Yes items enter the plan" in form
                for n in fields:
                    data.update({f"keep-{n}": "yes", f"note-{n}": "Checked this fixture item."})
            assert client.post(route, data=data, headers={"Origin": "https://other.example"}).status_code == 403
            assert client.post("0" * 64 + "/submit", data=data).status_code == 409
            packet = client.post(route, data=data, headers={"Accept": "application/json"}).raise_for_status().json()
            assert packet["unsigned"]["receipt"]["continuation_id"] == pending["run"]
            unsigned = json.dumps(packet["unsigned"])
            assert client.post(route.replace("submit", "signed"), data={"envelope": unsigned}).status_code == 409

    with running(guest_review.make_server(template, port)) as guest, running(FormServer(None, 0, owner_review.OwnerHandler)) as mac:
        assert guest_review.bookmark(state) == url and guest.server_address[0] == "127.0.0.1"
        assert (state / "guest-review.url").stat().st_mode & 0o077 == 0
        mac.config, mac.confirmation = template, None
        mac.command = [sys.executable, "-m", "spe_runtime.v2.guest_review", "exchange", "--config", str(template)]
        with httpx.Client(trust_env=False, base_url=mac.origin + mac.prefix,
                          headers={"Origin": mac.origin}, timeout=30) as client:
            form = client.get("").raise_for_status().text
            resume = re.search(r'action="([0-9a-f]{64}/prepared)"', form)[1]
            assert "Confirm on your owner device" in client.post(resume).raise_for_status().text
            submit = re.search(r'action="([0-9a-f]{64}/submit)"', form)[1]
            confirm = client.post(submit, data=data).raise_for_status()
            assert "Confirm on your owner device" in confirm.text and pending["run"] in confirm.text
            assert pending["subject"]["sha256"] in confirm.text
            is_plan = pending["binding"]["kind"] == "plan"
            if is_plan and action == "advance":
                assert "Checked this fixture item." in confirm.text and "You selected" in confirm.text
            sign = urljoin(str(confirm.url), re.search(r'action="(\.\./confirm/[\w-]+)"', confirm.text)[1])
            assert client.post(sign, headers={"Origin": "https://other.example"}).status_code == 403
            accepted = client.post(sign).raise_for_status().text
            if is_plan:
                assert "Cycle complete" in accepted or "Final Plan review complete" in accepted
            else:
                assert "Decision recorded" in accepted
            assert client.post(sign).status_code == 409
