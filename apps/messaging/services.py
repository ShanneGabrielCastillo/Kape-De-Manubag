"""Transactional messaging services (Phase 5).

Every write validates the body server-side, derives the sender and sender role
from the authenticated account, and runs inside one transaction together with
the conversation activity update and (for customers) the rate-limit claim.
"""
import math
import time
from datetime import timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from apps.audit.services import log_action

from . import cursors
from .cursors import CursorError
from .models import (
    Conversation, ConversationStatusHistory, Message, MessageRateLimitSlot,
    StaffMessageRateLimitSlot,
)
from .notifications import (
    create_staff_reply_notification, dispatch_notification_after_commit,
)

DEFAULT_MAX_LENGTH = 2000
DEFAULT_RATE_LIMIT = 20
DEFAULT_RATE_WINDOW_SECONDS = 60
DEFAULT_STAFF_RATE_LIMIT = 60
DEFAULT_STAFF_RATE_WINDOW_SECONDS = 60
POLL_LIMIT = 50


class MessageValidationError(ValueError):
    """The submitted message body is missing, blank, or too long."""


class RateLimited(Exception):
    """This customer has reached the message rate limit for the window."""

    def __init__(self, retry_after=60):
        self.retry_after = retry_after
        super().__init__('Too many messages. Please wait and try again.')


class ConversationClosed(Exception):
    """The target conversation is closed and cannot accept messages."""

    def __init__(self, conversation):
        self.conversation = conversation
        super().__init__('Conversation is closed.')


def max_message_length():
    return int(getattr(settings, 'CHAT_MESSAGE_MAX_LENGTH', DEFAULT_MAX_LENGTH))


def rate_limit_max():
    return int(getattr(settings, 'CHAT_MESSAGE_RATE_LIMIT', DEFAULT_RATE_LIMIT))


def rate_window_seconds():
    return int(getattr(settings, 'CHAT_MESSAGE_RATE_WINDOW', DEFAULT_RATE_WINDOW_SECONDS))


def staff_rate_limit_max():
    return int(getattr(settings, 'CHAT_STAFF_MESSAGE_RATE_LIMIT', DEFAULT_STAFF_RATE_LIMIT))


def staff_rate_window_seconds():
    return int(getattr(settings, 'CHAT_STAFF_MESSAGE_RATE_WINDOW', DEFAULT_STAFF_RATE_WINDOW_SECONDS))


# ── Audit trail (Phase 6 Step 2) ───────────────────────────────────────────────
# These helpers wrap ``log_action`` so every messaging audit row is written the
# same way: the authenticated actor, the affected Conversation/Message object,
# and a minimal ``conversation=<id>`` detail.  Message bodies, recipient names,
# phone numbers, addresses and email addresses are never recorded — the object
# snapshot is ``Message #<pk> (<role>)`` / ``Conversation with customer #<id>``
# only.  Every call site registers these through ``transaction.on_commit`` so
# a rolled-back send never leaves an audit row and a failed audit write (the
# service is best-effort) can never abort the message insert.
def _audit_conversation_created(customer, conversation):
    log_action(customer, 'messaging.conversation_created', conversation)


def _audit_customer_message_sent(customer, message):
    log_action(
        customer, 'messaging.customer_message_sent', message,
        detail=f'conversation={message.conversation_id}',
    )


def _audit_staff_message_sent(staff, message):
    log_action(
        staff, 'messaging.staff_message_sent', message,
        detail=f'conversation={message.conversation_id}',
    )


def _audit_conversation_closed(staff, conversation):
    log_action(
        staff, 'messaging.conversation_closed', conversation,
        detail=f'conversation={conversation.pk}',
    )


def _audit_conversation_reopened(staff, conversation):
    log_action(
        staff, 'messaging.conversation_reopened', conversation,
        detail=f'conversation={conversation.pk}',
    )



def validate_message_body(raw):
    """Return the trimmed message body, or raise MessageValidationError."""
    if not isinstance(raw, str):
        raise MessageValidationError('Message must be text.')
    body = raw.strip()
    if not body:
        raise MessageValidationError('Message cannot be empty.')
    limit = max_message_length()
    if len(body) > limit:
        raise MessageValidationError(
            f'Message must be at most {limit:,} characters.'
        )
    return body


def _claim_rate_limit(customer, now):
    """Atomically claim one rolling-window send slot, or raise RateLimited.

    Must be called inside transaction.atomic(): a later failure rolls the
    claim back, so a failed send never consumes quota. Each slot is claimed
    with a single conditional UPDATE, so concurrent requests on PostgreSQL or
    SQLite cannot both claim the same slot and the rolling-window limit of 20
    messages per 60 seconds cannot be exceeded.
    """
    limit = rate_limit_max()
    window = rate_window_seconds()
    cutoff = now - timedelta(seconds=window)

    existing = set(
        MessageRateLimitSlot.objects.filter(customer=customer)
        .values_list('slot_index', flat=True)
    )
    missing = [index for index in range(limit) if index not in existing]
    for index in missing:
        MessageRateLimitSlot.objects.get_or_create(
            customer=customer, slot_index=index,
        )

    slots = list(
        MessageRateLimitSlot.objects.filter(customer=customer)
        .order_by('slot_index')
    )
    for slot in slots[:limit]:
        updated = MessageRateLimitSlot.objects.filter(pk=slot.pk).filter(
            Q(used_at__isnull=True) | Q(used_at__lte=cutoff)
        ).update(used_at=now)
        if updated:
            return

    used_times = [
        slot.used_at for slot in slots[:limit] if slot.used_at is not None
    ]
    if used_times:
        retry_after = max(
            1, int(math.ceil((min(used_times) + timedelta(seconds=window) - now).total_seconds()))
        )
    else:
        retry_after = window
    raise RateLimited(retry_after=retry_after)


def _touch_conversation(conversation, message):
    """Advance last_message_at monotonically to the new message timestamp."""
    created = message.created_at
    Conversation.objects.filter(pk=conversation.pk).filter(
        Q(last_message_at__isnull=True) | Q(last_message_at__lt=created)
    ).update(last_message_at=created)
    if conversation.last_message_at is None or conversation.last_message_at < created:
        conversation.last_message_at = created


def _is_sqlite_lock_error(exc):
    message = str(exc).lower()
    return connection.vendor == 'sqlite' and (
        'database is locked' in message
        or 'database table is locked' in message
        or 'database is busy' in message
        or 'sqlite_busy' in message
    )


def _is_status_version_conflict(exc):
    """True only for the status-history (conversation, version) UNIQUE clash.

    SQLite ignores ``select_for_update``, so two concurrent transitions can
    both try to write the same next status_version. On SQLite this surfaces as
    a table-specific UNIQUE constraint message. On PostgreSQL the row lock
    normally prevents the clash, but the named constraint is still matched so
    the same retry path applies if it ever appears. Unrelated integrity errors
    are not matched and must propagate.
    """
    message = str(exc).lower()
    if 'msg_status_unique_version' in message:
        return True
    return (
        connection.vendor == 'sqlite'
        and 'unique constraint failed' in message
        and 'conversationstatushistory' in message
        and 'conversation_id' in message
        and 'status_version' in message
    )


def send_customer_message(customer, raw_body):
    """Validate and create a customer message.

    The conversation is created lazily, only when the first valid message is
    sent, and atomically with that message. A rejected or failed send never
    leaves an empty conversation behind.

    On PostgreSQL, ``select_for_update`` serialises concurrent sends per
    customer and the conditional rate-limit UPDATE is atomic. SQLite ignores
    ``select_for_update`` and may surface a transient table lock under real
    concurrency, so that specific error is retried (the rolled-back attempt
    created nothing).
    """
    from apps.accounts.models import CustomUser

    for attempt in range(50):
        now = timezone.now()
        try:
            with transaction.atomic():
                # Serialise conversation creation / message ordering per customer.
                CustomUser.objects.select_for_update().get(pk=customer.pk)

                conversation = Conversation.objects.select_for_update().filter(
                    customer=customer,
                ).first()
                if conversation is not None:
                    # Check closed state only after locking the conversation and
                    # before claiming a rate-limit slot, so a rejected send never
                    # consumes quota.
                    if conversation.is_closed:
                        raise ConversationClosed(conversation)

                # Validate only after the closed-state check so a closed send
                # always returns conversation_closed, even for a bad body.
                body = validate_message_body(raw_body)
                _claim_rate_limit(customer, now)

                created_conversation = conversation is None
                if created_conversation:
                    conversation = Conversation.objects.create(
                        customer=customer, last_message_at=now,
                    )

                message = Message.objects.create(
                    conversation=conversation,
                    sender=customer,
                    sender_role=Message.ROLE_CUSTOMER,
                    body=body,
                )
                _touch_conversation(conversation, message)
                if created_conversation:
                    transaction.on_commit(
                        lambda c=conversation: _audit_conversation_created(customer, c)
                    )
                transaction.on_commit(
                    lambda m=message: _audit_customer_message_sent(customer, m)
                )
                return conversation, message
        except OperationalError as exc:
            if _is_sqlite_lock_error(exc) and attempt < 49:
                time.sleep(0.01)
                continue
            raise


def _claim_staff_rate_limit(staff, now):
    """Atomically claim one rolling-window send slot for a staff sender.

    Structurally identical to ``_claim_rate_limit`` but operates on
    ``StaffMessageRateLimitSlot`` rows keyed by ``staff``, so the two
    counters are completely independent.  Must be called inside
    ``transaction.atomic()``: a later failure rolls the claim back so a
    failed send never consumes quota.
    """
    limit = staff_rate_limit_max()
    window = staff_rate_window_seconds()
    cutoff = now - timedelta(seconds=window)

    existing = set(
        StaffMessageRateLimitSlot.objects.filter(staff=staff)
        .values_list('slot_index', flat=True)
    )
    missing = [index for index in range(limit) if index not in existing]
    for index in missing:
        StaffMessageRateLimitSlot.objects.get_or_create(
            staff=staff, slot_index=index,
        )

    slots = list(
        StaffMessageRateLimitSlot.objects.filter(staff=staff)
        .order_by('slot_index')
    )
    for slot in slots[:limit]:
        updated = StaffMessageRateLimitSlot.objects.filter(pk=slot.pk).filter(
            Q(used_at__isnull=True) | Q(used_at__lte=cutoff)
        ).update(used_at=now)
        if updated:
            return

    used_times = [
        slot.used_at for slot in slots[:limit] if slot.used_at is not None
    ]
    if used_times:
        retry_after = max(
            1,
            int(math.ceil(
                (min(used_times) + timedelta(seconds=window) - now).total_seconds()
            )),
        )
    else:
        retry_after = window
    raise RateLimited(retry_after=retry_after)


def staff_sender_role(staff):
    """Return the role snapshot for an authenticated staff sender."""
    if getattr(staff, 'is_admin_user', False):
        return Message.ROLE_ADMIN
    if getattr(staff, 'is_cashier', False):
        return Message.ROLE_CASHIER
    raise PermissionError('Only cashiers and administrators may reply.')


def send_staff_message(conversation, staff, raw_body, *, messages_url=''):
    """Validate and create a staff reply in an existing conversation.

    Rate-limiting: at most ``CHAT_STAFF_MESSAGE_RATE_LIMIT`` (default 60)
    messages per ``CHAT_STAFF_MESSAGE_RATE_WINDOW`` (default 60) seconds per
    staff member.  The limit is claimed inside the same atomic transaction as
    the message insert, so a failed send never consumes a slot.

    A staff reply also creates one durable ``StaffReplyNotification`` row in
    the same transaction. The email dispatch callback is registered through
    ``transaction.on_commit`` after the message and outbox row exist, so a
    rolled-back send leaves neither row and never calls Resend.

    On PostgreSQL, ``select_for_update`` serialises concurrent sends per
    conversation and the conditional rate-limit UPDATE is atomic.  SQLite
    ignores ``select_for_update`` and may surface a transient table lock
    under real concurrency, so that specific error is retried in the same
    way as ``send_customer_message``.
    """
    role = staff_sender_role(staff)
    for attempt in range(50):
        now = timezone.now()
        try:
            with transaction.atomic():
                fresh = Conversation.objects.select_for_update().get(pk=conversation.pk)
                # Check closed state after locking and before claiming a slot,
                # so a rejected reply never consumes staff quota.
                if fresh.is_closed:
                    raise ConversationClosed(fresh)
                # Validate only after the closed-state check so a closed send
                # always returns conversation_closed, even for a bad body.
                body = validate_message_body(raw_body)
                _claim_staff_rate_limit(staff, now)
                message = Message.objects.create(
                    conversation=fresh,
                    sender=staff,
                    sender_role=role,
                    body=body,
                )
                _touch_conversation(fresh, message)
                notification = create_staff_reply_notification(
                    message, messages_url=messages_url,
                )
                transaction.on_commit(
                    lambda m=message: _audit_staff_message_sent(staff, m)
                )
                transaction.on_commit(
                    lambda n=notification.pk: dispatch_notification_after_commit(n)
                )
                return fresh, message
        except OperationalError as exc:
            if _is_sqlite_lock_error(exc) and attempt < 49:
                time.sleep(0.01)
                continue
            raise


def _require_staff_actor(staff):
    """Verify the actor is an active cashier or administrator."""
    if not (
        staff is not None
        and getattr(staff, 'is_authenticated', False)
        and getattr(staff, 'is_active', False)
    ):
        raise PermissionError('Staff privileges are required.')
    staff_sender_role(staff)


def _transition_conversation(conversation_id, staff, closing):
    """Atomically close or reopen one conversation.

    The row lock serialises concurrent transitions. A duplicate request sees
    the state already applied and returns changed=False without writing a
    history row, incrementing status_version, or writing an audit event. A
    real transition writes Conversation, ConversationStatusHistory, and (best
    effort, on commit) the audit row in one atomic unit: if the history insert
    fails, the whole transition rolls back.
    """
    _require_staff_actor(staff)

    for attempt in range(50):
        try:
            with transaction.atomic():
                fresh = Conversation.objects.select_for_update().get(
                    pk=conversation_id,
                )
                now = timezone.now()

                if closing:
                    if fresh.is_closed:
                        return {
                            'changed': False,
                            'is_closed': True,
                            'closed_at': fresh.closed_at,
                            'status_version': fresh.status_version,
                            'conversation': fresh,
                        }
                    fresh.closed_at = now
                    transition = ConversationStatusHistory.TRANSITION_CLOSED
                    audit = _audit_conversation_closed
                else:
                    if not fresh.is_closed:
                        return {
                            'changed': False,
                            'is_closed': False,
                            'closed_at': None,
                            'status_version': fresh.status_version,
                            'conversation': fresh,
                        }
                    fresh.closed_at = None
                    transition = ConversationStatusHistory.TRANSITION_REOPENED
                    audit = _audit_conversation_reopened

                fresh.status_version += 1
                fresh.save(update_fields=['closed_at', 'status_version'])
                ConversationStatusHistory.objects.create(
                    conversation=fresh,
                    transition=transition,
                    actor=staff,
                    status_version=fresh.status_version,
                    changed_at=now,
                )
                transaction.on_commit(
                    lambda c=fresh, s=staff, fn=audit: fn(s, c)
                )
                return {
                    'changed': True,
                    'is_closed': fresh.is_closed,
                    'closed_at': fresh.closed_at,
                    'status_version': fresh.status_version,
                    'conversation': fresh,
                }
        except OperationalError as exc:
            if _is_sqlite_lock_error(exc) and attempt < 49:
                time.sleep(0.01)
                continue
            raise
        except IntegrityError as exc:
            if _is_status_version_conflict(exc) and attempt < 49:
                time.sleep(0.01)
                continue
            raise


def close_conversation(conversation, staff):
    """Close a conversation. Duplicate closes are safe no-ops."""
    conversation_id = (
        conversation.pk if isinstance(conversation, Conversation)
        else conversation
    )
    return _transition_conversation(conversation_id, staff, closing=True)


def reopen_conversation(conversation, staff):
    """Reopen a closed conversation. Duplicate reopens are safe no-ops."""
    conversation_id = (
        conversation.pk if isinstance(conversation, Conversation)
        else conversation
    )
    return _transition_conversation(conversation_id, staff, closing=False)


def _after_q(at, pk):
    return Q(created_at__gt=at) | Q(created_at=at, pk__gt=pk)


def unread_count_customer(conversation):
    """Unread staff messages for the customer (own messages excluded)."""
    qs = conversation.messages.exclude(sender_role=Message.ROLE_CUSTOMER)
    if conversation.customer_read_at is None or conversation.customer_read_pk is None:
        return qs.count()
    return qs.filter(
        _after_q(conversation.customer_read_at, conversation.customer_read_pk)
    ).count()


def unread_count_staff(conversation):
    """Unread customer messages for the shared staff inbox."""
    qs = conversation.messages.filter(sender_role=Message.ROLE_CUSTOMER)
    if conversation.staff_read_at is None or conversation.staff_read_pk is None:
        return qs.count()
    return qs.filter(
        _after_q(conversation.staff_read_at, conversation.staff_read_pk)
    ).count()


def resolve_message_cursor(token, conversation, viewer, scope, purpose):
    """Validate a signed cursor against its purpose, conversation and viewer.

    The cursor must have been minted for this purpose, conversation, and
    viewer, and the position must point at a real message in the conversation.
    """
    at, pk = cursors.decode_cursor(
        token,
        conversation_id=conversation.pk,
        viewer_id=viewer.pk,
        scope=scope,
        purpose=purpose,
    )
    if not Message.objects.filter(
        pk=pk, conversation=conversation, created_at=at,
    ).exists():
        raise CursorError('unknown cursor position')
    return at, pk


def mark_read(conversation, scope, at, pk):
    """Advance one read position, never moving it backwards.

    Uses a single conditional UPDATE so concurrent acknowledgements are safe
    on both PostgreSQL and SQLite (SQLite ignores select_for_update()). The
    comparison uses the ordered ``(created_at, pk)`` pair, so a same-timestamp
    message with a larger pk remains unread until its own position is
    acknowledged.
    """
    at = at.astimezone(dt_timezone.utc)
    if scope == cursors.SCOPE_CUSTOMER:
        prefix = 'customer'
    elif scope == cursors.SCOPE_STAFF:
        prefix = 'staff'
    else:
        raise CursorError('unknown cursor scope')

    read_at_field = f'{prefix}_read_at'
    read_pk_field = f'{prefix}_read_pk'
    fields = {read_at_field: at, read_pk_field: pk}
    newer_filter = (
        Q(**{f'{read_at_field}__isnull': True})
        | Q(**{f'{read_pk_field}__isnull': True})
        | Q(**{f'{read_at_field}__lt': at})
        | Q(**{f'{read_at_field}': at, f'{read_pk_field}__lt': pk})
    )

    for attempt in range(50):
        try:
            updated = (
                Conversation.objects.filter(pk=conversation.pk)
                .filter(newer_filter)
                .update(**fields)
            )
            fresh = Conversation.objects.get(pk=conversation.pk)
            return fresh, bool(updated)
        except OperationalError as exc:
            if _is_sqlite_lock_error(exc) and attempt < 49:
                time.sleep(0.01)
                continue
            raise


def fetch_messages(conversation, after_token, viewer, scope, limit=POLL_LIMIT):
    """Return ``(messages, cursor_token)`` for a poll request.

    ``after_token`` is the last position the browser already has. Rows are
    ordered by ``(created_at, pk)`` and strictly after that position, capped at
    ``limit`` rows. The returned cursor token points at the last delivered row
    (never at the server's current time), or ``None`` when no rows matched.
    """
    qs = conversation.messages.order_by('created_at', 'pk')
    if after_token:
        after_at, after_pk = resolve_message_cursor(
            after_token, conversation, viewer, scope,
            cursors.PURPOSE_POLL,
        )
        qs = qs.filter(_after_q(after_at, after_pk))
    rows = list(qs[:limit + 1])
    if len(rows) > limit:
        rows = rows[:limit]
    cursor_token = None
    if rows:
        last = rows[-1]
        cursor_token = cursors.encode_cursor(
            scope, conversation.pk, viewer.pk, last.created_at, last.pk,
            cursors.PURPOSE_POLL,
        )
    return rows, cursor_token
