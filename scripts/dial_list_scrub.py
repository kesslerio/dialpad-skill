"""Fail-closed dial-list filtering; all database access is read-only.

The local logger dnc_events table is mandatory, including at its default path.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import nanp_area_code_timezones
import send_gate
import sms_approval
from team_calls import CallApiError
from crm_logger import db_path


class ScrubError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def normalize_phone(value):
    if value is None or value == '':
        return None, 'no_phone'
    if not isinstance(value, str) or not re.fullmatch(r'\+?[0-9() .-]+', value.strip()):
        return None, 'invalid_phone'
    text = value.strip()
    digits = re.sub(r'[^0-9]', '', text)
    if text.startswith('+') and not digits.startswith('1'):
        return None, 'non_nanp'
    if len(digits) == 10 and not text.startswith('+'):
        digits = '1' + digits
    if len(digits) != 11 or not digits.startswith('1'):
        return None, 'invalid_phone'
    if not re.fullmatch(r'1[2-9][0-9]{2}[2-9][0-9]{6}', digits):
        return None, 'invalid_phone'
    # Existing table intentionally excludes NANP destinations outside US/Canada.
    if not nanp_area_code_timezones.area_code_timezones(digits[1:4]):
        return None, 'non_nanp'
    return '+' + digits, None


def readonly(path):
    return sqlite3.connect(Path(path).expanduser().resolve().as_uri() + '?mode=ro', uri=True)


def load_stop_history(path):
    from webhook_server import classify_sms_reply_policy

    with closing(readonly(path)) as conn:
        rows = conn.execute("SELECT contact_number, text FROM messages WHERE direction='inbound'")
        return {
            sms_approval.normalize_phone_number(number)
            for number, text in rows
            if classify_sms_reply_policy(text)['state'] == 'blocked_opt_out'
        }


def load_logged_dnc(path):
    with closing(readonly(path)) as conn:
        return {sms_approval.normalize_phone_number(row[0]) for row in conn.execute('SELECT e164 FROM dnc_events')}


def load_local_opt_outs(environ):
    approval_path = send_gate._approval_db_path(environ)
    with closing(readonly(approval_path)) as conn:
        opted_out = {row[0] for row in conn.execute(
            'SELECT customer_number_normalized FROM sms_approval_opt_outs')}
    opted_out.update(sms_approval._EMERGENCY_OPT_OUT_MEMORY)
    configured = environ.get('DIALPAD_SMS_APPROVAL_EMERGENCY_PATH')
    paths = [Path(configured)] if configured else [
        approval_path.with_name('sms_approval_emergency_opt_outs.jsonl'),
        sms_approval.DEFAULT_EMERGENCY_OPT_OUT_PATH,
    ]
    for path in paths:
        try:
            content = path.expanduser().read_text(encoding='utf-8')
        except FileNotFoundError:
            continue
        for line in content.splitlines():
            if not line.strip():
                continue
            marker = json.loads(line)
            if not isinstance(marker, dict) or not isinstance(marker.get('customer_number_normalized'), str):
                raise ValueError('emergency opt-out marker malformed')
            opted_out.add(marker['customer_number_normalized'])
    return opted_out


class DialListScrubber:
    def __init__(self, client, *, environ, sms_db, sms_source=None, stop_source=None, logged_source=None):
        self.client = client
        self.environ = environ
        self.sms_db = sms_db
        self.sms_source = sms_source or self._sms_opt_outs
        self.stop_source = stop_source or self._stop_history
        self.logged_source = logged_source or load_logged_dnc

    def _stop_history(self):
        return load_stop_history(self.sms_db) | load_local_opt_outs(self.environ)

    def _sms_opt_outs(self):
        key = self.environ.get('DIALPAD_API_KEY')
        company = self.environ.get('DIALPAD_COMPANY_ID')
        if not key or not company or not str(company).isdigit():
            raise ValueError('SMS opt-out source not configured')
        return send_gate.fetch_company_opt_outs(company_id=company, api_key=key)

    def preview(self, rows):
        if not isinstance(rows, list) or len(rows) > 500 or any(not isinstance(row, dict) for row in rows):
            raise ScrubError('invalid_argument', 'rows must be an array of at most 500 objects')
        try:
            dnc = set()
            for row in self.client.pages('/phone', query={'filters': 'dnc=True', 'limit': 100, 'offset': 0}):
                phone = row.get('e164')
                if not isinstance(phone, str) or not re.fullmatch(r'\+[1-9][0-9]{1,14}', phone):
                    raise ValueError('invalid DNC entry')
                dnc.add(phone)
        except Exception as exc:
            if isinstance(exc, CallApiError) and exc.reason == 'invalid_pagination':
                dnc = None
            else:
                raise ScrubError('dnc_source_unavailable', 'Dialer company DNC table unavailable') from exc
        sources = []
        skipped = []
        loaders = [self.sms_source, self.stop_source]
        loaders.append(lambda: self.logged_source(db_path(self.environ)))
        for load in loaders:
            try:
                result = load()
                if not isinstance(result, set):
                    raise ValueError('invalid source')
                sources.append(result)
            except Exception:
                sources.append(None)
        seen, kept, dropped = set(), [], Counter()
        for row in rows:
            phone, reason = normalize_phone(row.get('phone'))
            if not reason:
                if phone in seen:
                    reason = 'duplicate_phone'
                seen.add(phone)
            if not reason:
                if dnc is None:
                    reason = 'dnc_check_failed'
                elif phone in dnc:
                    reason = 'dialer_dnc'
                else:
                    try:
                        record = self.client.request('GET', '/phone/' + phone)
                        if not isinstance(record, dict) or not isinstance(record.get('dnc'), bool):
                            raise ValueError('malformed phone record')
                        if record['dnc'] or record.get('consent') == 'revoked':
                            reason = 'dialer_dnc'
                    except CallApiError as exc:
                        if exc.status != 404:
                            reason = 'dnc_check_failed'
                    except Exception:
                        reason = 'dnc_check_failed'
            for source, label in zip(sources, ['sms_opt_out', 'stop_history', 'logged_dnc']):
                if reason:
                    break
                if source is None:
                    reason = 'dnc_check_failed'
                elif sms_approval.normalize_phone_number(phone) in source:
                    reason = label
            if not reason:
                status = row.get('ac_status')
                if status in ('unsubscribed', 'bounced'):
                    reason = 'ac_' + status
                elif status not in (None, 'active'):
                    reason = 'invalid_row'
                elif row.get('attio_stage') is not None and not isinstance(row['attio_stage'], str):
                    reason = 'invalid_row'
                elif row.get('attio_stage') in {'Not interested', 'Ignore', 'Not now'}:
                    reason = 'attio_stage'
                elif any(not isinstance(row.get(k), str) or not row[k].strip() for k in ('attio_record_id', 'first_name', 'last_name')):
                    reason = 'invalid_row'
            if reason:
                dropped[reason] += 1
            else:
                kept.append({'first_name': row['first_name'], 'last_name': row['last_name'],
                             'phone_e164': phone, 'external_id': row['attio_record_id']})
        return {'kept': kept, 'dropped': dict(dropped), 'sources_skipped': skipped}
