"""Restricted Power Dialer API transport. No credentials or provider bodies in errors."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from team_calls import CallApiError

BASE_URL = 'https://dialpad.com/api/v2/powerdialer'


def urllib_transport(method, url, headers, body, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class PowerDialerClient:
    def __init__(self, *, environ=None, transport=None):
        self.environ = os.environ if environ is None else environ
        self.transport = transport or urllib_transport

    def request(self, method, path, *, query=None, body=None):
        read = re.fullmatch(r'/(campaign|item|lead|phone|campaign/[A-Za-z0-9_-]+|list/[A-Za-z0-9_-]+|phone/\+1[0-9]{10}|csv/[A-Za-z0-9_-]+|static_list/[A-Za-z0-9_-]+)', path)
        allowed = method == 'GET' and read and body is None
        allowed = allowed or (method == 'POST' and path in {'/campaign', '/lead'})
        if method == 'PATCH' and isinstance(body, dict):
            allowed = bool(
                re.fullmatch(r'/campaign/[A-Za-z0-9_-]+', path)
                and set(body) == {'action'} and body['action'] in {'launch', 'pause', 'stop'}
            ) or bool(
                re.fullmatch(r'/list/[A-Za-z0-9_-]+', path)
                and set(body) == {'action', 'lead_ids'}
                and body['action'] in {'add_leads', 'remove_leads'}
                and isinstance(body['lead_ids'], list) and len(body['lead_ids']) <= 1000
            )
        if not allowed:
            raise ValueError('Power Dialer method/path/action is not allowed')
        key = (self.environ.get('DIALPAD_POWERDIALER_API_KEY') or '').strip()
        if not key:
            raise CallApiError('not_configured', 'DIALPAD_POWERDIALER_API_KEY is not set')
        url = BASE_URL + path
        if query:
            url += '?' + urllib.parse.urlencode(query)
        headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json', 'Content-Type': 'application/json'}
        data = None if body is None else json.dumps(body).encode()
        try:
            status, raw = self.transport(method, url, headers, data, 12.0)
        except Exception as exc:
            raise CallApiError('upstream_error', 'Power Dialer request unavailable', retryable=True) from exc
        if status == 404:
            raise CallApiError('not_found', 'Power Dialer resource not found', status=status)
        if status in (401, 403):
            scope = False
            try:
                scope = json.loads(raw).get('error') == 'powerdialer_scope_required'
            except (ValueError, AttributeError, TypeError):
                pass
            message = 'API key lacks the Power Dialer scope' if scope else 'Power Dialer request not permitted'
            raise CallApiError('not_permitted', message, status=status)
        if status == 429:
            raise CallApiError('rate_limited', 'Power Dialer rate limit reached', status=status, retryable=True)
        if not 200 <= status < 300:
            raise CallApiError('upstream_error', 'Power Dialer request failed', status=status, retryable=status >= 500)
        try:
            result = json.loads(raw)
            if not isinstance(result, (dict, list)):
                raise ValueError()
            return result
        except (ValueError, TypeError) as exc:
            raise CallApiError('upstream_error', 'Power Dialer response malformed') from exc

    def pages(self, path, *, query=None):
        params = {'limit': 200, 'offset': 0, **(query or {})}
        limit = params['limit']
        offset = params['offset']
        seen = set()
        for _ in range(1000):
            result = self.request('GET', path, query=params)
            if isinstance(result, list):
                items, cursor = result, None
            elif isinstance(result, dict) and set(result) <= {'items', 'cursor'}:
                items, cursor = result.get('items'), result.get('cursor')
            else:
                raise CallApiError('invalid_pagination', 'Power Dialer page malformed')
            if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
                raise CallApiError('invalid_pagination', 'Power Dialer page malformed')
            offset += len(items)
            yield from items
            if cursor is None or cursor == '':
                if (isinstance(result, dict) and 'cursor' in result) or len(items) < limit:
                    return
                params.pop('cursor', None)
                params['offset'] = offset
                continue
            if not isinstance(cursor, str) or cursor in seen:
                break
            seen.add(cursor)
            params.pop('offset', None)
            params['cursor'] = cursor
        raise CallApiError('invalid_pagination', 'Power Dialer pagination incomplete')
