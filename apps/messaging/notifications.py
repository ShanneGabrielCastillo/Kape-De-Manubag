"""Staff reply email notifications (Phase 7 Step 2).

A staff reply creates one durable ``StaffReplyNotification`` outbox row in the
same transaction as the message.  Dispatch runs after commit, claims the row in
a short transaction, sends through a direct HTTP call to the Resend API outside
that transaction, and records the result in another short transaction.

Resend transport: rather than calling resend.Emails.send() (which internally
calls requests.request() without a timeout), _send_via_resend_api() assembles
the same HTTP request directly using the requests library.  This allows an
explicit per-call timeout without touching socket.setdefaulttimeout() (which is
process-global) or patching shared SDK module references.  The Resend API
endpoint, authentication headers, request payload, and idempotency key are
identical to what the SDK would produce.  No other email flows are affected.

Recovery: a row left in ``sending`` by a crashed process becomes retryable
after ``CHAT_NOTIFICATION_STALE_AFTER_SECONDS`` (default 600 seconds), unless
its ``first_dispatch_at`` timestamp is older than the Resend idempotency window
(``CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS``, default 86 400 s / 24 h).
Rows whose idempotency window has expired are moved to ``needs_review`` rather
than retried, because the application cannot establish whether the original
request was accepted by Resend; automatic retry could deliver a duplicate email.

Idempotency window anchor: ``first_dispatch_at`` is set once — atomically
inside the first claim that transitions a row to ``sending`` — and never
overwritten on subsequent retries.  This anchors the idempotency window to the
first possible provider submission, which is exactly when Resend's 24-hour key
retention period begins.  Using ``last_attempt_at`` would advance the window on
every retry and allow a row to remain retryable indefinitely.  Rows that have
no ``first_dispatch_at`` (pre-migration rows already stuck in ``sending``) are
treated conservatively: moved to ``needs_review`` rather than retried.

``needs_review`` records require manual investigation and are never touched by
the automatic retry command.

Dispatch fencing: every result-update function requires the exact claim
``attempts`` value that was set when the row was claimed.  An older dispatcher
that arrives late cannot overwrite a newer dispatcher's claim, because the
conditional UPDATE additionally matches ``attempts = claim_attempts``.  If the
conditional UPDATE matches zero rows, a safe stale-result event is logged
(internal IDs only, no personal information).

URL validation: ``messages_url`` is validated on creation.  Only absolute
HTTP/HTTPS URLs whose host matches a trusted host from ``ALLOWED_HOSTS`` are
accepted.  When ``DEBUG=False``, an empty or wildcard-only ``ALLOWED_HOSTS``
rejects validation rather than accepting arbitrary URLs.  When ``DEBUG=True``,
any well-formed absolute URL is accepted.  The fallback for a missing or
invalid URL builds the URL server-side; in production this produces a correct
absolute URL only when ``ALLOWED_HOSTS`` is properly configured.
"""
import logging
from datetime import timedelta
from typing import Mapping, Optional
from urllib.parse import urlparse

import requests as _requests

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .models import StaffReplyNotification

logger = logging.getLogger(__name__)

SUBJECT = 'Kape De Manubag — New reply to your message'
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_STALE_AFTER_SECONDS = 600
DEFAULT_RETRY_BATCH_SIZE = 100
# Resend idempotency keys expire after 24 hours.  Stale claims older than this
# window (measured from first_dispatch_at) cannot be retried safely; they are
# moved to needs_review instead.
DEFAULT_IDEMPOTENCY_WINDOW_SECONDS = 86_400  # 24 hours
# Bounded per-call timeout passed directly to requests.request() for the
# Resend API call.  Must be less than CHAT_NOTIFICATION_STALE_AFTER_SECONDS
# so a timed-out claim does not block stale-claim recovery indefinitely.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 25
# Maximum messages_url length accepted on creation.
MAX_MESSAGES_URL_LENGTH = 500
# Resend API endpoint and version header.
RESEND_API_URL = 'https://api.resend.com'
RESEND_EMAILS_PATH = '/emails'

SKIP_CUSTOMER_MISSING = 'customer_missing'
SKIP_CUSTOMER_INACTIVE = 'customer_inactive'
SKIP_EMAIL_MISSING = 'email_missing'
SKIP_EMAIL_INVALID = 'email_invalid'
SKIP_STALE_CLAIM = 'stale_claim'
SKIP_URL_INVALID = 'url_invalid'
ERROR_EMAIL_NOT_CONFIGURED = 'email_not_configured'
ERROR_PROVIDER_TIMEOUT = 'provider_timeout'
ERROR_PROVIDER_AUTH = 'provider_auth_failed'
ERROR_PROVIDER_REJECTED = 'provider_rejected'
ERROR_PROVIDER_RATE_LIMIT = 'provider_rate_limited'
ERROR_PROVIDER_UNAVAILABLE = 'provider_unavailable'
ERROR_PROVIDER_CONNECTION = 'provider_connection_error'
ERROR_PROVIDER_UNKNOWN = 'provider_error'
ERROR_UNCERTAIN_DELIVERY = 'uncertain_delivery'
ERROR_IDEMPOTENCY_CONFLICT = 'idempotency_conflict'
ERROR_URL_INVALID = 'url_invalid'


# ── Configuration ─────────────────────────────────────────────────────────────


def max_attempts():
    value = int(getattr(
        settings, 'CHAT_NOTIFICATION_MAX_ATTEMPTS', DEFAULT_MAX_ATTEMPTS,
    ))
    return max(1, value)


def stale_after_seconds():
    value = int(getattr(
        settings, 'CHAT_NOTIFICATION_STALE_AFTER_SECONDS',
        DEFAULT_STALE_AFTER_SECONDS,
    ))
    return max(1, value)


def retry_batch_size():
    value = int(getattr(
        settings, 'CHAT_NOTIFICATION_RETRY_BATCH_SIZE',
        DEFAULT_RETRY_BATCH_SIZE,
    ))
    return max(1, value)


def idempotency_window_seconds():
    """Age in seconds beyond which a stale sending claim cannot be retried.

    After this window the Resend idempotency key may have expired, making it
    impossible to establish whether the original request was accepted.  Rows
    whose ``first_dispatch_at`` is at or beyond this age are moved to
    ``needs_review`` rather than automatically retried.  The default equals
    the documented Resend idempotency retention period (24 hours / 86 400 s)
    and must not be raised above that value.
    """
    value = int(getattr(
        settings, 'CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS',
        DEFAULT_IDEMPOTENCY_WINDOW_SECONDS,
    ))
    return max(1, value)


def request_timeout_seconds():
    """Per-call timeout in seconds passed to requests.request() for Resend.

    Must be shorter than ``stale_after_seconds()`` so that a timed-out claim
    does not block stale-claim recovery indefinitely.
    """
    value = int(getattr(
        settings, 'CHAT_NOTIFICATION_REQUEST_TIMEOUT',
        DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ))
    return max(1, value)


# ── URL validation ────────────────────────────────────────────────────────────


def _trusted_hosts():
    """Return the set of explicitly trusted hosts from ``ALLOWED_HOSTS``.

    Wildcards (``'*'``) are excluded.  An empty return value means no
    trusted hosts are configured for the purpose of URL validation.
    """
    hosts = set()
    for host in getattr(settings, 'ALLOWED_HOSTS', []):
        host = host.strip()
        if host and host != '*':
            hosts.add(host.lower())
    return hosts


def validate_messages_url(url):
    """Validate that *url* is a safe absolute URL for the messages page.

    Accepts only absolute HTTP or HTTPS URLs whose host is in the trusted
    host set derived from ``ALLOWED_HOSTS``.

    **Production (``DEBUG=False``):** an empty or wildcard-only
    ``ALLOWED_HOSTS`` raises ``ValidationError`` rather than silently
    accepting arbitrary URLs.  A missing host configuration must not allow
    any URL to be validated.

    **Development (``DEBUG=True``):** any well-formed absolute HTTP/HTTPS URL
    is accepted regardless of host, to allow local testing without a full
    ``ALLOWED_HOSTS`` list.

    Rejects external hosts (in production), non-HTTP/HTTPS schemes, and URLs
    longer than ``MAX_MESSAGES_URL_LENGTH``.  Never stores or logs the
    rejected URL value.
    """
    if not url:
        raise ValidationError('messages_url is required.')
    if len(url) > MAX_MESSAGES_URL_LENGTH:
        raise ValidationError(
            f'messages_url exceeds the {MAX_MESSAGES_URL_LENGTH}-character limit.'
        )
    try:
        parsed = urlparse(url)
    except Exception:
        raise ValidationError('messages_url is not a valid URL.')
    if parsed.scheme not in ('http', 'https'):
        raise ValidationError(
            'messages_url must use an HTTP or HTTPS scheme.'
        )
    host = (parsed.hostname or '').lower()
    if not host:
        raise ValidationError('messages_url must include a host.')

    trusted = _trusted_hosts()
    debug = getattr(settings, 'DEBUG', False)

    if not trusted:
        if not debug:
            # Production with no configured trusted hosts: reject all URLs
            # rather than silently accepting arbitrary hosts.  An operator
            # must set ALLOWED_HOSTS explicitly before notifications can be
            # validated.
            raise ValidationError(
                'messages_url cannot be validated: no trusted hosts are '
                'configured in ALLOWED_HOSTS.'
            )
        # DEBUG=True: accept any well-formed absolute URL for local development.
        return url

    # Trusted hosts are configured: enforce the host check in all modes.
    if host not in trusted:
        raise ValidationError(
            'messages_url host is not in ALLOWED_HOSTS.'
        )
    return url


def _safe_messages_url(messages_url):
    """Return a validated messages_url or the server-side fallback.

    If *messages_url* passes ``validate_messages_url``, return it unchanged.
    Otherwise build and return the absolute customer messaging URL using
    Django's ``reverse()`` and the first sorted trusted host.

    In production (``DEBUG=False``) this fallback produces a correct absolute
    URL only when ``ALLOWED_HOSTS`` is properly configured.  When no trusted
    hosts are configured and ``DEBUG=False``, the fallback returns a
    path-only string, which ``create_staff_reply_notification`` will treat as
    an invalid URL and move the notification to ``skipped``.
    """
    if messages_url:
        try:
            return validate_messages_url(messages_url)
        except ValidationError:
            pass
    # Build the URL server-side from trusted hosts.
    path = reverse('customer_messages:index')
    trusted = _trusted_hosts()
    if trusted:
        host = next(iter(sorted(trusted)))  # deterministic
        scheme = 'https' if not getattr(settings, 'DEBUG', False) else 'http'
        return f'{scheme}://{host}{path}'
    # No trusted hosts (DEBUG=True): return a path-only string.  Callers
    # that need a valid absolute URL will fall back or skip.
    return path


def _is_absolute_url(url):
    """Return True when *url* is an absolute HTTP or HTTPS URL with a host."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    return (
        parsed.scheme in ('http', 'https')
        and bool(parsed.hostname)
    )


# ── Eligibility ───────────────────────────────────────────────────────────────


def ineligibility_reason(conversation):
    """Return a safe skip code, or ``None`` when a customer can be emailed."""
    try:
        customer = conversation.customer
    except ObjectDoesNotExist:
        return SKIP_CUSTOMER_MISSING
    if customer is None:
        return SKIP_CUSTOMER_MISSING
    if not getattr(customer, 'is_active', False):
        return SKIP_CUSTOMER_INACTIVE
    email = (customer.email or '').strip()
    if not email:
        return SKIP_EMAIL_MISSING
    try:
        validate_email(email)
    except ValidationError:
        return SKIP_EMAIL_INVALID
    return None


def recipient_email_for(conversation):
    """Return the server-side customer email, or ``None`` if ineligible."""
    if ineligibility_reason(conversation) is not None:
        return None
    return conversation.customer.email.strip()


def create_staff_reply_notification(message, *, messages_url=''):
    """Create the one outbox row for a staff message.

    The row is created inside the caller's transaction.  Missing or invalid
    email and inactive customers create a ``skipped`` row and never call
    Resend.  A customer message is rejected.

    ``messages_url`` is validated before storage.  An invalid or empty URL
    falls back to the server-side-built absolute URL.  When no trusted hosts
    are configured and ``DEBUG=False``, the fallback is a path-only string;
    in that case the notification is created as ``skipped`` with error code
    ``url_invalid`` rather than storing a broken link that would be emailed.
    """
    if message.sender_role not in StaffReplyNotification.STAFF_ROLES:
        raise ValueError(
            'Notifications can only be created for staff messages.'
        )
    safe_url = _safe_messages_url(messages_url)

    # In production, a path-only URL means no trusted host is configured.
    # Treat this as a skip condition so no broken link is dispatched.
    url_ok = _is_absolute_url(safe_url)
    debug = getattr(settings, 'DEBUG', False)

    reason = ineligibility_reason(message.conversation)

    # Determine status and error code.
    if reason is not None:
        status = StaffReplyNotification.STATUS_SKIPPED
        error_code = reason
    elif not url_ok and not debug:
        status = StaffReplyNotification.STATUS_SKIPPED
        error_code = SKIP_URL_INVALID
    else:
        status = StaffReplyNotification.STATUS_PENDING
        error_code = ''

    return StaffReplyNotification.objects.create(
        message=message,
        status=status,
        last_error_code=error_code,
        messages_url=safe_url[:MAX_MESSAGES_URL_LENGTH],
    )


# ── Dispatcher ────────────────────────────────────────────────────────────────


def idempotency_key(notification_id):
    """Stable Resend key derived only from the notification record ID."""
    return f'kdm-staff-reply-notification-{int(notification_id)}'


def _mark_failed_needs_review(notification_id, reason):
    """Move an unclaimed ``failed`` row directly to ``needs_review``.

    Used by the pre-claim eligibility guard in ``dispatch_staff_reply_notification``
    when a ``failed`` row is ineligible for retry (expired idempotency window or
    unknown dispatch history).  Unlike ``_mark_needs_review``, this function
    does not require a ``claim_attempts`` fence because the row has not been
    claimed; it matches only ``status='failed'`` to prevent overwriting a row
    that has concurrently been claimed by another worker and moved to
    ``sending``.

    Returns the number of rows updated (1 on success, 0 when the row was
    concurrently claimed or already terminal).
    """
    now = timezone.now()
    updated = StaffReplyNotification.objects.filter(
        pk=notification_id,
        status=StaffReplyNotification.STATUS_FAILED,
    ).update(
        status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
        last_error_code=(reason or ERROR_UNCERTAIN_DELIVERY)[:64],
        updated_at=now,
    )
    if updated == 0:
        logger.warning(
            'Staff reply notification pre-claim transition to needs_review '
            'matched zero rows (concurrent claim likely): notification_id=%s',
            notification_id,
        )
    return updated


def _mark_skipped(notification, reason):
    now = timezone.now()
    return StaffReplyNotification.objects.filter(
        pk=notification.pk,
        status__in=[
            StaffReplyNotification.STATUS_PENDING,
            StaffReplyNotification.STATUS_FAILED,
        ],
    ).update(
        status=StaffReplyNotification.STATUS_SKIPPED,
        last_error_code=reason,
        updated_at=now,
    )


def _claim_notification(notification_id):
    """Atomically claim one pending or retryable failed row.

    Returns ``(row, claim_attempts)`` with the fresh row (relations loaded)
    and the exact ``attempts`` value written during the claim, or ``None``
    when another dispatcher owns it, the row is terminal, or attempts are
    exhausted.  The claim is committed before the HTTP send starts.

    ``first_dispatch_at`` is set during the first claim only.  Subsequent
    claims (retries) leave it unchanged so the idempotency window is always
    anchored to the moment of first possible provider contact.

    ``claim_attempts`` is passed to every result-update function so that an
    older dispatcher arriving late cannot overwrite a newer dispatcher's
    result (dispatch fencing).
    """
    now = timezone.now()
    attempt_limit = max_attempts()
    with transaction.atomic():
        try:
            row = (
                StaffReplyNotification.objects
                .select_for_update()
                .select_related('message__conversation__customer')
                .get(pk=notification_id)
            )
        except StaffReplyNotification.DoesNotExist:
            return None
        if row.status == StaffReplyNotification.STATUS_PENDING:
            # A pending row with attempts=0 and first_dispatch_at=NULL is the
            # normal first-dispatch case; eligible up to the attempt limit.
            eligible = row.attempts < attempt_limit
        elif row.status == StaffReplyNotification.STATUS_FAILED:
            if row.attempts >= attempt_limit:
                eligible = False
            elif row.first_dispatch_at is None and row.attempts > 0:
                # Legacy pre-migration row: has prior attempts but no recorded
                # first submission time.  The original Resend key may have
                # expired; retrying could deliver a duplicate.  Move to
                # needs_review while holding the row lock so a concurrent
                # worker cannot claim it between the read and this update.
                StaffReplyNotification.objects.filter(
                    pk=row.pk,
                    status=StaffReplyNotification.STATUS_FAILED,
                ).update(
                    status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
                    last_error_code=ERROR_UNCERTAIN_DELIVERY,
                    updated_at=now,
                )
                return None
            else:
                eligible = True
        else:
            eligible = False
        if not eligible:
            return None
        previous_attempts = row.attempts
        previous_last_attempt = row.last_attempt_at
        new_attempts = previous_attempts + 1

        # first_dispatch_at is set only on the first claim (pending row with
        # attempts=0 and first_dispatch_at=NULL).  For retries the existing
        # value is preserved so the idempotency window is anchored to the
        # moment of first possible provider contact.  The conditional UPDATE
        # uses previous_last_attempt for fencing so concurrent claimers are
        # correctly serialised on both PostgreSQL and SQLite.
        is_first_claim = (row.first_dispatch_at is None)
        update_fields = dict(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=new_attempts,
            last_attempt_at=now,
            updated_at=now,
        )
        if is_first_claim:
            update_fields['first_dispatch_at'] = now

        updated = StaffReplyNotification.objects.filter(
            pk=row.pk,
            status=row.status,
            attempts=previous_attempts,
            last_attempt_at=previous_last_attempt,
        ).update(**update_fields)

        if updated != 1:
            return None
        row.status = StaffReplyNotification.STATUS_SENDING
        row.attempts = new_attempts
        row.last_attempt_at = now
        if is_first_claim:
            row.first_dispatch_at = now
        return row, new_attempts


def _record_sent(notification_id, provider_message_id, claim_attempts):
    """Record a successful delivery.

    The UPDATE additionally matches ``attempts = claim_attempts`` to prevent
    an older dispatcher from overwriting a newer dispatcher's claim.  If the
    conditional update affects zero rows, a stale-result warning is logged
    using internal IDs only.

    Returns the number of rows updated (1 on success, 0 on stale result).
    """
    now = timezone.now()
    updated = StaffReplyNotification.objects.filter(
        pk=notification_id,
        status=StaffReplyNotification.STATUS_SENDING,
        attempts=claim_attempts,
    ).update(
        status=StaffReplyNotification.STATUS_SENT,
        sent_at=now,
        provider_message_id=(provider_message_id or '')[:255],
        last_error_code='',
        updated_at=now,
    )
    if updated == 0:
        logger.warning(
            'Staff reply notification stale result discarded (sent): '
            'notification_id=%s claim_attempts=%s',
            notification_id, claim_attempts,
        )
    return updated


def _record_failed(notification_id, error_code, claim_attempts):
    """Record a delivery failure.

    The UPDATE additionally matches ``attempts = claim_attempts`` to prevent
    an older dispatcher from overwriting a newer dispatcher's claim.  If the
    conditional update affects zero rows, a stale-result warning is logged
    using internal IDs only.

    Returns the number of rows updated (1 on success, 0 on stale result).
    """
    now = timezone.now()
    updated = StaffReplyNotification.objects.filter(
        pk=notification_id,
        status=StaffReplyNotification.STATUS_SENDING,
        attempts=claim_attempts,
    ).update(
        status=StaffReplyNotification.STATUS_FAILED,
        last_error_code=(error_code or ERROR_PROVIDER_UNKNOWN)[:64],
        updated_at=now,
    )
    if updated == 0:
        logger.warning(
            'Staff reply notification stale result discarded (failed): '
            'notification_id=%s claim_attempts=%s',
            notification_id, claim_attempts,
        )
    return updated


def _mark_claimed_skipped(notification_id, reason, claim_attempts):
    """Move a claimed row to ``skipped``.

    The UPDATE additionally matches ``attempts = claim_attempts`` to prevent
    stale results from corrupting a newer claim.

    Returns the number of rows updated.
    """
    now = timezone.now()
    updated = StaffReplyNotification.objects.filter(
        pk=notification_id,
        status=StaffReplyNotification.STATUS_SENDING,
        attempts=claim_attempts,
    ).update(
        status=StaffReplyNotification.STATUS_SKIPPED,
        last_error_code=reason,
        updated_at=now,
    )
    if updated == 0:
        logger.warning(
            'Staff reply notification stale result discarded (skipped): '
            'notification_id=%s claim_attempts=%s',
            notification_id, claim_attempts,
        )
    return updated


def _mark_needs_review(notification_id, reason, claim_attempts):
    """Move a claimed row to the terminal ``needs_review`` status.

    ``needs_review`` rows require manual investigation and are never
    automatically retried.  Used when the application cannot safely establish
    whether the original Resend request was accepted.

    The UPDATE matches ``attempts = claim_attempts`` to prevent stale results
    from corrupting a newer claim.

    Returns the number of rows updated.
    """
    now = timezone.now()
    updated = StaffReplyNotification.objects.filter(
        pk=notification_id,
        status=StaffReplyNotification.STATUS_SENDING,
        attempts=claim_attempts,
    ).update(
        status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
        last_error_code=(reason or ERROR_UNCERTAIN_DELIVERY)[:64],
        updated_at=now,
    )
    if updated == 0:
        logger.warning(
            'Staff reply notification stale result discarded (needs_review): '
            'notification_id=%s claim_attempts=%s',
            notification_id, claim_attempts,
        )
    return updated


def _safe_error_code(exc):
    """Map an exception to a short safe code without provider payload text."""
    name = type(exc).__name__.lower()
    code = str(getattr(exc, 'code', '') or '')
    status = str(getattr(exc, 'status_code', '') or '')
    # Timeout: check exception type first (requests.exceptions.Timeout,
    # socket.timeout, etc.) and also the class name.
    if (
        'timeout' in name
        or isinstance(exc, _requests.exceptions.Timeout)
    ):
        return ERROR_PROVIDER_TIMEOUT
    if code in ('401', '403') or status in ('401', '403') or 'apikey' in name:
        return ERROR_PROVIDER_AUTH
    if code == '409' or status == '409':
        return ERROR_IDEMPOTENCY_CONFLICT
    if code in ('400', '422') or status in ('400', '422') or 'validation' in name:
        return ERROR_PROVIDER_REJECTED
    if code == '429' or status == '429' or 'ratelimit' in name:
        return ERROR_PROVIDER_RATE_LIMIT
    if (
        (code and code.startswith('5'))
        or (status and status.startswith('5'))
        or 'applicationerror' in name
    ):
        return ERROR_PROVIDER_UNAVAILABLE
    if 'connection' in name or isinstance(exc, _requests.exceptions.ConnectionError):
        return ERROR_PROVIDER_CONNECTION
    return ERROR_PROVIDER_UNKNOWN


def _extract_provider_id(response_json):
    """Extract and validate the provider message ID from a Resend response dict.

    Returns a non-empty string only when the response contains a valid ``id``
    field.  Returns an empty string for ``None``, missing ``id``, or a
    response that does not indicate success.

    A non-empty return value is the caller's signal that the provider
    accepted the message.  An empty return value must be treated as a
    delivery failure — do not mark a notification sent when this returns ''.
    """
    if not isinstance(response_json, Mapping):
        return ''
    provider_id = str(response_json.get('id', '') or '').strip()[:255]
    return provider_id


def _send_via_resend_api(notification, recipient):
    """Send the notification email through a direct HTTP call to the Resend API.

    This function assembles exactly the same HTTP request that the Resend SDK
    would produce — same endpoint, same authentication header, same JSON
    payload structure, same ``Idempotency-Key`` header — but calls
    ``requests.request()`` directly with an explicit ``timeout`` argument.

    Using a direct call instead of ``resend.Emails.send()`` avoids the need
    for ``socket.setdefaulttimeout()`` (process-global) or patching shared
    SDK module references.  No other email flows are affected.

    API key, recipient address, and message body are never logged.

    Returns the provider message ID string on success.  Raises
    ``ValueError('provider_id_missing')`` if the response does not contain a
    valid non-empty ``id`` field, so the caller treats it as a delivery
    failure rather than falsely marking the notification sent.

    Raises ``requests.exceptions.Timeout`` on timeout,
    ``requests.exceptions.ConnectionError`` on connection failure, or any
    other exception from the HTTP layer.  All are caught by
    ``dispatch_staff_reply_notification`` and mapped to safe error codes.
    """
    api_key = settings.RESEND_API_KEY
    messages_url = notification.messages_url or reverse('customer_messages:index')
    body = render_to_string(
        'messaging/staff_reply_notification_email.html',
        {'messages_url': messages_url},
    )
    url = getattr(settings, 'RESEND_API_URL', RESEND_API_URL) + RESEND_EMAILS_PATH
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {api_key}',
        'Idempotency-Key': idempotency_key(notification.pk),
        'User-Agent': 'kdm-notifications/1',
    }
    payload = {
        'from': settings.DEFAULT_FROM_EMAIL,
        'to': [recipient],
        'subject': SUBJECT,
        'text': body,
    }
    timeout = request_timeout_seconds()
    response = _requests.request(
        'post',
        url,
        json=payload,
        headers=headers,
        timeout=timeout,
    )

    # Raise for HTTP error statuses so the caller's exception handler maps
    # them through _safe_error_code().  Pass a minimal message that contains
    # only the status code, never the response body.
    if response.status_code != 200:
        err = _requests.exceptions.HTTPError(
            f'HTTP {response.status_code}',
            response=response,
        )
        # Attach the status code as an attribute so _safe_error_code can read
        # it without parsing a message string.
        err.status_code = str(response.status_code)
        raise err

    try:
        response_json = response.json()
    except Exception:
        raise ValueError('provider_id_missing')

    provider_id = _extract_provider_id(response_json)
    if not provider_id:
        raise ValueError('provider_id_missing')
    return provider_id


def dispatch_staff_reply_notification(notification_id):
    """Try to deliver one notification row.

    Returns ``'sent'``, ``'failed'``, ``'skipped'``, ``'needs_review'``, or
    ``None`` when the row was not claimable.  Provider errors are caught and
    recorded; they never propagate into the staff messaging request.
    """
    try:
        preview = (
            StaffReplyNotification.objects
            .select_related('message__conversation__customer')
            .get(pk=notification_id)
        )
    except StaffReplyNotification.DoesNotExist:
        return None

    # Terminal statuses are never dispatched.
    terminal = (
        StaffReplyNotification.STATUS_SENT,
        StaffReplyNotification.STATUS_SKIPPED,
        StaffReplyNotification.STATUS_NEEDS_REVIEW,
    )
    if preview.status in terminal:
        return None

    if preview.status == StaffReplyNotification.STATUS_FAILED:
        if preview.attempts >= max_attempts():
            return None
        # Defense-in-depth: enforce the idempotency-window and legacy-row
        # checks independently of retryable_notifications() and the management
        # command, so direct callers cannot bypass these safety rules.
        #
        # Case A — expired idempotency window: first_dispatch_at is set but
        # older than the configured window.  Retrying with the same key would
        # risk a duplicate after Resend's retention period expires.
        # Transition to needs_review without claiming.
        #
        # Case B — legacy row with unknown history: first_dispatch_at is NULL
        # but attempts > 0.  The original submission time is unknown; it is
        # unsafe to initialize first_dispatch_at as "now" and retry.
        # Transition to needs_review without claiming.
        if preview.first_dispatch_at is not None:
            idempotency_cutoff = (
                timezone.now() - timedelta(seconds=idempotency_window_seconds())
            )
            if preview.first_dispatch_at <= idempotency_cutoff:
                _mark_failed_needs_review(preview.pk, ERROR_UNCERTAIN_DELIVERY)
                logger.warning(
                    'Staff reply notification idempotency window expired, '
                    'moved to needs_review: notification_id=%s',
                    preview.pk,
                )
                return 'needs_review'
        elif preview.attempts > 0:
            # first_dispatch_at is NULL with attempts > 0: legacy row.
            _mark_failed_needs_review(preview.pk, ERROR_UNCERTAIN_DELIVERY)
            logger.warning(
                'Staff reply notification legacy row (null first_dispatch_at, '
                'attempts>0) moved to needs_review: notification_id=%s',
                preview.pk,
            )
            return 'needs_review'

    reason = ineligibility_reason(preview.message.conversation)
    if reason is not None:
        changed = _mark_skipped(preview, reason)
        return 'skipped' if changed else None

    claim_result = _claim_notification(notification_id)
    if claim_result is None:
        return None
    notification, claim_attempts = claim_result
    conversation = notification.message.conversation
    message_id = notification.message_id
    conversation_id = conversation.pk

    # Re-check eligibility from the row loaded under the claim lock.
    reason = ineligibility_reason(conversation)
    if reason is not None:
        _mark_claimed_skipped(notification.pk, reason, claim_attempts)
        return 'skipped'

    recipient = recipient_email_for(conversation)
    if recipient is None:
        reason = ineligibility_reason(conversation) or SKIP_EMAIL_INVALID
        _mark_claimed_skipped(notification.pk, reason, claim_attempts)
        return 'skipped'

    if not getattr(settings, 'RESEND_API_KEY', ''):
        code = ERROR_EMAIL_NOT_CONFIGURED
        _record_failed(notification.pk, code, claim_attempts)
        logger.error(
            'Staff reply notification delivery failed: notification_id=%s '
            'message_id=%s conversation_id=%s',
            notification.pk, message_id, conversation_id,
        )
        return 'failed'

    try:
        provider_id = _send_via_resend_api(notification, recipient)
    except ValueError:
        # provider_id_missing: the API returned a 200 response with no valid
        # ID field.  Treat as failure rather than falsely marking sent.
        code = ERROR_PROVIDER_UNKNOWN
        try:
            _record_failed(notification.pk, code, claim_attempts)
        except Exception:
            logger.error(
                'Staff reply notification result update failed: '
                'notification_id=%s message_id=%s conversation_id=%s',
                notification.pk, message_id, conversation_id,
            )
        logger.error(
            'Staff reply notification delivery failed (no provider id): '
            'notification_id=%s message_id=%s conversation_id=%s',
            notification.pk, message_id, conversation_id,
        )
        return 'failed'
    except Exception as exc:
        code = _safe_error_code(exc)
        # HTTP 409 means the idempotency key was reused with a changed
        # payload.  This cannot be resolved by retrying the same key; move
        # to needs_review for manual investigation.
        if code == ERROR_IDEMPOTENCY_CONFLICT:
            try:
                _mark_needs_review(
                    notification.pk, ERROR_IDEMPOTENCY_CONFLICT, claim_attempts,
                )
            except Exception:
                logger.error(
                    'Staff reply notification result update failed: '
                    'notification_id=%s message_id=%s conversation_id=%s',
                    notification.pk, message_id, conversation_id,
                )
            logger.error(
                'Staff reply notification delivery failed (idempotency conflict): '
                'notification_id=%s message_id=%s conversation_id=%s',
                notification.pk, message_id, conversation_id,
            )
            return 'needs_review'
        try:
            _record_failed(notification.pk, code, claim_attempts)
        except Exception:
            logger.error(
                'Staff reply notification result update failed: '
                'notification_id=%s message_id=%s conversation_id=%s',
                notification.pk, message_id, conversation_id,
            )
        logger.error(
            'Staff reply notification delivery failed: notification_id=%s '
            'message_id=%s conversation_id=%s',
            notification.pk, message_id, conversation_id,
        )
        return 'failed'

    try:
        _record_sent(notification.pk, provider_id, claim_attempts)
    except Exception:
        logger.error(
            'Staff reply notification result update failed: '
            'notification_id=%s message_id=%s conversation_id=%s',
            notification.pk, message_id, conversation_id,
        )
        return 'failed'
    return 'sent'


def dispatch_notification_after_commit(notification_id):
    """Callback wrapper that never raises into the staff request thread."""
    try:
        dispatch_staff_reply_notification(notification_id)
    except Exception:
        logger.error(
            'Staff reply notification dispatch failed: notification_id=%s',
            notification_id,
        )


def recover_stale_notifications(now=None):
    """Move stale ``sending`` rows to retryable ``failed`` or ``needs_review``.

    A ``sending`` row whose ``last_attempt_at`` is older than
    ``stale_after_seconds()`` was likely left by a crashed process.

    The idempotency-window decision uses ``first_dispatch_at`` — the timestamp
    of the first ever claim — not ``last_attempt_at``, which advances on every
    retry.  Resend's 24-hour idempotency key retention period starts at first
    submission, so using ``last_attempt_at`` would allow a row to remain
    retryable indefinitely as long as retries keep resetting it.

    - If ``first_dispatch_at`` is set and within the idempotency window, the
      row moves to ``failed`` and is eligible for automatic retry.
    - If ``first_dispatch_at`` is set and older than the idempotency window,
      the row moves to ``needs_review``.
    - If ``first_dispatch_at`` is NULL (pre-migration row or unexpected state),
      the row is treated conservatively and moved to ``needs_review``.

    Returns a dict with 'failed' and 'needs_review' counts.
    """
    now = now or timezone.now()
    stale_cutoff = now - timedelta(seconds=stale_after_seconds())
    idempotency_cutoff = now - timedelta(seconds=idempotency_window_seconds())

    # Stale rows whose first_dispatch_at is recent enough to retry safely.
    failed_count = StaffReplyNotification.objects.filter(
        status=StaffReplyNotification.STATUS_SENDING,
    ).filter(
        Q(last_attempt_at__lte=stale_cutoff) | Q(last_attempt_at__isnull=True)
    ).filter(
        # first_dispatch_at set and within the idempotency window.
        first_dispatch_at__isnull=False,
        first_dispatch_at__gt=idempotency_cutoff,
    ).update(
        status=StaffReplyNotification.STATUS_FAILED,
        last_error_code=SKIP_STALE_CLAIM,
        updated_at=now,
    )

    # Stale rows whose first_dispatch_at is expired OR missing → needs_review.
    # Two separate UPDATE calls to keep the WHERE clauses simple and correct
    # on both PostgreSQL and SQLite.
    needs_review_expired = StaffReplyNotification.objects.filter(
        status=StaffReplyNotification.STATUS_SENDING,
        first_dispatch_at__lte=idempotency_cutoff,
    ).update(
        status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
        last_error_code=ERROR_UNCERTAIN_DELIVERY,
        updated_at=now,
    )
    needs_review_null = StaffReplyNotification.objects.filter(
        status=StaffReplyNotification.STATUS_SENDING,
        first_dispatch_at__isnull=True,
    ).filter(
        Q(last_attempt_at__lte=stale_cutoff) | Q(last_attempt_at__isnull=True)
    ).update(
        status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
        last_error_code=ERROR_UNCERTAIN_DELIVERY,
        updated_at=now,
    )
    needs_review_count = needs_review_expired + needs_review_null

    return {'failed': failed_count, 'needs_review': needs_review_count}


def retryable_notifications():
    """QuerySet of pending and retryable failed notifications.

    ``needs_review`` rows are intentionally excluded and never automatically
    retried.

    For ``failed`` rows, two additional conditions must hold:

    1. ``first_dispatch_at`` must be set (not NULL).  A failed row with
       ``first_dispatch_at=NULL`` and ``attempts > 0`` is a legacy pre-migration
       row whose original submission time is unknown; it must not be retried
       automatically.

    2. ``first_dispatch_at`` must be newer than the idempotency window cutoff.
       Resend's 24-hour key retention period starts at first submission.  Once
       the window has expired, retrying with the same key may deliver a
       duplicate; such rows must be moved to ``needs_review`` rather than
       retried.

    ``pending`` rows with ``attempts=0`` and ``first_dispatch_at=NULL`` remain
    eligible: they have never been dispatched and no prior submission exists.
    """
    now = timezone.now()
    idempotency_cutoff = now - timedelta(seconds=idempotency_window_seconds())
    return StaffReplyNotification.objects.filter(
        Q(status=StaffReplyNotification.STATUS_PENDING)
        | Q(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts__lt=max_attempts(),
            first_dispatch_at__isnull=False,
            first_dispatch_at__gt=idempotency_cutoff,
        )
    )
