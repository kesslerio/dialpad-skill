# Dialpad → Attio activity logger

`scripts/crm_logger.py` records calls and SMS on Juan (+15612880743), sales
(+14155201316), support (+14159917155), and toll-free (+18332974273). Override
that list with `DIALPAD_CRM_LOGGER_LINES` (comma-separated E.164). Other lines,
internal calls, and contacts whose number is one of our configured/default lines
are excluded. This worker never sends calls or SMS.

The webhook stores observations in a local SQLite outbox after acknowledging the
provider. Intake performs no network I/O. Sparse call events merge by call id;
SMS uses the provider message id. Enrichment arriving before identity is stored
as pending with no worker eligibility; identity later unlocks processing. Intake
prunes identity-less pending rows older than 24 hours. DNC markers without a
number are retained until identity arrives and are never pruned; known numbers
enter `dnc_events` before cleanup.
Incoming events merge before orphan cleanup. The worker waits for a hangup observation and
three minutes before fetching the call, AI recap, transcript, and recording links
through the existing GET-only call client. Missing recap/transcript is retried
every two minutes until 30 minutes after hangup; then the note is written and the
outbox marked `partial`. A missing call itself continues to retry. Recap requests
are limited to 12 per rolling minute across processes using database reservations.

The person match is an exact E.164 lookup, limited to two results: zero means
`person_not_found`, multiple means `ambiguous_phone`, and the returned person's
stored phone is checked independently. Campaign calls can prefer a LeadListItem's
lead `external_id` as the Attio person record id when `last_call_id` exactly matches.
The fetched person's phones must also contain the dialed number; otherwise the
normal ambiguity-guarded phone lookup runs. The optional lookup uses the Power Dialer key and falls back to phone matching
on failure. Call data always uses the ordinary Dialpad key.

Each activity creates a person note with direction and our line. Call notes also
include duration, outcome/disposition, recap, transcript (20,000 characters plus a
truncation marker), recording links, and provider id. SMS bodies are clipped to
1,000 characters. No `do_not_call` attribute is created or updated.

The most recently updated linked deal outside Won/Lost receives
`last_outreach_at` (America/Los_Angeles date, `YYYY-MM-DD`) and
`last_outreach_channel` (`Phone` or `SMS`). Outbound activity increments
`outreach_attempt_count`; inbound activity leaves it unchanged. Calls can update
`call_outcome` to No Answer, Left Voicemail, Connected, Busy, Bad Number,
Callback Scheduled, or Not Interested. Disposition takes priority over call facts.
SMS leaves call outcome unchanged. If there is no open deal, only the note is
written. Notes without an unambiguous person match are skipped; people and deals
are never created.

## Configuration and enabling

| Environment variable | Default / purpose |
| --- | --- |
| `DIALPAD_CRM_LOGGER_ENABLED` | `false`; worker does no remote reads or writes when disabled |
| `DIALPAD_CRM_LOGGER_DRY_RUN` | `true`; writes intended operations to JSONL, no Attio reads/writes or write claims |
| `DIALPAD_CRM_LOGGER_DRY_RUN_LOG` | `~/niemand/logs/crm_logger-dry-run.jsonl` |
| `DIALPAD_CRM_LOGGER_DB` | `~/niemand/logs/crm_logger.db`; shared default with Stream A's scrub |
| `DIALPAD_CRM_LOGGER_LINES` | Four default lines above |
| `DIALPAD_CRM_LOGGER_ATTIO_TIMEOUT_SECONDS` | `20`; Attio timeout for logger reads/writes. The webhook adapter default remains `ATTIO_HTTP_TIMEOUT_SECONDS` (2.5 seconds) |
| `DIALPAD_API_KEY` | Existing GET-only call-client credential |
| `ATTIO_API_KEY` | Shared Attio adapter credential |
| `DIALPAD_POWERDIALER_API_KEY` | Optional campaign identity lookup only |
| `DIALPAD_CALLS_DB` | Existing call-history database, used for backfill |

Before the first scrub, create the local DB and tables (idempotent, no network):

```sh
python3 scripts/crm_logger.py init
```

A missing/unreadable DB or missing `dnc_events` table fails the scrub closed.
Use the same `DIALPAD_CRM_LOGGER_DB` in both services if overriding the default.

Start with `DIALPAD_CRM_LOGGER_ENABLED=true` and leave dry run enabled:

```sh
python3 scripts/crm_logger.py drain --limit 50
```

Review the local JSONL (contains customer content and recording URLs; protect it
like the call/SMS databases). Then set `DIALPAD_CRM_LOGGER_DRY_RUN=false` to enable
Attio writes. Dry runs keep entries pending and don't consume permanent write
claims, so the same entries can be written after enabling live mode.

The provided `systemd/dialpad-crm-logger.service` and `.timer` are user-unit
examples, not installed by this change. Adjust their checkout path and create
`~/.config/dialpad/crm-logger.env` with the configuration before installing them.
The service uses a private umask; the timer runs every two minutes. Set an equally
restrictive umask for the webhook and manual invocations. Keep the existing
inbound-SMS writeback flag off if you want only this logger's SMS notes; its
separate legacy behavior and dedupe ledger are unchanged.

## Idempotency and recovery

`outbox` is keyed by `(kind, provider_id)`. `crm_writes` has independent permanent
`note` and `deal` claims, committed **before** a remote write. Claims are never
released: a timeout or crash might mean Attio accepted the request. After a
note-write transport failure, the worker performs one read-only lookup for the
note containing that activity's exact Dialpad provider-id marker line and adopts
that existing note when present; it never re-posts the note. Otherwise the entry
is `error`/`write_uncertain` and requires operator reconciliation with Attio;
blind retries cannot duplicate notes or double-apply counters. If the state DB or
claim is unavailable, no write occurs. A process lock serializes drains and deal
counter reads/updates for this DB. Other applications editing the same counter
are outside that lock, so coordinate those writers.

Errors before write claims retry; terminal entries are not reopened by webhook
replays. Local DNC evidence is still ingested on every call event, including late
dispositions after a completed note. `dnc_events` holds DNC-like dispositions and
`call:dnc` results regardless of enable/dry-run settings. Fetched recap/campaign
results also contribute when the worker runs. Disabled mode does not fetch remote
DNC evidence. Stream A always reads this table as `logged_dnc`, using the shared default path
or `DIALPAD_CRM_LOGGER_DB`.

Backfill previews are local and dry-run by default:

```sh
python3 scripts/crm_logger.py backfill --since 2026-12-01T00:00:00Z --dry-run
python3 scripts/crm_logger.py backfill --since 2026-12-01T00:00:00Z --no-dry-run
```

Backfill reads `calls.db` in read-only mode, excludes calls already represented in
`crm_writes`, and queues scoped calls. Enqueue is still idempotent. No provider or
Attio requests occur during backfill. Historical rows need a hangup/end timestamp
to become eligible for call processing.
