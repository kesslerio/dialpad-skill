"""CRM logger tests: every remote boundary is mocked."""
import json
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import crm_logger as crm
from team_calls import CallApiError

NOW = 1800000000
LINE = '+15612880743'
EXTERNAL = '+14155550111'


@pytest.fixture
def env(tmp_path, monkeypatch):
    env = {'DIALPAD_CRM_LOGGER_DB': str(tmp_path / 'crm.db'),
           'DIALPAD_CRM_LOGGER_ENABLED': 'true', 'DIALPAD_CRM_LOGGER_DRY_RUN': 'false',
           'DIALPAD_CRM_LOGGER_DRY_RUN_LOG': str(tmp_path / 'dry.jsonl')}
    person = {'id': {'record_id': 'person1'}, 'values': {'phone_numbers': [{'original_phone_number': EXTERNAL}]}}
    monkeypatch.setattr(crm.attio, 'find_people_by_phone', Mock(return_value=[person]))
    monkeypatch.setattr(crm.attio, 'get_record', Mock(return_value=person))
    monkeypatch.setattr(crm.attio, 'create_person_note', Mock(return_value='note1'))
    monkeypatch.setattr(crm.attio, 'find_person_note_id', Mock(return_value=None))
    monkeypatch.setattr(crm.attio, 'open_deal_for_person', Mock(return_value={'id': {'record_id': 'deal1'}, 'values': {'outreach_attempt_count': [{'value': 4}]}}))
    monkeypatch.setattr(crm.attio, 'update_deal_values', Mock(return_value={}))
    return env


def call(**overrides):
    return dict({'call_id': 'c1', 'state': 'hangup', 'direction': 'outbound',
                 'internal_number': LINE, 'external_number': EXTERNAL,
                 'date_ended': (NOW - 240) * 1000, 'talk_time': 192000, 'duration': 192431.5}, **overrides)


def client(data=None):
    obj = Mock()
    obj.get_call.return_value = data or call()
    obj.get_ai_recap.return_value = {'summary': {'content': 'Discussed demo'}}
    obj.get_transcript.return_value = {'lines': [{'type': 'transcript', 'name': 'Juan', 'content': 'Hello'}]}
    return obj


def sms(**overrides):
    return dict({'message_id': 's1', 'direction': 'outbound', 'from_number': LINE, 'to_number': EXTERNAL, 'text': 'hello', 'timestamp': NOW * 1000}, **overrides)


def row(env):
    with crm.connect(env) as db:
        return dict(db.execute('SELECT * FROM outbox').fetchone())


def test_call_replay_one_note_and_increment(env):
    for state in ['hangup', 'dispositions', 'recap_summary']:
        crm.enqueue('call', call(state=state, call_dispositions=['connected']), environ=env, now=NOW)
        crm.drain(environ=env, client=client(), now=NOW)
    assert crm.attio.create_person_note.call_count == 1
    assert crm.attio.update_deal_values.call_count == 1
    assert crm.attio.update_deal_values.call_args.args[1]['outreach_attempt_count'] == 5
    assert row(env)['status'] == 'done'
    body = crm.attio.create_person_note.call_args.args[1]
    assert 'Juan: Hello' in body and 'Discussed demo' in body


def test_sms_idempotency(env):
    for _ in range(3):
        crm.enqueue('sms', sms(), environ=env, now=NOW)
        crm.drain(environ=env, now=NOW)
    assert crm.attio.create_person_note.call_count == 1
    assert crm.attio.update_deal_values.call_count == 1
    assert 'call_outcome' not in crm.attio.update_deal_values.call_args.args[1]


def test_dry_run_no_attio_or_claims(env):
    env['DIALPAD_CRM_LOGGER_DRY_RUN'] = 'true'
    crm.enqueue('sms', sms(text='x' * 2000), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    intended = json.loads(Path(env['DIALPAD_CRM_LOGGER_DRY_RUN_LOG']).read_text())
    assert 'x' * 1000 in intended['body'] and 'x' * 1001 not in intended['body']
    crm.attio.find_people_by_phone.assert_not_called()
    crm.attio.create_person_note.assert_not_called()
    crm.attio.update_deal_values.assert_not_called()
    with crm.connect(env) as db:
        assert db.execute('SELECT COUNT(*) FROM crm_writes').fetchone()[0] == 0
    env['DIALPAD_CRM_LOGGER_DRY_RUN'] = 'false'
    crm.drain(environ=env, now=NOW + 121)
    assert crm.attio.create_person_note.call_count == 1


def test_disabled_no_fetch(env):
    env['DIALPAD_CRM_LOGGER_ENABLED'] = 'false'
    crm.enqueue('call', call(), environ=env, now=NOW)
    remote = client()
    assert crm.drain(environ=env, client=remote, now=NOW) == 0
    remote.get_call.assert_not_called()


@pytest.mark.parametrize('people,reason', [([], 'person_not_found'), ([{}, {}], 'ambiguous_phone'), ([{'id': {'record_id': 'x'}, 'values': {}}], 'phone_mismatch')])
def test_match_refusals(env, people, reason):
    crm.attio.find_people_by_phone.return_value = people
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert row(env)['reason'] == reason
    crm.attio.create_person_note.assert_not_called()


@pytest.mark.parametrize('change', [{'internal_number': '+14155550222'}, {'external_number': LINE}, {'is_internal': True}])
def test_scope(env, change):
    assert not crm.enqueue('call', call(**change), environ=env, now=NOW)
    crm.attio.create_person_note.assert_not_called()


@pytest.mark.parametrize('text,expected', [('bad number', 'Bad Number'), ('wrong number', 'Bad Number'), ('not interested', 'Not Interested'), ('callback tomorrow', 'Callback Scheduled'), ('busy', 'Busy'), ('no answer', 'No Answer'), ('voicemail left', 'Left Voicemail'), ('connected', 'Connected')])
def test_outcome_disposition_precedence(text, expected):
    assert crm.outcome({'call_dispositions': [text], 'talk_time': 90000}) == expected


@pytest.mark.parametrize('facts,expected', [({'talk_time': 31000}, 'Connected'), ({'date_connected': NOW, 'talk_time': 31}, None), ({'date_connected': NOW, 'talk_time': 30000}, None), ({'voicemail_left': True}, 'Left Voicemail'), ({'call_missed': True}, 'No Answer'), ({'date_connected': NOW, 'talk_time': 15000}, None), ({'date_connected': NOW, 'talk_time': 2706}, None)])
def test_outcome_facts(facts, expected):
    assert crm.outcome(facts) == expected


def test_pt_date(env):
    stamp = int(datetime.fromisoformat('2026-12-09T02:00:00+00:00').timestamp())
    crm.enqueue('sms', sms(timestamp=stamp * 1000), environ=env, now=stamp)
    crm.drain(environ=env, now=stamp)
    assert crm.attio.update_deal_values.call_args.args[1]['last_outreach_at'] == '2026-12-08'


@pytest.mark.parametrize('status', [404, 429])
def test_recap_retry_then_partial(env, status):
    crm.enqueue('call', call(), environ=env, now=NOW)
    remote = client()
    remote.get_ai_recap.side_effect = CallApiError('not_found', 'unavailable', status=status)
    crm.drain(environ=env, client=remote, now=NOW)
    assert row(env)['reason'] == 'enrichment_pending'
    crm.attio.create_person_note.assert_not_called()
    crm.drain(environ=env, client=remote, now=NOW + 1800)
    assert row(env)['status'] == 'partial'
    assert crm.attio.create_person_note.call_count == 1


def test_hangup_delay(env):
    crm.enqueue('call', call(date_ended=(NOW - 60) * 1000), environ=env, now=NOW)
    remote = client()
    crm.drain(environ=env, client=remote, now=NOW)
    remote.get_call.assert_not_called()


def test_db_unavailable(env, tmp_path):
    env['DIALPAD_CRM_LOGGER_DB'] = str(tmp_path)
    crm.drain(environ=env, client=client(), now=NOW)
    crm.attio.create_person_note.assert_not_called()


@pytest.mark.parametrize('text', ['call:dnc', 'DO NOT CALL', 'dnc', 'remove me', 'stop calling', "don't call"])
def test_dnc_disabled_local_scrub_source(env, text):
    from dial_list_scrub import load_logged_dnc
    env['DIALPAD_CRM_LOGGER_ENABLED'] = 'false'
    crm.enqueue('call', call(call_dispositions=[text]), environ=env, now=NOW)
    assert '4155550111' in load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB'])


def test_uncertain_note_never_retried(env):
    crm.attio.create_person_note.side_effect = TimeoutError()
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    crm.enqueue('sms', sms(), environ=env, now=NOW + 500)
    crm.drain(environ=env, now=NOW + 500)
    assert crm.attio.create_person_note.call_count == 1
    crm.attio.update_deal_values.assert_not_called()
    assert row(env)['status'] == 'error'


def test_logger_attio_timeout_defaults_to_20(env):
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert crm.attio.find_people_by_phone.call_args.kwargs['timeout'] == 20.0
    assert crm.attio.create_person_note.call_args.kwargs['timeout'] == 20.0
    assert crm.attio.open_deal_for_person.call_args.kwargs['timeout'] == 20.0
    assert crm.attio.update_deal_values.call_args.kwargs['timeout'] == 20.0


def test_logger_attio_timeout_env_override(env):
    env['DIALPAD_CRM_LOGGER_ATTIO_TIMEOUT_SECONDS'] = '17.5'
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert crm.attio.create_person_note.call_args.kwargs['timeout'] == 17.5
    assert crm.attio.update_deal_values.call_args.kwargs['timeout'] == 17.5


def test_note_network_timeout_reconciled_by_marker(env):
    crm.attio.create_person_note.side_effect = crm.attio.AttioError('network')
    crm.attio.find_person_note_id.return_value = 'note-existing'
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert crm.attio.create_person_note.call_count == 1
    crm.attio.find_person_note_id.assert_called_once()
    assert crm.attio.find_person_note_id.call_args.args[1] == 'Dialpad sms id: s1'
    assert crm.attio.find_person_note_id.call_args.kwargs['timeout'] == 20.0
    assert crm.attio.update_deal_values.call_count == 1
    assert row(env)['status'] == 'done'
    with crm.connect(env) as db:
        write = db.execute("SELECT * FROM crm_writes WHERE step='note'").fetchone()
    assert write['status'] == 'done'
    assert write['attio_note_id'] == 'note-existing'


def test_note_network_timeout_without_marker_stays_uncertain(env):
    crm.attio.create_person_note.side_effect = crm.attio.AttioError('network')
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    crm.drain(environ=env, now=NOW + 500)
    assert crm.attio.create_person_note.call_count == 1
    assert crm.attio.find_person_note_id.call_count == 1
    crm.attio.update_deal_values.assert_not_called()
    assert row(env)['status'] == 'error'
    assert row(env)['reason'] == 'write_uncertain'


def test_note_http_error_does_not_reconcile(env):
    crm.attio.create_person_note.side_effect = crm.attio.AttioError('http_500')
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    crm.attio.find_person_note_id.assert_not_called()
    assert row(env)['status'] == 'error'
    assert row(env)['reason'] == 'write_uncertain'


def test_write_uncertain_stderr_has_cause_without_phone(env, capsys):
    crm.attio.create_person_note.side_effect = crm.attio.AttioError('http_500')
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    err = capsys.readouterr().err
    assert 'kind=sms' in err
    assert 'provider_id=s1' in err
    assert 'AttioError:http_500' in err
    assert EXTERNAL not in err
    assert '4155550111' not in err
    assert 'hello' not in err


@pytest.mark.parametrize('state', sorted(crm.ENRICHMENT_STATES))
def test_new_webhook_states_no_alerts(env, monkeypatch, state):
    import webhook_server as server
    from test_webhook_call_store import _build_handler
    monkeypatch.setattr(server, 'WEBHOOK_SECRET', None)
    monkeypatch.setattr(server, 'record_stored_call', Mock())
    monkeypatch.setattr(server, 'ops_wake', Mock())
    monkeypatch.setattr(server, 'send_to_telegram', Mock())
    monkeypatch.setattr(server, 'resolve_missed_call_context', Mock())
    monkeypatch.setattr(server.crm_logger, 'enqueue', Mock())
    handler, status = _build_handler(call(state=state, direction='inbound', duration=0, call_missed=True))
    server.DialpadWebhookHandler.handle_call_webhook(handler)
    assert status['code'] == 200
    server.ops_wake.notify_call_event.assert_not_called()
    server.send_to_telegram.assert_not_called()
    server.resolve_missed_call_context.assert_not_called()
    server.crm_logger.enqueue.assert_called_once()


def test_dnc_really_drops_in_stream_a(env):
    from dial_list_scrub import DialListScrubber
    crm.enqueue('call', call(call_dispositions=['remove me']), environ=env, now=NOW)
    remote = Mock()
    remote.pages.return_value = []
    remote.request.return_value = {'dnc': False}
    scrub = DialListScrubber(remote, environ=env, sms_db=None, sms_source=lambda: set(), stop_source=lambda: set())
    result = scrub.preview([{'phone': EXTERNAL, 'attio_record_id': 'person1', 'first_name': 'A', 'last_name': 'B'}])
    assert result['kept'] == []
    assert result['dropped'] == {'logged_dnc': 1}


def test_sparse_and_out_of_order_events(env):
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.enqueue('call', {'call_id': 'c1', 'state': 'dispositions', 'timestamp': (NOW + 1) * 1000, 'call_dispositions': ['busy']}, environ=env, now=NOW + 1)
    crm.enqueue('call', call(state='ringing', timestamp=(NOW - 300) * 1000), environ=env, now=NOW + 2)
    stored = row(env)
    assert stored['last_event_state'] == 'dispositions'
    assert json.loads(stored['payload'])['call_dispositions'] == ['busy']
    assert stored['hangup_at'] == NOW - 240
    crm.drain(environ=env, client=client(), now=NOW + 2)
    assert crm.attio.update_deal_values.call_args.args[1]['call_outcome'] == 'Busy'


def test_late_dnc_after_done(env):
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    crm.enqueue('call', {'call_id': 'c1', 'state': 'dispositions', 'call_dispositions': ['DNC']}, environ=env, now=NOW + 50)
    crm.drain(environ=env, client=client(), now=NOW + 60)
    from dial_list_scrub import load_logged_dnc
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}
    assert crm.attio.create_person_note.call_count == 1


def test_recap_dnc_captured_even_before_note(env):
    crm.enqueue('call', call(), environ=env, now=NOW)
    remote = client()
    remote.get_ai_recap.return_value = {'disposition': {'content': 'do not call'}}
    crm.drain(environ=env, client=remote, now=NOW)
    from dial_list_scrub import load_logged_dnc
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}
    crm.attio.create_person_note.assert_not_called()


def test_campaign_prefers_record_id_and_captures_dnc(env, monkeypatch):
    import powerdialer_client
    env['DIALPAD_POWERDIALER_API_KEY'] = 'fake'
    remote = Mock()
    remote.pages.return_value = [{'last_call_id': 'c1', 'lead': {'external_id': 'person1'}, 'result_code': 'call:dnc'}]
    monkeypatch.setattr(powerdialer_client, 'PowerDialerClient', Mock(return_value=remote))
    crm.enqueue('call', call(campaign_id='camp1'), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    crm.attio.get_record.assert_called_once_with('people', 'person1', timeout=20.0)
    crm.attio.find_people_by_phone.assert_not_called()
    assert remote.pages.call_args.kwargs['query'] == {'filters': 'last_call_id=c1,campaign_id=camp1'}
    from dial_list_scrub import load_logged_dnc
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}


def test_campaign_failure_falls_back(env, monkeypatch):
    import powerdialer_client
    env['DIALPAD_POWERDIALER_API_KEY'] = 'fake'
    remote = Mock()
    remote.pages.side_effect = TimeoutError()
    monkeypatch.setattr(powerdialer_client, 'PowerDialerClient', Mock(return_value=remote))
    crm.enqueue('call', call(campaign_id='camp1'), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    crm.attio.find_people_by_phone.assert_called_once_with(EXTERNAL, limit=2, timeout=20.0)
    assert row(env)['status'] == 'done'


def test_note_only_when_no_open_deal(env):
    crm.attio.open_deal_for_person.return_value = None
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert crm.attio.create_person_note.call_count == 1
    crm.attio.update_deal_values.assert_not_called()
    assert row(env)['status'] == 'done'


def test_inbound_does_not_increment(env):
    crm.enqueue('sms', sms(direction='inbound', from_number=EXTERNAL, to_number=LINE), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert 'outreach_attempt_count' not in crm.attio.update_deal_values.call_args.args[1]


def test_deal_uncertain_never_double_applies(env):
    crm.attio.update_deal_values.side_effect = TimeoutError()
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    crm.enqueue('sms', sms(), environ=env, now=NOW + 1000)
    crm.drain(environ=env, now=NOW + 1000)
    assert crm.attio.create_person_note.call_count == 1
    assert crm.attio.update_deal_values.call_count == 1
    assert row(env)['reason'] == 'write_uncertain'


def test_deal_read_failure_retries_without_duplicate_note(env):
    crm.attio.open_deal_for_person.side_effect = [TimeoutError(), {'id': {'record_id': 'deal1'}}]
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert row(env)['status'] == 'pending'
    crm.drain(environ=env, now=NOW + 121)
    assert crm.attio.create_person_note.call_count == 1
    assert crm.attio.update_deal_values.call_count == 1
    assert row(env)['status'] == 'done'


def test_full_transcript_truncated_with_marker(env):
    remote = client()
    remote.get_transcript.return_value = {'transcript_text': 'z' * 21000}
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.drain(environ=env, client=remote, now=NOW)
    body = crm.attio.create_person_note.call_args.args[1]
    assert 'z' * 20000 + '\n[transcript truncated]' in body
    assert 'z' * 20001 not in body


def test_recap_rate_reservations(env):
    remote = client()
    for index in range(13):
        crm.enqueue('call', call(call_id=str(index)), environ=env, now=NOW)
    crm.drain(environ=env, client=remote, now=NOW)
    assert remote.get_ai_recap.call_count == 12


def test_backfill_preview_then_enqueue(env, tmp_path, capsys):
    import call_sqlite
    env['DIALPAD_CALLS_DB'] = str(tmp_path / 'calls.db')
    data = call(from_number=LINE, to_number=EXTERNAL, date_started=(NOW - 500) * 1000)
    call_sqlite.store_call(data, db_path=env['DIALPAD_CALLS_DB'])
    before = Path(env['DIALPAD_CALLS_DB']).read_bytes()
    assert crm.backfill('2020-01-01T00:00:00Z', environ=env) == 1
    assert 'would_enqueue' in capsys.readouterr().out
    with crm.connect(env) as db:
        assert db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 0
    assert crm.backfill('2020-01-01T00:00:00Z', dry_run=False, environ=env) == 1
    assert row(env)['hangup_at'] == NOW - 240
    assert Path(env['DIALPAD_CALLS_DB']).read_bytes() == before
    crm.drain(environ=env, client=client(), now=NOW + 1)
    assert crm.backfill('2020-01-01T00:00:00Z', dry_run=False, environ=env) == 0


def test_attio_adapter_preserves_legacy_clipping_and_full_note(monkeypatch):
    person = {'id': {'record_id': 'p1'}}
    request = Mock(return_value={'data': {'id': {'note_id': 'n1'}}})
    monkeypatch.setattr(crm.attio, '_request', request)
    text = 'a' * 200 + '\nSpeaker: hello'
    crm.attio.create_person_note(person, text)
    assert request.call_args.args[2]['data']['content'] == 'a' * 160
    crm.attio.create_person_note(person, text, full_content=True)
    assert request.call_args.args[2]['data']['content'] == text


def test_latest_open_deal_excludes_closed(monkeypatch):
    person = {'values': {'associated_deals': [{'target_record_id': i} for i in ['old', 'won', 'new', 'lost']]}}
    def request(method, path):
        key = path.split('/')[-1]
        return {'data': {'id': {'record_id': key}, 'updated_at': {'old': '2025', 'won': '2028', 'new': '2026', 'lost': '2029'}[key], 'values': {'stage': [{'status': {'title': {'won': 'Won', 'lost': 'Lost'}.get(key, 'Open')}}]}}}
    monkeypatch.setattr(crm.attio, '_request', request)
    assert crm.attio.open_deal_for_person(person)['id']['record_id'] == 'new'


def test_call_date_uses_call_time_not_late_recap_event(env):
    stamp = int(datetime.fromisoformat('2026-12-09T02:00:00+00:00').timestamp())
    crm.enqueue('call', call(date_started=stamp * 1000, timestamp=(stamp + 86400) * 1000, date_ended=(stamp + 100) * 1000), environ=env, now=stamp + 86400)
    crm.drain(environ=env, client=client(), now=stamp + 86400)
    assert crm.attio.update_deal_values.call_args.args[1]['last_outreach_at'] == '2026-12-08'


def test_queued_sms_rechecks_current_scope(env):
    crm.enqueue('sms', sms(), environ=env, now=NOW)
    env['DIALPAD_CRM_LOGGER_LINES'] = '+14155201316'
    crm.drain(environ=env, now=NOW)
    crm.attio.find_people_by_phone.assert_not_called()
    crm.attio.create_person_note.assert_not_called()
    assert row(env)['status'] == 'skipped'


def test_backfill_last_payload_is_enrichment(env, tmp_path):
    import call_sqlite
    env['DIALPAD_CALLS_DB'] = str(tmp_path / 'calls.db')
    call_sqlite.store_call(call(state='dispositions', call_dispositions=['busy'], from_number=LINE, to_number=EXTERNAL, date_started=(NOW - 500) * 1000), db_path=env['DIALPAD_CALLS_DB'])
    crm.backfill('2020-01-01T00:00:00Z', dry_run=False, environ=env)
    assert row(env)['hangup_at'] == NOW - 240
    crm.drain(environ=env, client=client(), now=NOW + 1)
    assert row(env)['status'] == 'done'


def test_concurrent_enqueue_merges_without_losing_hangup(env):
    from concurrent.futures import ThreadPoolExecutor
    # Both events carry identity, as a first webhook event can arrive on either thread.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(crm.enqueue, 'call', payload, environ=env, now=NOW)
                   for payload in [call(), call(state='dispositions', call_dispositions=['busy'])]]
        assert all(future.result() for future in futures)
    stored = row(env)
    assert stored['hangup_at'] == NOW - 240
    assert json.loads(stored['payload'])['call_dispositions'] == ['busy']


@pytest.mark.parametrize('line', crm.DEFAULT_LINES.split(','))
def test_each_owner_line_is_logged(env, line):
    assert crm.enqueue('sms', sms(from_number=line), environ=env, now=NOW)
    crm.drain(environ=env, now=NOW)
    assert crm.attio.create_person_note.call_count == 1


def test_rate_reservation_uses_request_time_after_slow_call_fetch(env, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(crm.time, 'time', lambda: clock[0])
    crm.enqueue('call', call(), environ=env)
    remote = client()
    def slow_fetch(_):
        clock[0] += 70
        return call()
    remote.get_call.side_effect = slow_fetch
    crm.drain(environ=env, client=remote)
    with crm.connect(env) as db:
        assert db.execute('SELECT requested_at FROM recap_requests').fetchone()[0] == NOW + 70


@pytest.mark.parametrize('people,reason', [([], 'person_not_found'), ([{}, {}], 'ambiguous_phone')])
def test_campaign_wrong_phone_falls_back_without_writing(env, monkeypatch, people, reason):
    monkeypatch.setattr(crm, 'campaign_match', lambda *a: ('wrong', None))
    crm.attio.get_record.return_value = {'id': {'record_id': 'wrong'}, 'values': {'phone_numbers': [{'phone_number': '+19999999999'}]}}
    crm.attio.find_people_by_phone.return_value = people
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    crm.attio.find_people_by_phone.assert_called_once_with(EXTERNAL, limit=2, timeout=20.0)
    crm.attio.create_person_note.assert_not_called()
    assert row(env)['reason'] == reason


@pytest.mark.parametrize('known_number', [False, True])
def test_sparse_first_dnc_waits_for_identity(env, known_number):
    from dial_list_scrub import load_logged_dnc
    sparse = {'call_id': 'c1', 'state': 'dispositions', 'call_dispositions': ['call:dnc']}
    if known_number:
        sparse['external_number'] = EXTERNAL
    assert crm.enqueue('call', sparse, environ=env, now=NOW)
    assert row(env)['status'] == 'pending'
    assert row(env)['next_attempt_at'] is None
    remote = client()
    crm.drain(environ=env, client=remote, now=NOW)
    remote.get_call.assert_not_called()
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == ({'4155550111'} if known_number else set())
    assert crm.enqueue('call', call(), environ=env, now=NOW + 2)
    assert json.loads(row(env)['payload'])['call_dispositions'] == ['call:dnc']
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}
    crm.drain(environ=env, client=remote, now=NOW + 2)
    assert row(env)['status'] == 'done'


def test_sparse_identity_out_of_scope_and_expiration(env):
    crm.enqueue('call', {'call_id': 'c1', 'state': 'recap_unknown'}, environ=env, now=NOW)
    crm.enqueue('call', call(internal_number='+14155550222'), environ=env, now=NOW + 1)
    assert row(env)['status'] == 'skipped'
    crm.enqueue('call', {'call_id': 'orphan', 'state': 'dispositions'}, environ=env, now=NOW)
    crm.enqueue('call', {'call_id': 'new', 'state': 'dispositions'}, environ=env, now=NOW + 86401)
    with crm.connect(env) as db:
        assert not db.execute("SELECT 1 FROM outbox WHERE provider_id='orphan'").fetchone()
        assert db.execute("SELECT 1 FROM outbox WHERE provider_id='c1'").fetchone()


@pytest.mark.parametrize('state', '''calling ringing connected merged hold voicemail missed voicemail_uploaded queued eavesdrop monitor barge hangup admin parked takeover transcription call_transcription recording dispositions csat pcsat recap_summary recap_outcome recap_purposes recap_action_items ai_playbook recap_unknown'''.split())
def test_all_call_states_alert_boundary(env, monkeypatch, state):
    import webhook_server as server
    from test_webhook_call_store import _build_handler
    monkeypatch.setattr(server, 'WEBHOOK_SECRET', None)
    monkeypatch.setattr(server, 'record_stored_call', Mock())
    monkeypatch.setattr(server, 'ops_wake', Mock())
    monkeypatch.setattr(server.crm_logger, 'enqueue', Mock())
    monkeypatch.setattr(server, 'resolve_missed_call_context', Mock(return_value={
        'from_number': EXTERNAL, 'to_number': LINE, 'event_ts_ms': NOW * 1000,
        'line_display': 'Juan', 'caller_resolution_path': 'payload', 'line_resolution_path': 'payload'}))
    monkeypatch.setattr(server, 'claim_missed_call_notification', Mock(return_value={'duplicate': True, 'status': 'test'}))
    handler, status = _build_handler(call(state=state, direction='inbound', duration=0, call_missed=True))
    server.DialpadWebhookHandler.handle_call_webhook(handler)
    legacy = state in {'calling', 'ringing', 'connected', 'merged', 'hold', 'missed', 'voicemail_uploaded', 'queued', 'eavesdrop', 'monitor', 'barge', 'hangup', 'admin', 'parked', 'takeover'}
    assert status['code'] == 200
    assert server.ops_wake.notify_call_event.call_count == int(legacy)
    assert server.resolve_missed_call_context.call_count == int(legacy)


def test_init_idempotent_without_network(env, monkeypatch):
    monkeypatch.setattr(crm.os, 'environ', env)
    monkeypatch.setattr(sys, 'argv', ['crm_logger.py', 'init'])
    crm.main()
    crm.main()
    with crm.connect(env) as db:
        assert db.execute('SELECT COUNT(*) FROM dnc_events').fetchone()[0] == 0
    crm.attio.get_record.assert_not_called()


def test_sparse_inbound_external_only_is_not_prematurely_skipped(env):
    assert crm.enqueue('call', {'call_id': 'c1', 'state': 'dispositions',
        'direction': 'inbound', 'from_number': EXTERNAL, 'disposition': 'call:dnc'}, environ=env, now=NOW)
    assert row(env)['status'] == 'pending'
    assert row(env)['next_attempt_at'] is None
    crm.enqueue('call', call(direction='inbound'), environ=env, now=NOW + 1)
    assert row(env)['status'] == 'pending'
    assert row(env)['next_attempt_at'] == NOW + 1


def test_campaign_wrong_phone_uses_exact_phone_person(env, monkeypatch):
    monkeypatch.setattr(crm, 'campaign_match', lambda *a: ('wrong', None))
    crm.attio.get_record.return_value = {'id': {'record_id': 'wrong'}, 'values': {}}
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    person = crm.attio.create_person_note.call_args.args[0]
    assert person['id']['record_id'] == 'person1'
    assert row(env)['status'] == 'done'


def test_expired_sparse_dnc_merges_identity_before_cleanup(env):
    from dial_list_scrub import load_logged_dnc
    crm.enqueue('call', {'call_id': 'c1', 'state': 'dispositions',
                        'call_dispositions': ['call:dnc']}, environ=env, now=NOW)
    crm.enqueue('call', call(), environ=env, now=NOW + 86401)
    assert json.loads(row(env)['payload'])['call_dispositions'] == ['call:dnc']
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}


@pytest.mark.parametrize('known_number', [False, True])
def test_orphan_dnc_cleanup_preserves_evidence(env, known_number):
    from dial_list_scrub import load_logged_dnc
    sparse = {'call_id': 'c1', 'state': 'dispositions', 'call_dispositions': ['call:dnc']}
    if known_number:
        sparse['external_number'] = EXTERNAL
    crm.enqueue('call', sparse, environ=env, now=NOW)
    # Simulate evidence that has not yet reached the durable DNC table.
    with crm.connect(env) as db:
        db.execute('DELETE FROM dnc_events')
    crm.enqueue('call', {'call_id': 'new', 'state': 'dispositions'}, environ=env, now=NOW + 86401)
    with crm.connect(env) as db:
        retained = db.execute("SELECT 1 FROM outbox WHERE provider_id='c1'").fetchone()
    assert bool(retained) == (not known_number)
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == ({'4155550111'} if known_number else set())
    crm.enqueue('call', {'call_id': 'later', 'state': 'dispositions'}, environ=env, now=NOW + 7 * 86400 + 1)
    with crm.connect(env) as db:
        retained = db.execute("SELECT * FROM outbox WHERE provider_id='c1'").fetchone()
        assert bool(retained) == (not known_number)
        if retained:
            assert retained['status'] == 'pending'
            assert retained['next_attempt_at'] is None
    if not known_number:
        crm.enqueue('call', call(), environ=env, now=NOW + 7 * 86400 + 2)
        assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}


def test_old_non_dnc_enrichment_retains_late_dnc_until_identity(env):
    from dial_list_scrub import load_logged_dnc
    crm.enqueue('call', {'call_id': 'c1', 'state': 'recap_unknown'}, environ=env, now=NOW)
    later = NOW + 8 * 86400
    crm.enqueue('call', {'call_id': 'c1', 'state': 'dispositions',
                        'call_dispositions': ['call:dnc']}, environ=env, now=later)
    crm.enqueue('call', {'call_id': 'unrelated', 'state': 'dispositions'}, environ=env, now=later + 1)
    with crm.connect(env) as db:
        retained = db.execute("SELECT * FROM outbox WHERE provider_id='c1'").fetchone()
        assert retained is not None
        assert retained['first_seen_at'] == NOW
        assert retained['status'] == 'pending'
        assert retained['next_attempt_at'] is None
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == set()
    crm.enqueue('call', call(), environ=env, now=later + 2)
    assert load_logged_dnc(env['DIALPAD_CRM_LOGGER_DB']) == {'4155550111'}


@pytest.mark.parametrize('ms,expected', [(None, '0m 00s'), (0, '0m 00s'), (2706.35, '0m 03s'), (112935.215, '1m 53s'), (1632199.222, '27m 12s'), (3725000, '1h 02m 05s'), ('bad', '0m 00s')])
def test_human_duration_from_dialpad_ms(ms, expected):
    assert crm.human_duration(crm.ms_to_seconds(ms)) == expected


def test_call_note_duration_is_human_seconds_not_ms(env):
    crm.enqueue('call', call(), environ=env, now=NOW)
    crm.drain(environ=env, client=client(), now=NOW)
    args = crm.attio.create_person_note.call_args
    assert '3m 12s' in args.kwargs['title'] and 'Connected' in args.kwargs['title']
    assert 'Duration: 3m 12s\n' in args.args[1]
    assert '192431' not in args.args[1]


def test_short_ms_call_is_not_connected(env):
    short = call(talk_time=2706, duration=2706.35, date_connected=(NOW - 250) * 1000)
    crm.enqueue('call', short, environ=env, now=NOW)
    crm.drain(environ=env, client=client(short), now=NOW)
    title = crm.attio.create_person_note.call_args.kwargs['title']
    assert 'Connected' not in title and '0m 03s' in title
