"""Fail-closed scrub sources and caller-bound upload receipts."""
import json
import sqlite3

import pytest

from test_team_mcp_powerdialer import workflow, call, preview, PHONE
from dial_list_scrub import load_logged_dnc, load_stop_history, normalize_phone
import team_mcp_server as mcp


def row(phone=PHONE, **kwargs):
    return dict({'attio_record_id': 'attio1', 'first_name': 'A', 'last_name': 'B', 'phone': phone}, **kwargs)


def fail(*args):
    raise TimeoutError('fake source unavailable')


@pytest.mark.parametrize('phone,reason', [(None, 'no_phone'), ('abc', 'invalid_phone'),
                                         ('+442071234567', 'non_nanp'), ('+12425550123', 'non_nanp'),
                                         ('+14151550123', 'invalid_phone')])
def test_phone_drop_reasons(workflow, phone, reason):
    result = call(workflow, 'pd_preview_list', {'rows': [row(phone)]})
    assert result['kept'] == [] and result['dropped'] == {reason: 1}


def test_duplicate_and_normalization(workflow):
    result = call(workflow, 'pd_preview_list', {'rows': [row('(415) 555-0123'), row(PHONE)]})
    assert len(result['kept']) == 1 and result['dropped'] == {'duplicate_phone': 1}
    assert result['kept'][0]['phone_e164'] == '***0123'
    assert PHONE not in json.dumps(result)


@pytest.mark.parametrize('mode', ['table', 'individual', 'revoked'])
def test_dialer_dnc(workflow, mode):
    if mode == 'table':
        workflow[1].statuses['GET', '/phone'] = (200, json.dumps([{'e164': PHONE, 'dnc': True}]).encode())
    else:
        record = {'dnc': mode == 'individual', 'consent': 'revoked' if mode == 'revoked' else 'implied'}
        workflow[1].statuses['GET', '/phone/' + PHONE] = (200, json.dumps(record).encode())
    assert call(workflow, 'pd_preview_list', {'rows': [row()]})['dropped'] == {'dialer_dnc': 1}
    if mode == 'table':
        assert not any(x[1] == '/phone/' + PHONE for x in workflow[1].calls)


@pytest.mark.parametrize('status', [403, 429, 500])
def test_whole_preview_dnc_unavailable(workflow, status):
    workflow[1].statuses['GET', '/phone'] = (status, b'{}')
    with pytest.raises(mcp.ToolError) as error:
        preview(workflow)
    assert error.value.code == 'dnc_source_unavailable'
    assert not workflow[0].powerdialer.scrubs


def test_whole_preview_missing_key(workflow):
    workflow[0].environ.pop('DIALPAD_POWERDIALER_API_KEY')
    with pytest.raises(mcp.ToolError) as error:
        preview(workflow)
    assert error.value.code == 'dnc_source_unavailable'


@pytest.mark.parametrize('status,body', [(403, b'{}'), (429, b'{}'), (500, b'{}'), (200, b'{}'), (200, b'[]')])
def test_individual_lookup_fail_closed(workflow, status, body):
    workflow[1].statuses['GET', '/phone/' + PHONE] = (status, body)
    assert preview(workflow)['dropped'] == {'dnc_check_failed': 1}


@pytest.mark.parametrize('source,reason', [('sms_source', 'sms_opt_out'), ('stop_source', 'stop_history'), ('logged_source', 'logged_dnc')])
def test_source_drops(workflow, source, reason):
    scrubber = workflow[0].powerdialer.scrubber
    if source == 'logged_source':
        workflow[0].environ['DIALPAD_CRM_LOGGER_DB'] = '/fake-db'
        setattr(scrubber, source, lambda _: {'4155550123'})
    else:
        setattr(scrubber, source, lambda: {'4155550123'})
    assert preview(workflow)['dropped'] == {reason: 1}


@pytest.mark.parametrize('source', ['sms_source', 'stop_source', 'logged_source'])
def test_source_fail_closed(workflow, source):
    if source == 'logged_source':
        workflow[0].environ['DIALPAD_CRM_LOGGER_DB'] = '/fake-db'
    setattr(workflow[0].powerdialer.scrubber, source, fail)
    assert preview(workflow)['dropped'] == {'dnc_check_failed': 1}


@pytest.mark.parametrize('fields,reason', [({'ac_status': 'unsubscribed'}, 'ac_unsubscribed'), ({'ac_status': 'bounced'}, 'ac_bounced'),
                                          ({'attio_stage': 'Not interested'}, 'attio_stage'), ({'attio_stage': 'Ignore'}, 'attio_stage'),
                                          ({'attio_stage': 'Not now'}, 'attio_stage')])
def test_crm_drop_reasons(workflow, fields, reason):
    assert call(workflow, 'pd_preview_list', {'rows': [row(**fields)]})['dropped'] == {reason: 1}


def test_source_order(workflow):
    workflow[0].powerdialer.scrubber.sms_source = fail
    result = call(workflow, 'pd_preview_list', {'rows': [row(None), row(ac_status='unsubscribed')]})
    assert result['dropped'] == {'no_phone': 1, 'dnc_check_failed': 1}


@pytest.mark.parametrize('case', ['missing', 'expired', 'other_caller', 'not_kept'])
def test_upload_requires_current_scrub(workflow, case):
    result = preview(workflow)
    args = {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept']}
    caller = 'team-juan'
    if case == 'missing':
        del args['scrub_id']
    elif case == 'expired':
        workflow[2][0] += 1800
    elif case == 'other_caller':
        caller = 'team-other'
    else:
        args['leads'] = [{'first_name': 'A', 'last_name': 'B', 'phone_e164': '+14155550124', 'external_id': 'attio'}]
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_add_leads', args, caller)
    assert not any(x[0] in ('POST', 'PATCH') for x in workflow[1].calls)


def test_max_rows(workflow):
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_preview_list', {'rows': [row()] * 501})
    assert not workflow[1].calls


def test_stop_history_uses_existing_detector_readonly(tmp_path):
    path = tmp_path / 'sms.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE messages(contact_number TEXT, text TEXT, direction TEXT)')
        conn.executemany('INSERT INTO messages VALUES(?,?,?)', [
            (PHONE, 'STOP', 'inbound'), ('+14155550124', "Don't call me", 'inbound'),
            ('+14155550125', 'Reply STOP to unsubscribe', 'outbound'),
            ('+14155550126', 'Reply STOP to unsubscribe', 'inbound'),
        ])
    original = path.read_bytes()
    assert load_stop_history(path) == {'4155550123', '4155550124'}
    assert path.read_bytes() == original
    with pytest.raises(sqlite3.OperationalError):
        load_stop_history(tmp_path / 'missing.db')
    assert not (tmp_path / 'missing.db').exists()


def test_logged_dnc_readonly(tmp_path):
    path = tmp_path / 'logger.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE dnc_events(e164 TEXT PRIMARY KEY, source TEXT, call_id TEXT, seen_at TEXT)')
        conn.execute('INSERT INTO dnc_events VALUES(?,?,?,?)', (PHONE, 'call', '1', 'now'))
    original = path.read_bytes()
    assert load_logged_dnc(path) == {'4155550123'}
    assert path.read_bytes() == original
    with pytest.raises(sqlite3.OperationalError):
        load_logged_dnc(tmp_path / 'missing.db')


def test_paged_dnc_loaded_once(workflow):
    client = workflow[0].powerdialer.client
    seen = []
    base = client.transport
    def transport(method, url, headers, body, timeout):
        from urllib.parse import urlsplit, parse_qs
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.path.endswith('/phone'):
            seen.append(query)
            if 'cursor' not in query:
                return 200, json.dumps({'items': [{'e164': PHONE}], 'cursor': 'page2'}).encode()
            return 200, b'{"items": [], "cursor": null}'
        return base(method, url, headers, body, timeout)
    client.transport = transport
    result = call(workflow, 'pd_preview_list', {'rows': [row(), row('+14155550124')]})
    assert result['dropped'] == {'dialer_dnc': 1}
    assert len(result['kept']) == 1
    assert len(seen) == 2 and seen[0]['filters'] == ['dnc=True'] and seen[1]['cursor'] == ['page2']
    assert all('count' not in query for query in seen)


def test_sms_optout_uses_existing_key_and_paging(workflow, monkeypatch):
    import io
    import send_gate
    env = workflow[0].environ
    env.update(DIALPAD_API_KEY='fake-existing', DIALPAD_COMPANY_ID='5830363354759168')
    requests = []
    def opener(request, timeout):
        requests.append(request)
        assert request.get_header('Authorization') == 'Bearer fake-existing'
        if len(requests) == 1:
            return io.BytesIO(b'{"items": [], "cursor": "next"}')
        return io.BytesIO(json.dumps({'items': [{'external_endpoint': PHONE, 'opt_out_state': 'opted_out'}]}).encode())
    original = send_gate.fetch_company_opt_outs
    monkeypatch.setattr(send_gate, 'fetch_company_opt_outs', lambda **kwargs: original(**kwargs, opener=opener))
    scrubber = workflow[0].powerdialer.scrubber
    scrubber.sms_source = scrubber._sms_opt_outs
    assert preview(workflow)['dropped'] == {'sms_opt_out': 1}
    assert len(requests) == 2
    assert 'cursor=next' in requests[-1].full_url
    assert '/company/5830363354759168/smsoptout?' in requests[0].full_url


@pytest.mark.parametrize('source', ['sms', 'stop', 'logger'])
def test_unconfigured_or_unreadable_real_sources_fail_closed(workflow, source):
    scrubber = workflow[0].powerdialer.scrubber
    if source == 'sms':
        scrubber.sms_source = scrubber._sms_opt_outs
    elif source == 'stop':
        scrubber.stop_source = lambda: load_stop_history(workflow[0].db_path)
    else:
        workflow[0].environ['DIALPAD_CRM_LOGGER_DB'] = str(workflow[0].db_path)
    assert preview(workflow)['dropped'] == {'dnc_check_failed': 1}


def local_databases(workflow):
    path = workflow[0].db_path
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE messages(contact_number TEXT, text TEXT, direction TEXT)')
    approval_path = path.with_name('approval.db')
    with sqlite3.connect(approval_path) as conn:
        conn.execute('CREATE TABLE sms_approval_opt_outs(customer_number_normalized TEXT PRIMARY KEY)')
    workflow[0].environ['DIALPAD_SMS_APPROVAL_DB'] = str(approval_path)
    workflow[0].environ['DIALPAD_SMS_APPROVAL_EMERGENCY_PATH'] = str(path.with_name('emergency.jsonl'))
    scrubber = workflow[0].powerdialer.scrubber
    scrubber.stop_source = scrubber._stop_history
    return approval_path


def test_callback_optout_without_inbound_stop(workflow):
    path = local_databases(workflow)
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO sms_approval_opt_outs VALUES(?)', ('4155550123',))
    before = path.read_bytes()
    assert preview(workflow)['dropped'] == {'stop_history': 1}
    assert path.read_bytes() == before


@pytest.mark.parametrize('value,expected', [('{"customer_number_normalized":"4155550123"}\n', 'stop_history'),
                                           ('malformed\n', 'dnc_check_failed')])
def test_emergency_optouts(workflow, value, expected):
    from pathlib import Path
    local_databases(workflow)
    Path(workflow[0].environ['DIALPAD_SMS_APPROVAL_EMERGENCY_PATH']).write_text(value)
    assert preview(workflow)['dropped'] == {expected: 1}


def test_missing_approval_optout_db_fail_closed(workflow):
    path = local_databases(workflow)
    path.unlink()
    assert preview(workflow)['dropped'] == {'dnc_check_failed': 1}
    assert not path.exists()


@pytest.mark.parametrize('mode', ['missing', 'no_table', 'corrupt', 'initialized'])
def test_unset_logger_db_uses_shared_default_fail_closed(workflow, monkeypatch, tmp_path, mode):
    import crm_logger
    path = tmp_path / 'default.db'
    monkeypatch.setattr(crm_logger, 'DEFAULT_DB', str(path))
    workflow[0].environ.pop('DIALPAD_CRM_LOGGER_DB')
    if mode == 'initialized':
        crm_logger.connect({}).close()
    elif mode == 'no_table':
        sqlite3.connect(path).close()
    elif mode == 'corrupt':
        path.write_text('not sqlite')
    result = preview(workflow)
    assert result['dropped'] == ({} if mode == 'initialized' else {'dnc_check_failed': 1})
    assert len(result['kept']) == int(mode == 'initialized')


def test_dnc_bare_arrays_page_past_100(workflow):
    from urllib.parse import urlsplit, parse_qs
    client = workflow[0].powerdialer.client
    base = client.transport
    offsets = []
    def transport(method, url, *args):
        parts = urlsplit(url)
        if parts.path.endswith('/phone'):
            query = parse_qs(parts.query)
            assert query['limit'] == ['100']
            offset = int(query['offset'][0])
            offsets.append(offset)
            items = [{'e164': '+1415555%04d' % n} for n in range(100)] if offset == 0 else [{'e164': PHONE}]
            return 200, json.dumps(items).encode()
        return base(method, url, *args)
    client.transport = transport
    assert preview(workflow)['dropped'] == {'dialer_dnc': 1}
    assert offsets == [0, 100]


@pytest.mark.parametrize('response', [{'data': []}, {'items': [], 'next': 'page2'}, {'items': [], 'cursor': True}, {'items': [], 'cursor': 'repeat'}])
def test_list_unexpected_shapes_and_unfollowable_hints_fail_closed(workflow, response):
    workflow[1].statuses['GET', '/phone'] = (200, json.dumps(response).encode())
    with pytest.raises(mcp.ToolError) as error:
        preview(workflow)
    assert error.value.code == 'dnc_source_unavailable'
    assert not workflow[0].powerdialer.scrubs


def test_full_envelope_without_cursor_continues_by_offset():
    from powerdialer_client import PowerDialerClient
    from unittest.mock import Mock
    client = PowerDialerClient(environ={})
    client.request = Mock(side_effect=[{'items': [{'id': n} for n in range(100)]}, {'items': [{'id': 100}]}])
    assert len(list(client.pages('/phone', query={'limit': 100}))) == 101
    assert client.request.call_args.kwargs['query']['offset'] == 100


@pytest.mark.parametrize('cursor', [None, ''])
def test_full_cursor_page_with_terminal_cursor_stops(cursor):
    from unittest.mock import Mock
    from powerdialer_client import PowerDialerClient
    client = PowerDialerClient(environ={})
    client.request = Mock(side_effect=[{'items': [{'id': n} for n in range(100)], 'cursor': cursor},
                                       AssertionError('terminal cursor must not request offset page')])
    assert len(list(client.pages('/phone', query={'limit': 100, 'offset': 0}))) == 100
    assert client.request.call_count == 1


def test_invalid_dnc_pagination_refuses_preview_without_receipt(workflow):
    from unittest.mock import Mock
    from team_calls import CallApiError
    workflow[0].powerdialer.client.pages = Mock(side_effect=CallApiError(
        'invalid_pagination', 'Power Dialer pagination incomplete'))
    with pytest.raises(mcp.ToolError) as error:
        preview(workflow)
    assert error.value.code == 'dnc_source_unavailable'
    assert not workflow[0].powerdialer.scrubs
