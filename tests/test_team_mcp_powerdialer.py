"""Power Dialer tools exercise injectable transports, never a live API."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from powerdialer_client import PowerDialerClient
from team_calls import CallApiError
import team_mcp_server as mcp


def test_scope_error_and_missing_key():
    with pytest.raises(CallApiError, match='not set') as error:
        PowerDialerClient(environ={}).request('GET', '/campaign')
    assert error.value.reason == 'not_configured'
    client = PowerDialerClient(environ={'DIALPAD_POWERDIALER_API_KEY': 'fake'}, transport=lambda *a: (403, b'{"error":"powerdialer_scope_required"}'))
    with pytest.raises(CallApiError, match='lacks the Power Dialer scope') as error:
        client.request('GET', '/campaign')
    assert error.value.reason == 'not_permitted'


def test_tool_registered():
    assert 'pd_launch_campaign' in mcp.TOOL_HANDLERS


@pytest.mark.parametrize('method,path,body', [('DELETE', '/campaign/a', None), ('PATCH', '/campaign/a', {'action': 'reset'}), ('PATCH', '/phone/+14155550123', {'dnc': False}), ('GET', '/globalsettings', None)])
def test_allowlist(method, path, body):
    with pytest.raises(ValueError):
        PowerDialerClient(environ={}).request(method, path, body=body)

from datetime import datetime, timezone
from team_powerdialer import PowerDialerTools

PHONE = '+14155550123'
CALLER_ID = '+15612880743'
SCOPE = {'call_centers': ['4720379212242944'], 'caller_ids': [CALLER_ID]}


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.campaign = {'id': 'c1', 'group_id': 4720379212242944, 'caller_id': CALLER_ID,
                         'lead_list_id': 'l1', 'state': 'pending', 'date_scheduled_end': 123}
        self.count = 2
        self.existing = []
        self.statuses = {}

    def __call__(self, method, url, headers, body, timeout):
        from urllib.parse import urlsplit
        path = urlsplit(url).path.split('/powerdialer')[1]
        data = json.loads(body) if body else None
        self.calls.append((method, path, data))
        if (method, path) in self.statuses:
            return self.statuses[method, path]
        if method == 'GET' and path == '/campaign':
            result = [self.campaign, dict(self.campaign, id='hidden', group_id=99)]
        elif method == 'GET' and path.startswith('/campaign/'):
            result = dict(self.campaign)
        elif method == 'GET' and path == '/list/l1':
            result = {'num_rows': self.count}
        elif path == '/lead' and method == 'GET':
            result = self.existing
        elif path == '/lead':
            result = {'id': 'lead' + str(len(self.calls))}
        elif path == '/phone':
            result = []
        elif path.startswith('/phone/'):
            return 404, b'{"error":"not_found"}'
        elif path.startswith('/campaign'):
            result = dict(self.campaign)
        else:
            result = {}
        return 200, json.dumps(result).encode()


@pytest.fixture
def workflow(tmp_path):
    clock = [1800000000.0]
    config = {'powerdialer': {'callers': {'team-juan': SCOPE, 'team-other': SCOPE}}}
    server = SimpleNamespace(environ={'DIALPAD_POWERDIALER_API_KEY': 'fake-pd',
                                     'DIALPAD_POWERDIALER_CONFIRM_SECRET': 'fake-secret'},
                             db_path=tmp_path / 'sms.db', mcp_config=lambda: config)
    import crm_logger
    server.environ['DIALPAD_CRM_LOGGER_DB'] = str(tmp_path / 'crm.db')
    crm_logger.connect(server.environ).close()
    transport = FakeTransport()
    client = PowerDialerClient(environ=server.environ, transport=transport)
    service = PowerDialerTools(server, client=client, now=lambda: clock[0], sleep=lambda _: None)
    service.scrubber.sms_source = lambda: set()
    service.scrubber.stop_source = lambda: set()
    server.powerdialer = service
    return server, transport, clock, config


def call(workflow, name, args=None, caller='team-juan'):
    return mcp.TOOL_HANDLERS[name](workflow[0], caller, args or {})


def preview(workflow):
    return call(workflow, 'pd_preview_list', {'rows': [{'attio_record_id': 'attio1', 'first_name': 'A', 'last_name': 'B', 'phone': PHONE}]})


def token(workflow, caller='team-juan'):
    return call(workflow, 'pd_get_campaign', {'campaign_id': 'c1'}, caller)['launch_confirmation']


@pytest.mark.parametrize('name,args', [
    ('pd_list_campaigns', {}), ('pd_create_campaign', {}), ('pd_get_campaign', {}),
    ('pd_add_leads', {}), ('pd_preview_list', {}), ('pd_launch_campaign', {}),
    ('pd_pause_campaign', {}), ('pd_stop_campaign', {}),
])
def test_no_caller_block_refused_before_transport(workflow, name, args):
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, name, args, 'team-no-scope')
    assert error.value.code == 'not_permitted'
    assert workflow[1].calls == []


@pytest.mark.parametrize('field,value', [('group_id', 99), ('caller_id', '+14155550999')])
@pytest.mark.parametrize('name', ['pd_get_campaign', 'pd_add_leads', 'pd_launch_campaign', 'pd_pause_campaign', 'pd_stop_campaign'])
def test_wrong_scope_refused(workflow, field, value, name):
    preview_result = preview(workflow)
    workflow[1].campaign[field] = value
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, name, {'campaign_id': 'c1', **({'scrub_id': preview_result['scrub_id'], 'leads': []} if name == 'pd_add_leads' else {}),
                              **({'confirmation': 'fake'} if name == 'pd_launch_campaign' else {})})
    assert error.value.code == 'not_permitted'
    assert not any(method in ('POST', 'PATCH') for method, _, _ in workflow[1].calls)


def create_args(workflow, days=1):
    return {'name': 'Test', 'call_center_id': SCOPE['call_centers'][0], 'caller_id': CALLER_ID,
            'end_date': datetime.fromtimestamp(workflow[2][0] + days * 86400, timezone.utc).isoformat()}


def test_create_guardrails(workflow):
    result = call(workflow, 'pd_create_campaign', create_args(workflow))
    assert result == {'id': 'c1', 'lead_list_id': 'l1', 'state': 'pending'}
    assert len(workflow[1].calls) == 1
    method, path, body = workflow[1].calls[0]
    assert (method, path) == ('POST', '/campaign')
    assert body['auto_create'] is True and body['set_timegate'] is True
    assert body['date_scheduled_end'] and body['strategy'] == 'progressive'
    assert 'action' not in body and 'date_scheduled_start' not in body


@pytest.mark.parametrize('change', [{'end_date': None}, {'end_date': '2035-01-01T00:00:00Z'}, {'end_date': '2020-01-01'},
                                 {'call_center_id': '99'}, {'caller_id': '+14155550999'}])
def test_create_invalid(workflow, change):
    args = dict(create_args(workflow), **change)
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_create_campaign', args)
    assert not workflow[1].calls


def test_missing_end_date(workflow):
    args = create_args(workflow)
    del args['end_date']
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_create_campaign', args)
    assert not workflow[1].calls


def test_scoped_list(workflow):
    assert [x['id'] for x in call(workflow, 'pd_list_campaigns')['campaigns']] == ['c1']


@pytest.mark.parametrize('case', ['missing', 'expired', 'replay', 'count_changed', 'other_caller', 'tampered', 'future'])
def test_launch_refusals(workflow, case):
    confirmation = token(workflow)
    caller = 'team-juan'
    args = {'campaign_id': 'c1', 'confirmation': confirmation}
    if case == 'missing':
        del args['confirmation']
    elif case == 'expired':
        workflow[2][0] += 900
    elif case == 'replay':
        call(workflow, 'pd_launch_campaign', args)
        workflow[1].calls.clear()
    elif case == 'count_changed':
        workflow[1].count += 1
    elif case == 'other_caller':
        caller = 'team-other'
    elif case == 'tampered':
        args['confirmation'] += 'bad'
    elif case == 'future':
        workflow[2][0] -= 1
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_launch_campaign', args, caller)
    assert not any(x[0] == 'PATCH' for x in workflow[1].calls)


def test_valid_launch_exactly_once(workflow):
    confirmation = token(workflow)
    call(workflow, 'pd_launch_campaign', {'campaign_id': 'c1', 'confirmation': confirmation})
    assert [x for x in workflow[1].calls if x[0] == 'PATCH'] == [('PATCH', '/campaign/c1', {'action': 'launch'})]


@pytest.mark.parametrize('state', ['active', 'complete', 'launching', 'scheduled'])
def test_launch_wrong_state(workflow, state):
    confirmation = token(workflow)
    workflow[1].campaign['state'] = state
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_launch_campaign', {'campaign_id': 'c1', 'confirmation': confirmation})
    assert not any(x[0] == 'PATCH' for x in workflow[1].calls)


def test_secret_unset(workflow):
    del workflow[0].environ['DIALPAD_POWERDIALER_CONFIRM_SECRET']
    with pytest.raises(mcp.ToolError) as error:
        token(workflow)
    assert error.value.code == 'not_configured'


def test_key_unset(workflow):
    del workflow[0].environ['DIALPAD_POWERDIALER_API_KEY']
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, 'pd_list_campaigns')
    assert error.value.code == 'not_configured'


def test_add_dedupe_validation_and_masked_preview(workflow):
    result = preview(workflow)
    assert PHONE not in json.dumps(result)
    kept = result['kept'][0]
    leads = [kept, kept, {'phone_e164': '+442071234567'}, {'phone_e164': '+12425550123'}]
    added = call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': leads})
    assert added['created'] == 1 and added['updated'] == 0 and added['attached'] == 1
    assert added['rejected_count'] == 3
    assert {r['reason'] for r in added['rejected']} == {'duplicate_phone', 'non_nanp'}
    posts = [x for x in workflow[1].calls if x[0] == 'POST']
    assert len(posts) == 1 and posts[0][2]['phone_number'] == PHONE
    assert not any(x[2] and x[2].get('action') == 'launch' for x in workflow[1].calls)


def test_add_update_count(workflow):
    result = preview(workflow)
    workflow[1].existing = [{'primary_phone': PHONE}]
    added = call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept']})
    assert added['updated'] == 1 and added['created'] == 0


def test_add_cap(workflow):
    result = preview(workflow)
    with pytest.raises(mcp.ToolError):
        call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept'] * 201})
    assert not any(x[0] in ('POST', 'PATCH') for x in workflow[1].calls)


@pytest.mark.parametrize('name', ['pd_pause_campaign', 'pd_stop_campaign'])
def test_pause_stop(workflow, name):
    call(workflow, name, {'campaign_id': 'c1'})
    assert workflow[1].calls[-1] == ('PATCH', '/campaign/c1', {'action': name.split('_')[1]})


def test_audit_and_discovery_without_socket(workflow):
    handler = mcp.TeamMcpRequestHandler.__new__(mcp.TeamMcpRequestHandler)
    handler.server = workflow[0]
    logs = []
    handler._log = lambda **kw: logs.append(kw)
    names = {x['name'] for x in handler._rpc_dispatch('team-no-scope', 'tools/list', {})['tools']}
    assert not any(x.startswith('pd_') for x in names)
    assert 'pd_launch_campaign' in {x['name'] for x in handler._rpc_dispatch('team-juan', 'tools/list', {})['tools']}
    response = handler._rpc_dispatch('team-juan', 'tools/call', {'name': 'pd_list_campaigns'})
    assert response['isError'] is False
    assert logs[-1]['caller'] == 'team-juan' and logs[-1]['action'] == 'tool:pd_list_campaigns'
    response = handler._rpc_dispatch('team-no-scope', 'tools/call', {'name': 'pd_list_campaigns'})
    assert response['isError'] is True and logs[-1]['outcome'] == 'not_permitted'
    assert PHONE not in json.dumps(logs) and 'fake-pd' not in json.dumps(logs)


def test_confirmation_dies_with_process_instance(workflow):
    confirmation = token(workflow)
    original = workflow[0].powerdialer
    workflow[0].powerdialer = PowerDialerTools(workflow[0], client=original.client, now=original.now, sleep=lambda _: None)
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, 'pd_launch_campaign', {'campaign_id': 'c1', 'confirmation': confirmation})
    assert error.value.code == 'confirmation_required'
    assert not any(x[0] == 'PATCH' for x in workflow[1].calls)


@pytest.mark.parametrize('config', [{'callers': []}, {'callers': {'team-juan': {'call_centers': ['1']}}},
                                   {'callers': {'team-juan': {'call_centers': [1], 'caller_ids': [CALLER_ID]}}},
                                   {'callers': {'team-juan': {'call_centers': ['1'], 'caller_ids': ['not-an-e164-number']}}}])
def test_config_fails_closed(config):
    with pytest.raises(mcp.TeamMcpConfigError):
        mcp.validate_mcp_config({'powerdialer': config})


def test_config_preserves_scopes():
    validated = mcp.validate_mcp_config({'powerdialer': {'callers': {'team-juan': SCOPE}}})
    assert validated['powerdialer']['callers']['team-juan'] == SCOPE


def test_tollfree_caller_id_is_an_explicit_identity_grant():
    config = {'powerdialer': {'callers': {'team-juan': {'call_centers': ['1'], 'caller_ids': ['+18332974273']}}}}
    assert mcp.validate_mcp_config(config)['powerdialer']['callers']['team-juan']['caller_ids'] == ['+18332974273']


@pytest.mark.parametrize('name', ['pd_get_campaign', 'pd_add_leads', 'pd_launch_campaign'])
def test_shared_list_campaign_refused(workflow, name):
    result = preview(workflow)
    workflow[1].campaign['shared_list_id'] = 'shared'
    args = {'campaign_id': 'c1'}
    if name == 'pd_add_leads':
        args.update(scrub_id=result['scrub_id'], leads=result['kept'])
    elif name == 'pd_launch_campaign':
        args['confirmation'] = 'invalid'
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, name, args)
    assert error.value.code == 'not_permitted'
    assert not any(x[0] in ('POST', 'PATCH') for x in workflow[1].calls)


@pytest.mark.parametrize('name,count', [('pd_preview_list', 500), ('pd_add_leads', 200)])
def test_http_body_accepts_advertised_batch_sizes(name, count):
    import io
    if name == 'pd_preview_list':
        args = {'rows': [{'attio_record_id': 'a' * 36, 'first_name': 'First', 'last_name': 'Last',
                          'phone': PHONE, 'email': 'contact@example.invalid'}] * count}
    else:
        args = {'campaign_id': 'c1', 'scrub_id': 's' * 64, 'leads': [{'first_name': 'First', 'last_name': 'Last',
                'phone_e164': '***0123', 'external_id': 'a' * 36, 'lead_ref': 'r' * 32}] * count}
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}).encode()
    handler = mcp.TeamMcpRequestHandler.__new__(mcp.TeamMcpRequestHandler)
    handler.headers = {'Content-Type': 'application/json', 'Content-Length': str(len(body))}
    handler.rfile = io.BytesIO(body)
    assert handler._read_body() == body


def test_ambiguous_launch_failure_consumes_confirmation(workflow):
    confirmation = token(workflow)
    workflow[1].statuses['PATCH', '/campaign/c1'] = (503, b'{}')
    args = {'campaign_id': 'c1', 'confirmation': confirmation}
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, 'pd_launch_campaign', args)
    assert error.value.code == 'upstream_error'
    with pytest.raises(mcp.ToolError) as error:
        call(workflow, 'pd_launch_campaign', args)
    assert error.value.code == 'confirmation_required'
    assert len([x for x in workflow[1].calls if x[0] == 'PATCH']) == 1


def test_lead_rate_limit_stops_remaining_upserts_and_attaches_successes(workflow):
    rows = [{'attio_record_id': str(i), 'first_name': 'A', 'last_name': 'B', 'phone': f'+1415555012{i}'} for i in range(3)]
    result = call(workflow, 'pd_preview_list', {'rows': rows})
    transport = workflow[0].powerdialer.client.transport
    posts = []
    def limited(method, url, headers, body, timeout):
        if method == 'POST' and url.endswith('/lead'):
            posts.append(json.loads(body))
            if len(posts) == 2:
                return 429, b'{}'
        return transport(method, url, headers, body, timeout)
    workflow[0].powerdialer.client.transport = limited
    added = call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept']})
    assert len(posts) == 2
    assert added['created'] == 1 and added['attached'] == 1 and added['rejected_count'] == 2
    assert added['rejected'] == [{'index': 1, 'reason': 'rate_limited'}, {'index': 2, 'reason': 'rate_limited'}]
    assert workflow[1].calls[-1][0:2] == ('PATCH', '/list/l1')
    assert len(workflow[1].calls[-1][2]['lead_ids']) == 1


def test_reference_lead_preserves_optional_custom(workflow):
    result = preview(workflow)
    lead = dict(result['kept'][0], custom={'segment': 'intro'})
    call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': [lead]})
    assert [x[2] for x in workflow[1].calls if x[0] == 'POST'][0]['custom'] == {'segment': 'intro'}


def test_upload_does_not_block_stop_on_another_campaign(workflow):
    import threading
    result = preview(workflow)
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    transport = workflow[0].powerdialer.client.transport
    def blocked(method, url, headers, body, timeout):
        if method == 'POST' and url.endswith('/lead'):
            entered.set()
            assert release.wait(5)
        return transport(method, url, headers, body, timeout)
    workflow[0].powerdialer.client.transport = blocked
    errors = []
    def upload():
        try:
            call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept']})
        except Exception as error:
            errors.append(error)
    def stop():
        try:
            call(workflow, 'pd_stop_campaign', {'campaign_id': 'c2'})
            stopped.set()
        except Exception as error:
            errors.append(error)
    uploader = threading.Thread(target=upload)
    stopper = threading.Thread(target=stop)
    uploader.start()
    try:
        assert entered.wait(2)
        stopper.start()
        assert stopped.wait(1), 'unrelated stop was blocked by upload'
    finally:
        release.set()
        uploader.join(3)
        if stopper.ident:
            stopper.join(3)
    assert not errors


def test_unknown_timegate_is_not_claimed_as_configured(workflow):
    summary = call(workflow, 'pd_get_campaign', {'campaign_id': 'c1'})
    assert summary['timegate'] is None
    assert 'not exposed' in summary['timegate_note']


def test_same_campaign_launch_waits_for_upload_and_rechecks_count(workflow):
    import threading
    result = preview(workflow)
    confirmation = token(workflow)
    entered, release, launch_started, launch_done = [threading.Event() for _ in range(4)]
    transport = workflow[0].powerdialer.client.transport
    def blocked(method, url, headers, body, timeout):
        if method == 'POST' and url.endswith('/lead'):
            entered.set()
            assert release.wait(5)
        if method == 'PATCH' and url.endswith('/list/l1'):
            workflow[1].count += 1
        return transport(method, url, headers, body, timeout)
    workflow[0].powerdialer.client.transport = blocked
    errors = []
    def upload():
        try:
            call(workflow, 'pd_add_leads', {'campaign_id': 'c1', 'scrub_id': result['scrub_id'], 'leads': result['kept']})
        except Exception as error:
            errors.append(error)
    def launch():
        launch_started.set()
        try:
            call(workflow, 'pd_launch_campaign', {'campaign_id': 'c1', 'confirmation': confirmation})
        except mcp.ToolError as error:
            errors.append(error.code)
        finally:
            launch_done.set()
    uploader, launcher = threading.Thread(target=upload), threading.Thread(target=launch)
    uploader.start()
    try:
        assert entered.wait(2)
        launcher.start()
        assert launch_started.wait(2)
        assert not launch_done.wait(0.25), 'launch raced an in-progress upload'
    finally:
        release.set()
        uploader.join(3)
        if launcher.ident:
            launcher.join(3)
    assert errors == ['confirmation_required']
    assert not any(body == {'action': 'launch'} for _, _, body in workflow[1].calls)
    assert workflow[0].powerdialer.operations == {}
