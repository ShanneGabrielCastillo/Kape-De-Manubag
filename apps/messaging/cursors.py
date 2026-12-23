"""Signed message-position cursors for polling and read acknowledgements.

A cursor encodes one real ``(created_at, pk)`` message position. It is signed
with Django's signing framework and bound to the conversation, the viewer's
user id, and the viewer scope (customer or staff), so a cursor minted for one
viewer cannot be replayed by another viewer or against another conversation.
"""
from datetime import timezone as dt_timezone

from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_datetime

CURSOR_VERSION = 1
CURSOR_SALT = 'messaging.position_cursor.v1'
SCOPE_CUSTOMER = 'c'
SCOPE_STAFF = 's'
PURPOSE_POLL = 'poll'
PURPOSE_READ = 'read'


class CursorError(ValueError):
    """Malformed, forged, or out-of-scope message cursor."""


def encode_cursor(scope, conversation_id, viewer_id, created_at, pk, purpose):
    if purpose not in (PURPOSE_POLL, PURPOSE_READ):
        raise ValueError('invalid cursor purpose')
    payload = {
        'v': CURSOR_VERSION,
        'k': 'm',
        's': scope,
        'c': int(conversation_id),
        'u': int(viewer_id),
        'purpose': purpose,
        't': created_at.astimezone(dt_timezone.utc).isoformat(
            timespec='microseconds'
        ),
        'p': int(pk),
    }
    return signing.dumps(payload, salt=CURSOR_SALT, compress=True)


def decode_cursor(token, *, conversation_id, viewer_id, scope, purpose):
    """Return ``(created_at, pk)`` for a valid cursor, or raise CursorError."""
    if not isinstance(token, str) or not token or len(token) > 1024:
        raise CursorError('malformed cursor')
    try:
        payload = signing.loads(token, salt=CURSOR_SALT)
    except signing.BadSignature:
        raise CursorError('malformed cursor') from None
    if not isinstance(payload, dict):
        raise CursorError('malformed cursor')
    if payload.get('v') != CURSOR_VERSION or payload.get('k') != 'm':
        raise CursorError('unsupported cursor')
    if payload.get('purpose') != purpose:
        raise CursorError('cursor purpose mismatch')
    if payload.get('s') != scope:
        raise CursorError('cursor scope mismatch')
    try:
        conv_id = int(payload.get('c'))
        user_id = int(payload.get('u'))
    except (TypeError, ValueError):
        raise CursorError('malformed cursor') from None
    if conv_id != int(conversation_id) or user_id != int(viewer_id):
        raise CursorError('cursor audience mismatch')
    pk = payload.get('p')
    if isinstance(pk, bool) or not isinstance(pk, int) or pk < 0:
        raise CursorError('malformed cursor position')
    raw_ts = payload.get('t')
    if not isinstance(raw_ts, str):
        raise CursorError('malformed cursor timestamp')
    try:
        at = parse_datetime(raw_ts)
    except (TypeError, ValueError):
        raise CursorError('malformed cursor timestamp') from None
    if at is None or timezone.is_naive(at):
        raise CursorError('malformed cursor timestamp')
    return at.astimezone(dt_timezone.utc), pk
