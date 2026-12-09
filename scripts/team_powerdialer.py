"""Caller-scoped Power Dialer workflow and ephemeral human-confirmation guards."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from dial_list_scrub import DialListScrubber, normalize_phone
from powerdialer_client import PowerDialerClient
from team_calls import CallApiError


class PowerDialerError(Exception):
    def __init__(self, code, message, *, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def refuse(code='not_permitted', message='Power Dialer request not permitted'):
    raise PowerDialerError(code, message)


def validate_config(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {'callers'} or not isinstance(value['callers'], dict):
        raise ValueError('powerdialer must contain a callers object')
    result = {}
    for caller, block in value['callers'].items():
        if not isinstance(caller, str) or not caller.startswith('team-') or not isinstance(block, dict):
            raise ValueError('invalid powerdialer caller')
        if set(block) != {'call_centers', 'caller_ids'}:
            raise ValueError('powerdialer caller requires call_centers and caller_ids')
        for key in ('call_centers', 'caller_ids'):
            if not isinstance(block[key], list) or not block[key]:
                raise ValueError('powerdialer scope must be a nonempty list')
        if any(not isinstance(x, str) or not re.fullmatch(r'[0-9]+', x) for x in block['call_centers']):
            raise ValueError('call_centers must be string target ids')
        if any(not isinstance(x, str) or not re.fullmatch(r'\+[1-9][0-9]{1,14}', x) for x in block['caller_ids']):
            raise ValueError('caller_ids must be E.164 numbers')
        result[caller] = {k: list(v) for k, v in block.items()}
    return {'callers': result}


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,1500}', value):
        refuse('invalid_argument', 'invalid campaign/list identifier')
    return value


class PowerDialerTools:
    def __init__(self, server, *, client=None, scrubber=None, now=time.time, sleep=time.sleep):
        self.server = server
        self.client = client or PowerDialerClient(environ=server.environ)
        self.scrubber = scrubber or DialListScrubber(self.client, environ=server.environ, sms_db=server.db_path)
        self.now = now
        self.sleep = sleep
        self.lock = threading.RLock()
        self.operations = {}
        self.scrubs = {}
        self.used = {}
        self.instance_id = secrets.token_hex(32)

    @contextmanager
    def operation(self, campaign_id):
        identifier(campaign_id)
        with self.lock:
            entry = self.operations.setdefault(campaign_id, [threading.RLock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self.lock:
                entry[1] -= 1
                if not entry[1]:
                    del self.operations[campaign_id]

    def scope(self, caller):
        config = self.server.mcp_config()
        block = (((config or {}).get('powerdialer') or {}).get('callers') or {}).get(caller)
        if not block:
            refuse()
        return block

    def campaign(self, caller, campaign_id):
        scope = self.scope(caller)
        result = self.client.request('GET', '/campaign/' + identifier(campaign_id))
        if not isinstance(result, dict) or str(result.get('group_id')) not in scope['call_centers']:
            refuse()
        if result.get('caller_id') not in scope['caller_ids']:
            refuse()
        if result.get('shared_list_id'):
            refuse('not_permitted', 'shared-list campaigns are not supported by this connector')
        return result

    def prune(self):
        now = self.now()
        self.scrubs = {k: v for k, v in self.scrubs.items() if v['issued'] <= now < v['expires']}
        self.used = {k: v for k, v in self.used.items() if v > now}

    def count(self, campaign):
        lead_list = self.client.request('GET', '/list/' + identifier(campaign.get('lead_list_id')))
        # List count reflects newly attached leads before campaign materialization.
        count = lead_list.get('num_rows') if isinstance(lead_list, dict) else None
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            refuse('upstream_error', 'lead list count unavailable')
        return count

    def secret(self):
        secret = self.server.environ.get('DIALPAD_POWERDIALER_CONFIRM_SECRET')
        if not secret:
            refuse('not_configured', 'DIALPAD_POWERDIALER_CONFIRM_SECRET is not set')
        return secret.encode()

    def confirmation(self, caller, campaign_id, count):
        payload = json.dumps([caller, campaign_id, count, self.now(), self.instance_id, secrets.token_hex(16)], separators=(',', ':')).encode()
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip('=')
        return encoded + '.' + hmac.new(self.secret(), encoded.encode(), hashlib.sha256).hexdigest()

    def verify_confirmation(self, token, caller, campaign_id, count):
        secret = self.secret()
        if not isinstance(token, str) or len(token) > 4096:
            refuse('confirmation_required', 'a fresh human launch confirmation is required')
        try:
            encoded, signature = token.split('.')
            expected = hmac.new(secret, encoded.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError()
            values = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            who, cid, leads, issued, instance, nonce = values
            if who != caller or cid != campaign_id or leads != count or instance != self.instance_id or not 0 <= self.now() - issued < 900:
                raise ValueError()
            if token in self.used:
                raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            refuse('confirmation_required', 'launch confirmation invalid, expired, used, or campaign changed')
        return issued + 900

    def preview(self, caller, args):
        self.scope(caller)
        result = self.scrubber.preview(args.get('rows'))
        with self.lock:
            self.prune()
            if len(self.scrubs) >= 1000:
                refuse('rate_limited', 'too many outstanding scrubs')
            stamp = self.now()
            phones = sorted(row['phone_e164'] for row in result['kept'])
            scrub_id = hashlib.sha256(json.dumps([phones, stamp, secrets.token_hex(16)]).encode()).hexdigest()
            refs = {secrets.token_urlsafe(24): dict(row) for row in result['kept']}
            self.scrubs[scrub_id] = {'caller': caller, 'issued': stamp, 'expires': stamp + 1800, 'phones': set(phones), 'refs': refs}
            result['kept'] = [dict(row, phone_e164='***' + row['phone_e164'][-4:], lead_ref=ref) for ref, row in refs.items()]
            result['scrub_id'] = scrub_id
            return result

    def add(self, caller, args):
        leads = args.get('leads')
        if not isinstance(leads, list) or len(leads) > 200 or any(not isinstance(x, dict) for x in leads):
            refuse('invalid_argument', 'leads must be an array of at most 200 objects')
        with self.operation(args.get('campaign_id')):
            with self.lock:
                self.prune()
                scrub_id = args.get('scrub_id')
                scrub = self.scrubs.get(scrub_id) if isinstance(scrub_id, str) else None
            if not scrub or scrub['caller'] != caller:
                refuse('scrub_required', 'a fresh preview for this caller is required')
            campaign = self.campaign(caller, args.get('campaign_id'))
            if campaign.get('state') not in ('pending', 'paused'):
                refuse('invalid_state', 'leads may only be added to pending or paused campaigns')
            prepared, rejected, seen = [], [], set()
            for index, incoming in enumerate(leads):
                lead = incoming
                if incoming.get('lead_ref'):
                    lead = scrub['refs'].get(incoming['lead_ref']) if isinstance(incoming['lead_ref'], str) else None
                    if lead is None:
                        refuse('scrub_required', 'lead was not kept by this scrub')
                    lead = dict(lead, custom=incoming.get('custom', {}))
                phone, reason = normalize_phone(lead.get('phone_e164'))
                if not reason and phone != lead.get('phone_e164'):
                    reason = 'invalid_phone'
                if not reason and phone not in scrub['phones']:
                    refuse('scrub_required', 'lead was not kept by this scrub')
                if not reason and phone in seen:
                    reason = 'duplicate_phone'
                if not reason:
                    seen.add(phone)
                    custom = lead.get('custom', {})
                    if any(not isinstance(lead.get(k), str) or not lead[k].strip() for k in ('first_name', 'last_name', 'external_id')):
                        reason = 'invalid_lead'
                    elif not isinstance(custom, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in custom.items()):
                        reason = 'invalid_custom'
                if reason:
                    rejected.append({'index': index, 'reason': reason})
                else:
                    prepared.append((index, phone, {k: lead[k] for k in ('first_name', 'last_name', 'external_id')}, lead.get('custom', {})))
            # Snapshot existing primary phones to distinguish upserts without guessing
            # from timestamps (POST lead returns a Lead, no created/updated flag).
            existing = {x.get('primary_phone') for x in self.client.pages('/lead')} if prepared else set()
            ids, created, updated = [], 0, 0
            for position, (index, phone, fields, custom) in enumerate(prepared):
                try:
                    self.sleep(0.06)  # below the documented 1200 requests/minute
                    result = self.client.request('POST', '/lead', body=dict(fields, phone_number=phone, custom=custom))
                    lead_id = identifier(result.get('id'))
                    ids.append(lead_id)
                    if phone in existing:
                        updated += 1
                    else:
                        created += 1
                except CallApiError as exc:
                    rejected.append({'index': index, 'reason': exc.reason})
                    if exc.reason == 'rate_limited':
                        rejected.extend({'index': rest[0], 'reason': 'rate_limited'} for rest in prepared[position + 1:])
                        break
            if ids:
                self.client.request('PATCH', '/list/' + identifier(campaign.get('lead_list_id')), body={'action': 'add_leads', 'lead_ids': ids})
            return {'created': created, 'updated': updated, 'attached': len(ids), 'rejected_count': len(rejected), 'rejected': rejected}

    def execute(self, name, caller, args):
        self.scope(caller)
        if name == 'pd_preview_list':
            return self.preview(caller, args)
        if name == 'pd_add_leads':
            return self.add(caller, args)
        if name == 'pd_list_campaigns':
            scope = self.scope(caller)
            return {'campaigns': [
                {k: row.get(k) for k in ('id', 'name', 'state', 'num_items', 'num_pending', 'date_scheduled_end')}
                for row in self.client.pages('/campaign')
                if str(row.get('group_id')) in scope['call_centers'] and row.get('caller_id') in scope['caller_ids']
                and not row.get('shared_list_id')
            ]}
        if name == 'pd_create_campaign':
            scope = self.scope(caller)
            if args.get('call_center_id') not in scope['call_centers'] or args.get('caller_id') not in scope['caller_ids']:
                refuse()
            try:
                end = datetime.fromisoformat(args['end_date'].replace('Z', '+00:00'))
                if end.tzinfo is None or not 0 < end.timestamp() - self.now() <= 14 * 86400:
                    raise ValueError()
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                refuse('invalid_argument', 'end_date must include timezone and be in the next 14 days')
            if not isinstance(args.get('name'), str) or not args['name'].strip() or len(args['name']) > 1500:
                refuse('invalid_argument', 'name is required (at most 1500 characters)')
            strategy = args.get('strategy', 'progressive')
            if strategy not in ('progressive', 'predictive', 'preview', 'ai_progressive', 'ai_predictive'):
                refuse('invalid_argument', 'invalid strategy')
            result = self.client.request('POST', '/campaign', body={
                'name': args['name'], 'group_id': int(args['call_center_id']), 'caller_id': args['caller_id'],
                'date_scheduled_end': end.isoformat(), 'strategy': strategy, 'set_timegate': True, 'auto_create': True,
            })
            return {k: result.get(k) for k in ('id', 'lead_list_id', 'state')}
        campaign_id = args.get('campaign_id')
        with self.operation(campaign_id):
            with self.lock:
                self.prune()
            campaign = self.campaign(caller, campaign_id)
            if name == 'pd_get_campaign':
                count = self.count(campaign)
                return {'id': campaign_id, 'state': campaign.get('state'), 'lead_count': count,
                        'date_scheduled_end': campaign.get('date_scheduled_end'),
                        'timegate': campaign.get('timegate'),
                        'timegate_note': None if 'timegate' in campaign else 'Current timegate settings are not exposed by the campaign API',
                        'caller_id': campaign['caller_id'],
                        'launch_confirmation': self.confirmation(caller, campaign_id, count),
                        'confirmation_expires_in': 900}
            action = {'pd_launch_campaign': 'launch', 'pd_pause_campaign': 'pause', 'pd_stop_campaign': 'stop'}[name]
            if action == 'launch':
                if campaign.get('state') not in ('pending', 'paused'):
                    refuse('invalid_state', 'only pending or paused campaigns can launch')
                count = self.count(campaign)
                with self.lock:
                    expiry = self.verify_confirmation(args.get('confirmation'), caller, campaign_id, count)
                    # Consume before sending: ambiguous provider failures must not replay.
                    if len(self.used) >= 10000:
                        refuse('rate_limited', 'too many outstanding launch confirmations')
                    self.used[args['confirmation']] = expiry
            result = self.client.request('PATCH', '/campaign/' + identifier(campaign_id), body={'action': action})
            return {'id': campaign_id, 'state': result.get('state'), 'action': action}


STRING = {'type': 'string'}
LEAD = {'type': 'object', 'properties': {k: STRING for k in ('first_name', 'last_name', 'phone_e164', 'external_id', 'lead_ref')},
        'additionalProperties': False}
LEAD['properties']['custom'] = {'type': 'object', 'additionalProperties': STRING}
ROW = {'type': 'object', 'properties': {k: STRING for k in ('attio_record_id', 'first_name', 'last_name', 'phone', 'email', 'attio_stage')},
       'required': ['attio_record_id', 'first_name', 'last_name', 'phone'], 'additionalProperties': False}
ROW['properties']['ac_status'] = {'enum': ['unsubscribed', 'bounced', 'active', None]}


def definition(name, description, properties, required):
    return {'name': name, 'description': description, 'inputSchema': {
        'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}}


TOOL_DEFINITIONS = [
    definition('pd_list_campaigns', 'List campaigns within your granted call centers.', {}, []),
    definition('pd_create_campaign', 'Create a pending campaign. Does not launch. An end date within 14 days is required.',
               {k: STRING for k in ('name', 'call_center_id', 'caller_id', 'end_date', 'strategy')}, ['name', 'call_center_id', 'caller_id', 'end_date']),
    definition('pd_preview_list', 'Scrub a dial list against DNC and opt-outs. Pass kept rows and scrub_id to pd_add_leads; masked phones resolve through lead_ref.',
               {'rows': {'type': 'array', 'items': ROW, 'maxItems': 500}}, ['rows']),
    definition('pd_add_leads', 'Add up to 200 leads from your preview in the last 30 minutes. Never launches.',
               {'campaign_id': STRING, 'scrub_id': STRING, 'leads': {'type': 'array', 'items': LEAD, 'maxItems': 200}}, ['campaign_id', 'scrub_id', 'leads']),
    definition('pd_get_campaign', 'Read current summary and obtain a single-use launch confirmation valid for 15 minutes. Show this summary to the human before asking to launch.',
               {'campaign_id': STRING}, ['campaign_id']),
    definition('pd_launch_campaign', 'ONLY call after the human explicitly says to launch AFTER seeing pd_get_campaign summary. Requires separate explicit human confirmation; NEVER launch automatically or treat a request to create/add leads as permission.',
               {'campaign_id': STRING, 'confirmation': STRING}, ['campaign_id', 'confirmation']),
    definition('pd_pause_campaign', 'Pause a campaign within your scope.', {'campaign_id': STRING}, ['campaign_id']),
    definition('pd_stop_campaign', 'Stop a campaign within your scope.', {'campaign_id': STRING}, ['campaign_id']),
]
