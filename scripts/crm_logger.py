#!/usr/bin/env python3
"""Local CRM outbox. Intake never performs network I/O; drain is opt-in."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo

from adapters import attio_context as attio
from call_sqlite import parse_timestamp_ms, extract_transcript_text
from team_calls import DialpadCallsClient, recording_section

DEFAULT_LINES = '+15612880743,+14155201316,+14159917155,+18332974273'
DNC = re.compile(r"do not call|\bdnc\b|remove me|stop calling|don't call|call:dnc", re.I)
ENRICHMENT_STATES = {'dispositions', 'call_transcription', 'recap_summary', 'recap_outcome', 'voicemail',
                     'ai_playbook', 'transcription', 'recording', 'csat', 'pcsat'}
DEFAULT_DB = '~/niemand/logs/crm_logger.db'


def db_path(env):
    return Path(env.get('DIALPAD_CRM_LOGGER_DB') or DEFAULT_DB).expanduser()


def is_enrichment_state(state):
    return state in ENRICHMENT_STATES or state.startswith('recap_')


def enabled(env, key, default=False):
    return str(env.get(key, str(default))).lower() in {'1', 'true', 'yes', 'on'}


def phone(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, str):
        return None
    digits = re.sub(r'\D', '', value)
    if len(digits) == 10:
        digits = '1' + digits
    return '+' + digits if re.fullmatch(r'[1-9]\d{7,14}', digits) else None


def lines(env):
    return {phone(x) for x in env.get('DIALPAD_CRM_LOGGER_LINES', DEFAULT_LINES).split(',')} - {None}


def connect(env):
    path = db_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=0.1)
    db.row_factory = sqlite3.Row
    db.executescript('''
    CREATE TABLE IF NOT EXISTS outbox (
      kind TEXT, provider_id TEXT, line TEXT, external_number TEXT, direction TEXT,
      first_seen_at REAL, last_event_state TEXT, last_event_at REAL, attempts INT DEFAULT 0,
      next_attempt_at REAL, status TEXT DEFAULT 'pending', reason TEXT,
      payload TEXT, hangup_at REAL, PRIMARY KEY(kind, provider_id));
    CREATE TABLE IF NOT EXISTS crm_writes (
      kind TEXT, provider_id TEXT, step TEXT, status TEXT, attio_note_id TEXT,
      deal_id TEXT, written_at REAL, PRIMARY KEY(kind, provider_id, step));
    CREATE TABLE IF NOT EXISTS dnc_events (
      e164 TEXT PRIMARY KEY, source TEXT, call_id TEXT, seen_at REAL);
    CREATE TABLE IF NOT EXISTS recap_requests (requested_at REAL);
    ''')
    return db


def event_time(data, now):
    value = next((data.get(k) for k in ('event_timestamp', 'timestamp', 'date_ended', 'date_started', 'created_date', 'date_created', 'date') if data.get(k)), None)
    return (parse_timestamp_ms(value) or now * 1000) / 1000


def identity(data, kind, scope=None):
    direction = str(data.get('direction') or data.get('call_direction') or '').lower()
    target = data.get('entry_point_target') or {}
    candidates = [phone(data.get('internal_number')), phone(target.get('phone')), phone(data.get('to_number') if direction == 'inbound' else data.get('from_number'))]
    line = next((candidate for candidate in candidates if candidate and (scope is None or candidate in scope)), None)
    external = phone(data.get('external_number')) or phone(data.get('from_number') if direction == 'inbound' else data.get('to_number'))
    return line, external, direction


def has_dnc(data):
    evidence = []

    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {'disposition', 'call_dispositions', 'result_code', 'result', 'dispositions'}:
                    evidence.append(child)
                else:
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(data)
    return bool(data.get('_dnc_disposition') or DNC.search(json.dumps(evidence)))


def record_dnc(db, number, data, provider_id, now, source='dialpad', *, commit=True):
    if number and has_dnc(data):
        db.execute('INSERT OR REPLACE INTO dnc_events VALUES (?,?,?,?)', (number, source, provider_id, now))
        if commit:
            db.commit()


def enqueue(kind, data, *, environ=None, now=None):
    """Merge sparse events without reopening completed work. No remote operations."""
    env = os.environ if environ is None else environ
    now = time.time() if now is None else now
    if kind not in {'call', 'sms'}:
        raise ValueError('invalid kind')
    provider_id = data.get('call_id' if kind == 'call' else 'message_id') or data.get('id')
    if not provider_id:
        return False
    provider_id = str(provider_id)
    with closing(connect(env)) as db:
        # The read/merge/upsert is one transaction across concurrent webhook threads.
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT * FROM outbox WHERE kind=? AND provider_id=?', (kind, provider_id)).fetchone()
        merged = json.loads(old['payload']) if old else {}
        at = event_time(data, now)
        # Preserve enrichment arriving late, but do not regress the latest state.
        latest = not old or at >= old['last_event_at']
        for key, value in data.items():
            if value is not None and (latest or key not in merged or key in {'call_dispositions', 'disposition', 'result_code'}):
                merged[key] = value
        state = str(data.get('state') or data.get('call_state') or '').lower()
        # Keep DNC evidence even if a later disposition replaces its field.
        if kind == 'call' and DNC.search(json.dumps([data.get(k) for k in ('call_dispositions', 'disposition', 'result_code', 'result', 'dispositions')])):
            merged['_dnc_disposition'] = True
        line, external, direction = identity(merged, kind, lines(env))
        eligible = True
        if line not in lines(env) or external in (lines(env) | set(DEFAULT_LINES.split(','))) or merged.get('is_internal') is True or not external or direction not in {'inbound', 'outbound'}:
            eligible = False
            if not old and not (kind == 'call' and is_enrichment_state(state)):
                return False
        if kind == 'call':
            record_dnc(db, external, merged, provider_id, now, commit=False)
        hangup = old['hangup_at'] if old else None
        if kind == 'call' and state == 'hangup':
            hangup = hangup or ((parse_timestamp_ms(data.get('date_ended')) or at * 1000) / 1000)
        with db:
            db.execute('''INSERT INTO outbox
              (kind,provider_id,line,external_number,direction,first_seen_at,last_event_state,last_event_at,next_attempt_at,payload,hangup_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,provider_id) DO UPDATE SET
              line=excluded.line, external_number=excluded.external_number, direction=excluded.direction,
              last_event_state=excluded.last_event_state,last_event_at=excluded.last_event_at,
              next_attempt_at=COALESCE(outbox.next_attempt_at,excluded.next_attempt_at),
              payload=excluded.payload,hangup_at=COALESCE(outbox.hangup_at,excluded.hangup_at)''',
              (kind, provider_id, line, external, direction, old['first_seen_at'] if old else now,
               state if latest else old['last_event_state'], at if latest else old['last_event_at'], now if eligible else None,
               json.dumps(merged), hangup))
            raw_line, _, _ = identity(merged, kind)
            if not eligible and raw_line and external and direction in {'inbound', 'outbound'}:
                db.execute("UPDATE outbox SET status='skipped',reason='line_not_eligible' WHERE kind=? AND provider_id=? AND status='pending'", (kind, provider_id))
            # Merge the current identity before expiring sparse events. Persist
            # known DNC numbers before deletion; retain numberless DNC evidence
            # until identity arrives, without pruning it.
            stale = db.execute("SELECT * FROM outbox WHERE status='pending' AND next_attempt_at IS NULL AND first_seen_at < ?", (now - 86400,)).fetchall()
            for candidate in stale:
                payload = json.loads(candidate['payload'])
                if has_dnc(payload):
                    _, number, _ = identity(payload, candidate['kind'])
                    if number:
                        record_dnc(db, number, payload, candidate['provider_id'], now, commit=False)
                    else:
                        continue
                db.execute('DELETE FROM outbox WHERE kind=? AND provider_id=?',
                           (candidate['kind'], candidate['provider_id']))
    return True


# Dialpad reports call duration, total_duration and talk_time in
# milliseconds (https://developers.dialpad.com/docs/call-events). Convert before
# comparing against thresholds or rendering, so a 31 ms blip is never "Connected".
CONNECTED_TALK_SECONDS = 30


def ms_to_seconds(value):
    try:
        return max(0.0, float(value or 0) / 1000)
    except (TypeError, ValueError):
        return 0.0


def human_duration(seconds):
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def outcome(data):
    text = json.dumps([data.get('call_dispositions'), data.get('disposition'), data.get('result_code')]).lower()
    for pattern, label in [('bad number|wrong number', 'Bad Number'), ('not interested', 'Not Interested'), ('callback', 'Callback Scheduled'), ('no answer|no_answer|missed', 'No Answer'), ('voicemail', 'Left Voicemail'), ('busy', 'Busy'), ('connected|answered', 'Connected')]:
        if re.search(pattern, text):
            return label
    if ms_to_seconds(data.get('talk_time')) > CONNECTED_TALK_SECONDS:
        return 'Connected'
    if data.get('voicemail_link') or data.get('voicemail_recording_id') or data.get('voicemail_left'):
        return 'Left Voicemail'
    if data.get('call_missed') or not data.get('date_connected'):
        return 'No Answer'
    return None


def pt_date(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()


def claim(db, row, step, now):
    with db:
        return db.execute("INSERT OR IGNORE INTO crm_writes(kind,provider_id,step,status,written_at) VALUES (?,?,?,'claimed',?)", (row['kind'], row['provider_id'], step, now)).rowcount == 1


def finish(db, row, status, reason=None, next_at=None):
    with db:
        db.execute('UPDATE outbox SET status=?,reason=?,next_attempt_at=?,attempts=attempts+1 WHERE kind=? AND provider_id=?', (status, reason, next_at, row['kind'], row['provider_id']))


def attio_timeout(env):
    return float(env.get('DIALPAD_CRM_LOGGER_ATTIO_TIMEOUT_SECONDS', '20'))


def exception_cause(exc):
    if isinstance(exc, attio.AttioError):
        return f'{type(exc).__name__}:{exc}'
    return type(exc).__name__


def log_write_failure(row, cause):
    print(f"crm_logger write error kind={row['kind']} provider_id={row['provider_id']} cause={cause}", file=sys.stderr)


def campaign_match(data, call_id, env):
    target = data.get('target') or {}
    is_campaign = data.get('campaign_id') or str(data.get('call_center_id') or target.get('id')) == '4720379212242944'
    if not env.get('DIALPAD_POWERDIALER_API_KEY') or not is_campaign:
        return None, None
    from powerdialer_client import PowerDialerClient
    try:
        filters = 'last_call_id=' + call_id
        if data.get('campaign_id'):
            filters += ',campaign_id=' + str(data['campaign_id'])
        matches = [item for item in PowerDialerClient(environ=env).pages('/item', query={'filters': filters}) if str(item.get('last_call_id')) == call_id]
        if len(matches) == 1:
            item = matches[0]
            lead = item.get('lead') or item
            return lead.get('external_id'), item
    except Exception:
        pass
    return None, None


def process(db, row, env, client, now, *, clock=None):
    data = json.loads(row['payload'])
    if row['line'] not in lines(env) or row['external_number'] in (lines(env) | set(DEFAULT_LINES.split(','))) or data.get('is_internal') is True:
        finish(db, row, 'skipped', 'line_not_eligible')
        return
    partial = False
    recap, transcript = {}, ''
    external_id, item = None, None
    if row['kind'] == 'call':
        hangup = row['hangup_at']
        if not hangup or now < hangup + 180:
            return
        fetched = client.get_call(row['provider_id'])
        # Remote data is authoritative for internal/external identity too.
        data.update(fetched)
        line, external, direction = identity(data, 'call', lines(env))
        if line not in lines(env) or external != row['external_number'] or data.get('is_internal') is True or external in (lines(env) | set(DEFAULT_LINES.split(','))):
            finish(db, row, 'skipped', 'identity_changed')
            return
        # Persist a rate reservation before GET so restarts/parallel workers obey 12/min.
        requested_at = clock() if clock else now
        with db:
            db.execute('DELETE FROM recap_requests WHERE requested_at <= ?', (requested_at - 60,))
            reserved = db.execute('INSERT INTO recap_requests SELECT ? WHERE (SELECT COUNT(*) FROM recap_requests) < 12', (requested_at,)).rowcount
        missing = not reserved
        if reserved:
            try:
                recap = client.get_ai_recap(row['provider_id'])
                summary = recap.get('summary')
                missing = not bool(summary.get('content') if isinstance(summary, dict) else summary)
            except Exception:
                missing = True
        try:
            transcript = extract_transcript_text(client.get_transcript(row['provider_id']))
            missing = missing or not transcript
        except Exception:
            missing = True
        record_dnc(db, row['external_number'], data, row['provider_id'], now)
        record_dnc(db, row['external_number'], recap, row['provider_id'], now, 'ai_recap')
        external_id, item = campaign_match(data, row['provider_id'], env)
        if item:
            record_dnc(db, row['external_number'], item, row['provider_id'], now, 'powerdialer')
        if missing and now < hangup + 1800:
            finish(db, row, 'pending', 'enrichment_pending', now + 120)
            return
        partial = missing
    # Dry runs need no Attio reads and never consume write claims.
    dry = enabled(env, 'DIALPAD_CRM_LOGGER_DRY_RUN', True)
    person = None
    timeout = None
    if not dry:
        timeout = attio_timeout(env)
        if external_id:
            person = attio.get_record('people', external_id, timeout=timeout)
            phones = ((person or {}).get('values') or {}).get('phone_numbers') or []
            if row['external_number'] not in {phone(p.get('phone_number') or p.get('original_phone_number')) for p in phones if isinstance(p, dict)}:
                person = None
        if not person:
            people = attio.find_people_by_phone(row['external_number'], limit=2, timeout=timeout)
            if len(people) != 1:
                finish(db, row, 'skipped', 'ambiguous_phone' if people else 'person_not_found')
                return
            person = people[0]
            phones = (person.get('values') or {}).get('phone_numbers') or []
            if row['external_number'] not in {phone(p.get('phone_number') or p.get('original_phone_number')) for p in phones if isinstance(p, dict)}:
                finish(db, row, 'skipped', 'phone_mismatch')
                return
        if not attio.person_record_id(person):
            finish(db, row, 'skipped', 'no_record_id')
            return
    disposition = data.get('call_dispositions') or data.get('disposition') or recap.get('disposition')
    if disposition:
        data['disposition'] = disposition
    label = outcome(data) if row['kind'] == 'call' else None
    duration = human_duration(ms_to_seconds(data.get('duration')))
    title = f"SMS · {row['direction']}" if row['kind'] == 'sms' else f"Call · {row['direction']} · {duration} · {label or 'Unknown'}"
    body = f"Direction: {row['direction']}\nOur line: {row['line']}\n"
    if row['kind'] == 'sms':
        body += str(data.get('text') or data.get('message') or data.get('content') or '')[:1000]
    else:
        summary = recap.get('summary') or {}
        summary = summary.get('content', '') if isinstance(summary, dict) else str(summary)
        clipped = transcript[:20000] + ('\n[transcript truncated]' if len(transcript) > 20000 else '')
        body += f"Duration: {duration}\nOutcome: {label or ''}\nDisposition: {disposition or ''}\nAI recap: {summary}\nTranscript:\n{clipped}\n"
        body += '\n'.join(entry['url'] for entry in recording_section(data)['urls'])
    body += f"\nDialpad {row['kind']} id: {row['provider_id']}"
    activity_at = event_time(data, row['last_event_at'])
    if row['kind'] == 'call':
        activity_at = (parse_timestamp_ms(data.get('date_started') or data.get('date_ended')) or activity_at * 1000) / 1000
    values = {'last_outreach_at': pt_date(activity_at), 'last_outreach_channel': 'Phone' if row['kind'] == 'call' else 'SMS'}
    if label:
        values['call_outcome'] = label
    if dry:
        path = Path(env.get('DIALPAD_CRM_LOGGER_DRY_RUN_LOG', '~/niemand/logs/crm_logger-dry-run.jsonl')).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as stream:
            stream.write(json.dumps({'kind': row['kind'], 'provider_id': row['provider_id'], 'external_number': row['external_number'], 'title': title, 'body': body, 'deal_values': values, 'increment_outreach_attempt_count': row['direction'] == 'outbound'}) + '\n')
        finish(db, row, 'pending', 'dry_run', now + 120)
        return
    if claim(db, row, 'note', now):
        try:
            note_id = attio.create_person_note(person, body, title=title, full_content=True, timeout=timeout)
        except attio.AttioError as exc:
            if str(exc) != 'network':
                raise
            marker = f"Dialpad {row['kind']} id: {row['provider_id']}"
            note_id = attio.find_person_note_id(person, marker, timeout=timeout)
            if not note_id:
                raise
        if not note_id:
            raise RuntimeError('note_write_failed')
        with db:
            db.execute("UPDATE crm_writes SET status='done',attio_note_id=? WHERE kind=? AND provider_id=? AND step='note'", (str(note_id), row['kind'], row['provider_id']))
    note = db.execute("SELECT status FROM crm_writes WHERE kind=? AND provider_id=? AND step='note'", (row['kind'], row['provider_id'])).fetchone()
    if note['status'] != 'done':
        log_write_failure(row, 'note_write_uncertain')
        finish(db, row, 'error', 'note_write_uncertain')
        return
    deal = attio.open_deal_for_person(person, timeout=timeout)
    if deal and claim(db, row, 'deal', now):
        if row['direction'] == 'outbound':
            current = (deal.get('values') or {}).get('outreach_attempt_count') or []
            values['outreach_attempt_count'] = float(current[0].get('value') or 0) + 1 if current else 1
        deal_id = deal['id']['record_id']
        attio.update_deal_values(deal_id, values, timeout=timeout)
        with db:
            db.execute("UPDATE crm_writes SET status='done',deal_id=? WHERE kind=? AND provider_id=? AND step='deal'", (deal_id, row['kind'], row['provider_id']))
    uncertain = db.execute("SELECT 1 FROM crm_writes WHERE kind=? AND provider_id=? AND status!='done'", (row['kind'], row['provider_id'])).fetchone()
    finish(db, row, 'error' if uncertain else ('partial' if partial else 'done'), 'write_uncertain' if uncertain else ('enrichment_unavailable' if partial else None))


def drain(*, limit=50, environ=None, client=None, now=None):
    env = os.environ if environ is None else environ
    if not enabled(env, 'DIALPAD_CRM_LOGGER_ENABLED'):
        return 0
    clock = time.time if now is None else lambda: now
    now = clock()
    try:
        with closing(connect(env)) as db:
            # Serialize drain processes, including read/modify/write deal counters.
            lock_path = db_path(env).with_suffix('.lock')
            import fcntl
            with lock_path.open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return 0
                rows = db.execute("SELECT * FROM outbox WHERE status='pending' AND next_attempt_at<=? ORDER BY first_seen_at LIMIT ?", (now, limit)).fetchall()
                for row in rows:
                    try:
                        process(db, row, env, client or DialpadCallsClient(environ=env), clock(), clock=clock)
                    except Exception as exc:
                        log_write_failure(row, exception_cause(exc))
                        claimed = db.execute("SELECT 1 FROM crm_writes WHERE kind=? AND provider_id=? AND status!='done'", (row['kind'], row['provider_id'])).fetchone()
                        finish(db, row, 'error' if claimed else 'pending', 'write_uncertain' if claimed else 'fetch_failed', now + 120)
                return len(rows)
    except (OSError, sqlite3.Error):
        return 0


def backfill(since, *, dry_run=True, environ=None):
    from call_sqlite import resolve_db_path
    env = os.environ if environ is None else environ
    cutoff = parse_timestamp_ms(since)
    if cutoff is None:
        raise ValueError('invalid --since')
    source = Path(env.get('DIALPAD_CALLS_DB', str(resolve_db_path()))).expanduser().resolve()
    count = 0
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as calls, closing(connect(env)) as db:
        calls.row_factory = sqlite3.Row
        for row in calls.execute('SELECT * FROM calls WHERE date_started>=?', (cutoff,)):
            if db.execute("SELECT 1 FROM crm_writes WHERE kind='call' AND provider_id=?", (row['call_id'],)).fetchone():
                continue
            data = json.loads(row['raw_payload'] or '{}')
            for key, value in dict(row).items():
                if value is not None and key != 'raw_payload':
                    data.setdefault(key, value)
            data.setdefault('internal_number', row['to_number'] if row['direction'] == 'inbound' else row['from_number'])
            data.setdefault('external_number', row['contact_number'])
            if row['date_ended']:
                data['state'] = data['call_state'] = 'hangup'
            line, external, _ = identity(data, 'call', lines(env))
            if line not in lines(env) or external in (lines(env) | set(DEFAULT_LINES.split(','))) or data.get('is_internal'):
                continue
            if dry_run:
                print(json.dumps({'would_enqueue': row['call_id']}))
            else:
                enqueue('call', data, environ=env)
            count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init')
    worker = commands.add_parser('drain')
    worker.add_argument('--limit', type=int, default=50)
    fill = commands.add_parser('backfill')
    fill.add_argument('--since', required=True)
    fill.add_argument('--dry-run', action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    if args.command == 'init':
        with closing(connect(os.environ)):
            pass
    elif args.command == 'drain':
        drain(limit=args.limit)
    else:
        backfill(args.since, dry_run=args.dry_run)


if __name__ == '__main__':
    main()
