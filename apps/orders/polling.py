"""Cursor and feed primitives for the read-only order polling API.

Two different cursors share one signed token format but are *not*
interchangeable:

``watermark``
    A persistent, monotonic high-water mark owned by the client. It records
    the newest ``(updated_at, pk)`` pair from the last **completed** cycle.
    A new cycle starts ``OVERLAP_SECONDS`` before it so an update that
    committed while the previous cycle was running is never missed.

``cursor`` (page cursor)
    A position *inside* the current cycle. It is the exact
    ``(updated_at, pk)`` of the last row already returned, and pagination
    resumes strictly after it. The overlap is never applied to this cursor,
    otherwise every page would re-read the tail of the previous one.

The token is signed (Django's ``TimestampSigner``) so a client cannot craft
a position that skips rows, and the signature timestamp provides the 24-hour
expiry. The payload also carries its kind, so a page cursor cannot be
mistaken for a watermark (or vice versa).

Ordering is always ``(updated_at, pk)`` ascending. The PK tie-breaker makes
the order total and stable even when two rows share a timestamp, which is
what guarantees that strict ``>`` pagination neither repeats nor skips a row.
"""

import math
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core import signing
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Order


CURSOR_VERSION = 1
CURSOR_SALT = 'orders.polling.cursor.v1'
CURSOR_MAX_AGE_SECONDS = 24 * 60 * 60

# Re-scan window applied at the start of a cycle (never to a page cursor).
#
# D8: ``updated_at`` is assigned by auto_now when the INSERT/UPDATE statement
# runs, which can be a whole transaction before that transaction commits.  If
# every cycle advanced the watermark past ``updated_at + OVERLAP_SECONDS``
# while the transaction was still open, the row would commit behind the scan
# floor and never be delivered.  Five minutes is the chosen mitigation window
# for the current checkout and POS transaction paths.  Actual production
# transaction durations have not been measured, so this value is not a proven
# upper bound.
#
# This is a mitigation, not a guarantee: a transaction that stays open longer
# than the overlap can still commit a row behind the floor, and that row is
# then missed by the live feed until the page is reloaded or the row changes
# again.  Bounding transaction duration is a separate deployment concern.
#
# The overlap intentionally makes every cycle re-read rows updated inside the
# window, so the server sends the same row more than once.  Client-side
# deduplication (``seen``/``notified`` in static/js/order_feed.js) must keep
# suppressing duplicate inserts and notifications; it is part of the contract.
OVERLAP_SECONDS = 300

# Bounded batch size and the number of batches a single cycle may use before
# the client must resynchronise by reloading the page.
BATCH_SIZE = 200
MAX_BATCHES = 20

# A cursor timestamp a little in the future is tolerated (clock adjustment),
# anything further ahead is rejected as invalid.
FUTURE_SKEW_SECONDS = 60

# How old a page-render boundary may be before it is clamped to "now".
PAGE_RENDER_WINDOW_SECONDS = 15 * 60

KIND_WATERMARK = 'w'
KIND_PAGE = 'p'


class CursorError(ValueError):
    """Malformed, expired, or out-of-bounds cursor/watermark token."""


def _encode(kind, updated_at, pk):
    """Serialize one ``(updated_at, pk)`` position as a signed token."""
    payload = {
        'v': CURSOR_VERSION,
        'k': kind,
        # ISO 8601 with microseconds round-trips the DB value exactly; an
        # epoch float could lose a microsecond and re-read/skip a row.
        't': updated_at.astimezone(dt_timezone.utc).isoformat(
            timespec='microseconds'
        ),
        'p': int(pk),
    }
    return signing.dumps(payload, salt=CURSOR_SALT, compress=True)


def encode_watermark(updated_at, pk):
    return _encode(KIND_WATERMARK, updated_at, pk)


def encode_page_cursor(updated_at, pk):
    return _encode(KIND_PAGE, updated_at, pk)


def decode_cursor(token, expected_kind):
    """Validate and decode a token, returning ``(aware datetime, pk)``.

    Raises ``CursorError`` for a malformed signature, an expired signature,
    an unknown version/kind, a non-numeric or future timestamp, or a page
    cursor position older than the 24-hour window.

    The 24-hour lifetime belongs to the *signed token* and is enforced by
    ``signing.loads(max_age=...)``. It is deliberately not applied to the
    timestamp inside a watermark: a watermark is minted from a row's
    ``updated_at``, which can be days old on a quiet day even though the
    token itself was issued seconds ago. Rejecting it would make a freshly
    created baseline unusable (and would stay unusable until an order
    changes). A page cursor is different — it is a position inside a cycle
    that just started, so one older than the token window is stale.
    """
    if not isinstance(token, str) or not token or len(token) > 1024:
        raise CursorError('malformed cursor')

    try:
        payload = signing.loads(
            token, salt=CURSOR_SALT, max_age=CURSOR_MAX_AGE_SECONDS,
        )
    except signing.SignatureExpired:
        raise CursorError('cursor expired') from None
    except signing.BadSignature:
        raise CursorError('malformed cursor') from None

    if not isinstance(payload, dict):
        raise CursorError('malformed cursor')
    if payload.get('v') != CURSOR_VERSION:
        raise CursorError('unsupported cursor version')
    if payload.get('k') != expected_kind:
        raise CursorError('wrong cursor kind')

    pk = payload.get('p')
    if isinstance(pk, bool) or not isinstance(pk, int) or pk < 0:
        raise CursorError('malformed cursor position')

    raw_ts = payload.get('t')
    if not isinstance(raw_ts, str):
        raise CursorError('malformed cursor timestamp')
    try:
        updated_at = parse_datetime(raw_ts)
    except (TypeError, ValueError):
        raise CursorError('malformed cursor timestamp') from None
    if updated_at is None or timezone.is_naive(updated_at):
        raise CursorError('malformed cursor timestamp')
    updated_at = updated_at.astimezone(dt_timezone.utc)

    now = timezone.now()
    if updated_at > now + timedelta(seconds=FUTURE_SKEW_SECONDS):
        raise CursorError('cursor timestamp is in the future')
    if (
        expected_kind == KIND_PAGE
        and updated_at < now - timedelta(seconds=CURSOR_MAX_AGE_SECONDS)
    ):
        raise CursorError('cursor position expired')
    return updated_at, pk


def fetch_batch(start_updated_at, start_pk, limit=BATCH_SIZE):
    """Return up to ``limit + 1`` rows strictly after the given position.

    The extra row is what tells the view whether another batch exists,
    without a second ``COUNT(*)`` query.

    C9: ``queue_number`` is selected as a plain column and ``item_count`` is
    annotated with the same ``Count('items', distinct=True)`` expression
    the order-list view uses, so a polled row carries the same fields the
    Stage 1 ``new_order`` broadcast did. The annotation groups by the
    selected base-table columns (one row per order), so it cannot duplicate
    or reorder rows — the keyset predicate and ordering are untouched.
    """
    position = Q(updated_at__gt=start_updated_at) | Q(
        updated_at=start_updated_at, pk__gt=start_pk,
    )
    return list(
        Order.objects
        .annotate(item_count=Count('items', distinct=True))
        .filter(position)
        .order_by('updated_at', 'pk')
        .values(
            'pk', 'order_number', 'queue_number', 'customer_name',
            'table_number', 'order_type', 'status', 'is_paid',
            'payment_method', 'gcash_status', 'total', 'created_at',
            'updated_at', 'item_count',
        )[:limit + 1]
    )


def serialize_row(row):
    """Convert one ``values()`` row into the polling wire format."""
    return {
        'order_id': row['pk'],
        'order_number': row['order_number'],
        # C9: null only for legacy rows that pre-date the field; the client
        # falls back to order_number for those (same contract as Stage 1).
        'queue_number': row['queue_number'],
        'customer_name': row['customer_name'],
        'table_number': row['table_number'],
        'order_type': row['order_type'],
        'order_type_display': dict(Order.ORDER_TYPE_CHOICES).get(
            row['order_type'], row['order_type']
        ),
        'status': row['status'],
        'is_paid': row['is_paid'],
        'payment_method': row['payment_method'],
        'gcash_status': row['gcash_status'],
        'total': str(row['total']),
        # C9: Count() never returns null — an order without items is 0.
        'item_count': row['item_count'],
        'created_at_ts': row['created_at'].timestamp(),
        'updated_at_ts': row['updated_at'].timestamp(),
    }


def advance_watermark(watermark_updated_at, watermark_pk, last_row):
    """Return the next watermark position, never moving backwards.

    Called only when a cycle is complete (``has_more`` is false). The overlap
    means the final row may be older than the incoming watermark, so the two
    pairs are compared as ``(updated_at, pk)`` tuples and the lexicographically
    greater pair is returned — either the incoming watermark or the final
    row's pair, never a component-wise mix of the two (a mixed pair need not
    be a real position). Letting the position regress would make every
    subsequent cycle scan an ever-older window.
    """
    if last_row is None:
        return watermark_updated_at, watermark_pk
    if (last_row['updated_at'], last_row['pk']) > (
            watermark_updated_at, watermark_pk):
        return last_row['updated_at'], last_row['pk']
    return watermark_updated_at, watermark_pk


def parse_page_timestamp(raw):
    """Parse the page-render boundary as ISO 8601 or epoch seconds.

    Returns an aware datetime, or ``None`` when the value is absent/invalid.
    """
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None

    parsed = None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        try:
            parsed = parse_datetime(raw)
        except (TypeError, ValueError):
            return None
    else:
        if not math.isfinite(seconds):
            return None
        try:
            parsed = datetime.fromtimestamp(seconds, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    if parsed is None or timezone.is_naive(parsed):
        return None
    return parsed.astimezone(dt_timezone.utc)
