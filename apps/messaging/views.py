"""Customer and staff views for Phase 5 messaging."""
import json
from functools import wraps

from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.decorators import (
    cashier_or_admin_required,
    customer_required,
    poll_staff_required,
)
from apps.audit.services import log_action

from . import cursors, services
from .cursors import CursorError
from .models import Conversation, Message

CUSTOMER_STAFF_LABEL = 'Kape De Manubag Staff'


class PayloadError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status
        super().__init__(message)


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    return response


def no_store(view_func):
    """Apply ``Cache-Control: no-store`` to every response of a private view."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        return _no_store(view_func(request, *args, **kwargs))
    return wrapper


def _json(payload, status=200):
    return _no_store(JsonResponse(payload, status=status))


def _error(code, message, status=400, **extra):
    payload = {'error': code, 'message': message}
    payload.update(extra)
    return _json(payload, status=status)


def _conversation_closed_response(conversation, message):
    return _json({
        'success': False,
        'error': 'conversation_closed',
        'message': message,
        **_status_payload(conversation),
    }, status=409)


def _parse_payload(request):
    """Parse a JSON or form body safely, rejecting malformed/unsupported input."""
    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'application/json':
        try:
            raw = request.body.decode('utf-8')
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            raise PayloadError('Malformed JSON payload.', 400)
        if not isinstance(data, dict):
            raise PayloadError('Malformed JSON payload.', 400)
        return data
    if content_type in (
        '', 'application/x-www-form-urlencoded', 'multipart/form-data',
    ):
        return request.POST
    raise PayloadError('Unsupported content type.', 415)


def _customer_display_name(user):
    name = user.get_full_name().strip() if user else ''
    return name or (user.username if user else 'Customer')


def _format_time(dt):
    if dt is None:
        return ''
    return timezone.localtime(dt).strftime('%b %d, %Y %I:%M %p')


def _status_payload(conversation):
    """Current lifecycle status for API/page consumers."""
    if conversation is None:
        return {
            'is_closed': False,
            'closed_at': None,
            'status_version': 0,
        }
    return {
        'is_closed': conversation.is_closed,
        'closed_at': (
            conversation.closed_at.isoformat()
            if conversation.closed_at is not None else None
        ),
        'status_version': conversation.status_version,
    }


def serialize_message(message):
    """Wire format for a message — no sender PII, safe for textContent."""
    return {
        'id': message.pk,
        'sender_role': message.sender_role,
        'body': message.body,
        'created_at': message.created_at.isoformat(),
        'created_at_display': _format_time(message.created_at),
    }


def _conversation_for_customer(customer):
    return Conversation.objects.filter(customer=customer).first()


def _read_conversation(request, conversation, scope):
    """Decode a read-position payload and advance the matching read marker."""
    data = _parse_payload(request)
    token = data.get('cursor')
    if not isinstance(token, str) or not token:
        raise CursorError('missing cursor')
    at, pk = services.resolve_message_cursor(
        token, conversation, request.user, scope, cursors.PURPOSE_READ,
    )
    fresh, advanced = services.mark_read(conversation, scope, at, pk)
    return fresh, advanced


# ── Customer views ────────────────────────────────────────────────────────────


@no_store
@customer_required
@require_GET
def customer_messages(request):
    conversation = _conversation_for_customer(request.user)
    chat_messages = (
        list(conversation.messages.order_by('created_at', 'pk'))
        if conversation else []
    )
    initial_poll_cursor = ''
    initial_read_cursor = ''
    if chat_messages:
        last = chat_messages[-1]
        initial_poll_cursor = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_POLL,
        )
        initial_read_cursor = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_READ,
        )
    return render(request, 'customers/messages.html', {
        'conversation': conversation,
        'chat_messages': chat_messages,
        'initial_poll_cursor': initial_poll_cursor,
        'initial_read_cursor': initial_read_cursor,
        'customer_unread_count': (
            services.unread_count_customer(conversation)
            if conversation else 0
        ),
    })


@no_store
@customer_required
@require_GET
def customer_messages_api(request):
    conversation = _conversation_for_customer(request.user)
    after = request.GET.get('after') or None
    if conversation is None:
        if after:
            return _error(
                'invalid_cursor', 'The message position is no longer valid.',
                status=400,
            )
        return _json({
            'messages': [], 'cursor': None, 'read_cursor': None,
            'unread_count': 0,
            **_status_payload(None),
        })
    try:
        rows, cursor_token = services.fetch_messages(
            conversation, after, request.user, cursors.SCOPE_CUSTOMER,
        )
    except CursorError:
        return _error(
            'invalid_cursor', 'The message position is no longer valid.',
            status=400,
        )
    read_cursor = None
    if rows:
        last = rows[-1]
        read_cursor = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_READ,
        )
    return _json({
        'messages': [serialize_message(message) for message in rows],
        'cursor': cursor_token,
        'read_cursor': read_cursor,
        'unread_count': services.unread_count_customer(conversation),
        **_status_payload(conversation),
    })


@no_store
@customer_required
@require_POST
def customer_messages_send(request):
    try:
        data = _parse_payload(request)
    except PayloadError as exc:
        return _error('invalid_payload', exc.message, status=exc.status)

    try:
        conversation, message = services.send_customer_message(
            request.user, data.get('body'),
        )
    except services.MessageValidationError as exc:
        return _error('invalid_message', str(exc), status=400)
    except services.RateLimited as exc:
        return _error(
            'rate_limited',
            'You are sending messages too often. Please wait a moment and try again.',
            status=429,
            retry_after=exc.retry_after,
        )
    except services.ConversationClosed as exc:
        return _conversation_closed_response(
            exc.conversation,
            'This conversation has been closed. You can still read your '
            'history, but you cannot send new messages until staff reopens it.',
        )

    cursor_token = cursors.encode_cursor(
        cursors.SCOPE_CUSTOMER,
        conversation.pk,
        request.user.pk,
        message.created_at,
        message.pk,
        cursors.PURPOSE_POLL,
    )
    return _json({
        'success': True,
        'message': serialize_message(message),
        'cursor': cursor_token,
        'unread_count': services.unread_count_customer(conversation),
    })


@no_store
@customer_required
@require_POST
def customer_messages_read(request):
    conversation = _conversation_for_customer(request.user)
    if conversation is None:
        return _error(
            'invalid_cursor', 'The message position is no longer valid.',
            status=400,
        )
    try:
        fresh, advanced = _read_conversation(
            request, conversation, cursors.SCOPE_CUSTOMER,
        )
    except PayloadError as exc:
        return _error('invalid_payload', exc.message, status=exc.status)
    except CursorError:
        return _error(
            'invalid_cursor', 'The message position is no longer valid.',
            status=400,
        )
    return _json({
        'success': True,
        'advanced': advanced,
        'unread_count': services.unread_count_customer(fresh),
    })


# ── Staff views (cashier + admin) ─────────────────────────────────────────────


def _inbox_conversations():
    """Return inbox summaries with a constant number of queries.

    The latest message preview and the customer-message unread count are
    computed in the same query via a correlated subquery and a conditional
    aggregate, so query count does not grow with the number of conversations.
    """
    latest_message = Message.objects.filter(
        conversation=OuterRef('pk'),
    ).order_by('-created_at', '-pk')
    unread_filter = Q(messages__sender_role=Message.ROLE_CUSTOMER) & (
        Q(staff_read_at__isnull=True)
        | Q(staff_read_pk__isnull=True)
        | Q(messages__created_at__gt=F('staff_read_at'))
        | Q(
            messages__created_at=F('staff_read_at'),
            messages__id__gt=F('staff_read_pk'),
        )
    )
    conversations = list(
        Conversation.objects.select_related('customer')
        .annotate(
            latest_body=Subquery(latest_message.values('body')[:1]),
            unread_count=Count('messages', filter=unread_filter),
        )
        .order_by('-last_message_at', '-pk')
    )
    for conversation in conversations:
        conversation.customer_display_name = _customer_display_name(
            conversation.customer,
        )
        conversation.latest_preview = (
            (conversation.latest_body or '')[:120]
        )
        conversation.unread_count = conversation.unread_count or 0
    return conversations


@no_store
@cashier_or_admin_required
def inbox(request):
    return render(request, 'messaging/inbox.html', {
        'conversations': _inbox_conversations(),
    })


@no_store
@cashier_or_admin_required
def conversation_detail(request, pk):
    conversation = get_object_or_404(
        Conversation.objects.select_related('customer'), pk=pk,
    )
    messages = list(
        conversation.messages.select_related('sender')
        .order_by('created_at', 'pk')
    )
    initial_cursor = ''
    initial_read_cursor = ''
    if messages:
        last = messages[-1]
        initial_cursor = cursors.encode_cursor(
            cursors.SCOPE_STAFF,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_POLL,
        )
        initial_read_cursor = cursors.encode_cursor(
            cursors.SCOPE_STAFF,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_READ,
        )
    return render(request, 'messaging/conversation.html', {
        'conversation': conversation,
        'customer_display_name': _customer_display_name(
            conversation.customer,
        ),
        'chat_messages': messages,
        'initial_poll_cursor': initial_cursor,
        'initial_read_cursor': initial_read_cursor,
        'unread_count': services.unread_count_staff(conversation),
    })


@no_store
@poll_staff_required
@require_POST
def conversation_send(request, pk):
    conversation = get_object_or_404(Conversation, pk=pk)
    try:
        data = _parse_payload(request)
    except PayloadError as exc:
        return _error('invalid_payload', exc.message, status=exc.status)
    messages_url = request.build_absolute_uri(
        reverse('customer_messages:index'),
    )
    try:
        conversation, message = services.send_staff_message(
            conversation, request.user, data.get('body'),
            messages_url=messages_url,
        )
    except services.MessageValidationError as exc:
        return _error('invalid_message', str(exc), status=400)
    except services.RateLimited as exc:
        return _error(
            'rate_limited',
            'You are sending messages too often. Please wait a moment and try again.',
            status=429,
            retry_after=exc.retry_after,
        )
    except services.ConversationClosed as exc:
        return _conversation_closed_response(
            exc.conversation,
            'This conversation is closed. Reopen it before sending a reply.',
        )
    except PermissionError:
        return _error(
            'forbidden', 'Staff privileges are required to reply.', status=403,
        )

    cursor_token = cursors.encode_cursor(
        cursors.SCOPE_STAFF,
        conversation.pk,
        request.user.pk,
        message.created_at,
        message.pk,
        cursors.PURPOSE_POLL,
    )
    return _json({
        'success': True,
        'message': serialize_message(message),
        'cursor': cursor_token,
        'unread_count': services.unread_count_staff(conversation),
    })


@no_store
@poll_staff_required
@require_GET
def conversation_api(request, pk):
    conversation = get_object_or_404(Conversation, pk=pk)
    after = request.GET.get('after') or None
    try:
        rows, cursor_token = services.fetch_messages(
            conversation, after, request.user, cursors.SCOPE_STAFF,
        )
    except CursorError:
        return _error(
            'invalid_cursor', 'The message position is no longer valid.',
            status=400,
        )
    read_cursor = None
    if rows:
        last = rows[-1]
        read_cursor = cursors.encode_cursor(
            cursors.SCOPE_STAFF,
            conversation.pk,
            request.user.pk,
            last.created_at,
            last.pk,
            cursors.PURPOSE_READ,
        )
    return _json({
        'messages': [serialize_message(message) for message in rows],
        'cursor': cursor_token,
        'read_cursor': read_cursor,
        'unread_count': services.unread_count_staff(conversation),
        **_status_payload(conversation),
    })


@no_store
@poll_staff_required
@require_POST
def conversation_read(request, pk):
    conversation = get_object_or_404(Conversation, pk=pk)
    try:
        fresh, advanced = _read_conversation(
            request, conversation, cursors.SCOPE_STAFF,
        )
    except PayloadError as exc:
        return _error('invalid_payload', exc.message, status=exc.status)
    except CursorError:
        return _error(
            'invalid_cursor', 'The message position is no longer valid.',
            status=400,
        )
    if advanced:
        # Only an actual advancement of the shared staff read position is
        # auditable: re-acknowledging the same position (idle polling) must
        # not grow the trail.  on_commit keeps the row out of any
        # acknowledgement that ultimately rolls back, and log_action stays
        # best-effort so an audit failure never breaks the response.
        transaction.on_commit(
            lambda c=fresh: log_action(request.user, 'messaging.staff_read', c)
        )
    return _json({
        'success': True,
        'advanced': advanced,
        'unread_count': services.unread_count_staff(fresh),
    })


@no_store
@poll_staff_required
@require_POST
def conversation_close(request, pk):
    conversation = get_object_or_404(Conversation, pk=pk)
    try:
        result = services.close_conversation(conversation, request.user)
    except PermissionError:
        return _error(
            'forbidden', 'Staff privileges are required.', status=403,
        )
    return _json({
        'success': True,
        'changed': result['changed'],
        'is_closed': result['is_closed'],
        'closed_at': (
            result['closed_at'].isoformat()
            if result['closed_at'] is not None else None
        ),
        'status_version': result['status_version'],
    })


@no_store
@poll_staff_required
@require_POST
def conversation_reopen(request, pk):
    conversation = get_object_or_404(Conversation, pk=pk)
    try:
        result = services.reopen_conversation(conversation, request.user)
    except PermissionError:
        return _error(
            'forbidden', 'Staff privileges are required.', status=403,
        )
    return _json({
        'success': True,
        'changed': result['changed'],
        'is_closed': result['is_closed'],
        'closed_at': (
            result['closed_at'].isoformat()
            if result['closed_at'] is not None else None
        ),
        'status_version': result['status_version'],
    })


@no_store
@poll_staff_required
@require_GET
def api_unread(request):
    conversations = _inbox_conversations()
    total = sum(conversation.unread_count for conversation in conversations)
    rows = []
    for conversation in conversations:
        rows.append({
            'id': conversation.pk,
            'display_name': conversation.customer_display_name,
            'url': reverse('messaging:conversation', args=[conversation.pk]),
            'unread_count': conversation.unread_count,
            'preview': conversation.latest_preview,
            'last_activity_display': (
                _format_time(conversation.last_message_at)
                if conversation.last_message_at else ''
            ),
            **_status_payload(conversation),
        })
    return _json({
        'unread_total': total,
        'conversations': rows,
    })
