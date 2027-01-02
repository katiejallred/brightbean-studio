# Scheduled threaded replies

Inbox → **Scheduled replies** opens the queue. Schedule from an inbox comment,
an existing reply draft, or directly using a platform-native parent ID and
optional URL. A native ID is required: a public permalink is not a substitute.
The web picker uses the configured workspace timezone (the same timezone used
by the composer/calendar), and times are stored as timezone-aware UTC instants.

## MCP

- `schedule_reply`: account ID, native parent ID, body, scheduled_at (ISO 8601
  UTC); optional parent URL, author username and text snapshot.
- `schedule_reply_draft`: existing inbox draft ID or queue reply ID + time.
- `list_scheduled_replies`: optional account/status/order, limit (1–100),
  cursor; returns next_cursor, queue IDs, parent details, state and warnings.
- `cancel_scheduled_reply`: queue reply ID; returns it to draft.
- `edit_scheduled_reply`: queue reply ID, new body/time or action send_now/retry.

List requires use_inbox; approval and mutations require reply_from_inbox and
publish_directly. API-key account allowlists apply to every operation.

## Delivery and safety

The existing publisher polls the separate queue on every cycle. Claims and
account cooldowns are committed before network calls. A default 60-second
per-account cooldown (minimum 30) is configurable through
`SCHEDULED_REPLY_SPACING_SECONDS`. Send now queues a due reply, respecting
the same cooldown. The standalone post scheduler is unchanged.

Threads, Facebook, Instagram, Instagram Login, and YouTube have direct comment
reply adapters. Inbox items requiring a different parent are rejected rather
than silently retargeted. DMs and other platforms are unsupported. Threads
uses its reply_to_id container/publish flow; a permalink is fetched best
effort after confirmation.

Rate-limit responses keep rows scheduled; Retry-After/reset takes precedence,
otherwise the publisher uses known writes or bounded exponential backoff.
Cooldowns persist for the entire account across process restarts. Threads'
15-write/24-hour threshold is an advisory estimate of known Studio writes
(including scheduled posts and replies); writes outside Studio are not visible,
and the platform response is authoritative.

Timeouts, missing IDs, 5xx errors and abandoned claims are treated as
unconfirmed sends. Threads reconciliation looks for a matching direct reply
from the account. If not positively confirmed, the queue flags the delivery
as unconfirmed and prohibits retries, edits and identical resubmissions.
Never infer successful non-delivery from a missing reply in a potentially
incomplete API listing. Confirm the actual platform thread before deciding
what to do with such a row.

## Release

Apply Django migrations before starting the updated web application and
publisher. The queue adds two tables and a scheduled choice to inbox reply
status, without modifying the standalone post scheduler schema.
