"""Atomic rate limiting for public customer registration (Phase 1).

Design:

* Counters are stored in the database through ``RegistrationAttempt`` so all
  Gunicorn workers share the same state.
* Attempts are counted per keyed email hash and, when a safe client-IP source
  is configured, per client IP. Throttled requests are not counted again, so a
  lockout expires on its own.
* The email identifier is an HMAC-SHA256 digest keyed with ``SECRET_KEY``.
  Raw email addresses are never stored in this table.
* The check and the increment happen inside one transaction. On PostgreSQL,
  ``select_for_update()`` serialises concurrent requests for the same counter
  row. SQLite ignores ``select_for_update()``; its own database locking does
  not provide the same row-level guarantee, so concurrent behaviour must be
  validated on PostgreSQL.

Client IP handling
------------------
No request header is trusted by default. ``REMOTE_ADDR`` is also not assumed
to identify an individual customer: behind Render it is the shared proxy
address, so using it as an IP bucket would let a small number of requests
block every customer.

``TRUSTED_CLIENT_IP_HEADER`` accepts only an explicitly allowlisted,
proxy-owned single-value header (currently ``CF-Connecting-IP``). Arbitrary
names, including ``X-Forwarded-For``, ``Forwarded`` and ``X-Real-IP``, are
rejected with ``ImproperlyConfigured``. The header value must be one valid IP
address; comma-separated chains are rejected rather than guessing which entry
is trustworthy.

``REGISTRATION_IP_FALLBACK`` controls the no-header/missing-header behaviour:

* ``disabled`` (default): no IP bucket. The per-email limit still applies.
  This is the safe default on Render and when the deployment proxy contract
  has not been verified.
* ``remote_addr``: explicitly use the direct peer address as the IP bucket.
  Enable this only when ``REMOTE_ADDR`` is known to identify the visitor
  (for example a direct deployment). It is rejected on Render.

The trade-off is deliberate: disabling the unreliable IP bucket avoids a
site-wide lockout and avoids spoofable IP limits, but it means the per-email
limit alone cannot stop automated signups that use different email addresses.
"""
import hashlib
import hmac
import ipaddress
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from .models import RegistrationAttempt

# Only headers that the proxy contract has been verified to overwrite are
# allowed here. Add a name only after verifying that contract for the chosen
# deployment. In particular, never add X-Forwarded-For or Forwarded: clients
# can supply those before the proxy appends its own values.
ALLOWED_TRUSTED_IP_HEADERS = {
    'cf-connecting-ip': 'CF-Connecting-IP',
}

IP_FALLBACK_DISABLED = 'disabled'
IP_FALLBACK_REMOTE_ADDR = 'remote_addr'
ALLOWED_IP_FALLBACKS = {IP_FALLBACK_DISABLED, IP_FALLBACK_REMOTE_ADDR}


def _window():
    return timedelta(minutes=getattr(settings, 'REGISTRATION_THROTTLE_MINUTES', 15))


def _threshold(scope):
    if scope == RegistrationAttempt.SCOPE_EMAIL:
        return getattr(settings, 'REGISTRATION_MAX_PER_EMAIL', 3)
    return getattr(settings, 'REGISTRATION_MAX_PER_IP', 10)


def normalize_email(raw):
    """Normalize a submitted email for hashing (strip + casefold)."""
    return (raw or '').strip().casefold()


def keyed_email_identifier(email):
    """Return an irreversible keyed identifier for an email address."""
    normalized = normalize_email(email)
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        normalized.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def _valid_ip(value):
    value = (value or '').strip()
    if not value:
        return ''
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return ''


def _configured_trusted_header():
    """Return the canonical trusted header name, or '' if none is configured.

    Reject unknown names instead of silently building an arbitrary ``HTTP_*``
    lookup. This keeps a configuration mistake from trusting client data.
    """
    raw = (getattr(settings, 'TRUSTED_CLIENT_IP_HEADER', '') or '').strip()
    if not raw:
        return ''
    canonical = ALLOWED_TRUSTED_IP_HEADERS.get(raw.lower())
    if canonical is None:
        raise ImproperlyConfigured(
            'TRUSTED_CLIENT_IP_HEADER must be empty or one of the verified '
            f'proxy headers: {", ".join(sorted(ALLOWED_TRUSTED_IP_HEADERS.values()))}. '
            'Forwarded/X-Forwarded-For/X-Real-IP are not trusted.'
        )
    return canonical


def _ip_fallback_mode():
    raw = getattr(settings, 'REGISTRATION_IP_FALLBACK', IP_FALLBACK_DISABLED)
    mode = (raw or '').strip().lower()
    if mode not in ALLOWED_IP_FALLBACKS:
        raise ImproperlyConfigured(
            'REGISTRATION_IP_FALLBACK must be "disabled" or "remote_addr".'
        )
    return mode


def client_ip(request):
    """Resolve the client IP used for registration throttling.

    Only an allowlisted, verified header is considered. If it is not present
    or is not one valid IP address, ``REGISTRATION_IP_FALLBACK`` decides
    whether to use ``REMOTE_ADDR`` or skip the IP bucket (return '').
    """
    header = _configured_trusted_header()
    if header:
        meta_key = 'HTTP_' + header.upper().replace('-', '_')
        trusted_value = _valid_ip(request.META.get(meta_key, ''))
        if trusted_value:
            return trusted_value

    if _ip_fallback_mode() == IP_FALLBACK_REMOTE_ADDR:
        return _valid_ip(request.META.get('REMOTE_ADDR', ''))
    return ''


def _counter_pairs(request, email):
    """Return the active (scope, value) counter keys in lock order.

    Sorting by scope/value gives every transaction the same lock order, which
    prevents deadlocks between the email and IP rows.
    """
    pairs = []
    normalized = normalize_email(email)
    if normalized:
        pairs.append((RegistrationAttempt.SCOPE_EMAIL,
                      keyed_email_identifier(normalized)))
    ip_value = client_ip(request)
    if ip_value:
        pairs.append((RegistrationAttempt.SCOPE_IP, ip_value))
    return sorted(pairs, key=lambda pair: (pair[0], pair[1]))


def throttle_remaining(request, email):
    """Read-only check: seconds until this request may proceed, or ``None``."""
    now = timezone.now()
    duration = _window()
    remaining = None

    for scope, value in _counter_pairs(request, email):
        row = RegistrationAttempt.objects.filter(
            scope=scope, value=value).first()
        if row is None or row.attempts < _threshold(scope):
            continue
        seconds = int((duration - (now - row.last_attempt_at)).total_seconds())
        if seconds > 0:
            remaining = max(remaining or 0, seconds)
    return remaining


def claim_registration_attempt(request, email):
    """Atomically check both limits and record one attempt if allowed.

    Returns the lockout seconds when blocked, or ``None`` after incrementing
    the email and/or IP counters. A blocked call does not increment counters.
    Database errors propagate to the caller, which must fail closed rather
    than treating the request as allowed.
    """
    # Cheap read-only fast path: do not create rows for an already-blocked
    # request. The authoritative decision still happens under row locks below.
    remaining = throttle_remaining(request, email)
    if remaining is not None:
        return remaining

    pairs = _counter_pairs(request, email)
    if not pairs:
        return None

    now = timezone.now()
    duration = _window()

    with transaction.atomic():
        locked_rows = []
        for scope, value in pairs:
            # get_or_create handles the first-request insert race through the
            # unique (scope, value) constraint. Re-select with FOR UPDATE so
            # the decision uses the current committed row under a lock.
            row, _ = RegistrationAttempt.objects.get_or_create(
                scope=scope, value=value,
                defaults={'attempts': 0, 'last_attempt_at': now},
            )
            locked_rows.append((
                scope,
                RegistrationAttempt.objects.select_for_update().get(pk=row.pk),
            ))

        # Check every locked row before changing either counter. If one scope
        # is blocked, the request is rejected without incrementing any row.
        remaining = None
        for scope, row in locked_rows:
            if row.attempts < _threshold(scope):
                continue
            seconds = int(
                (duration - (now - row.last_attempt_at)).total_seconds()
            )
            if seconds > 0:
                remaining = max(remaining or 0, seconds)
        if remaining is not None:
            return remaining

        for scope, row in locked_rows:
            if now - row.last_attempt_at >= duration:
                row.attempts = 1
            else:
                row.attempts += 1
            row.last_attempt_at = now
            row.save(update_fields=['attempts', 'last_attempt_at'])

    return None


def register_attempt(request, email):
    """Backward-compatible alias for the atomic claim operation.

    Returns the remaining lockout seconds when blocked, otherwise ``None``.
    New code should call ``claim_registration_attempt`` directly.
    """
    return claim_registration_attempt(request, email)


def cleanup_expired_attempts(batch_size=500):
    """Delete counters older than the active window in bounded batches."""
    if batch_size < 1:
        raise ValueError('batch_size must be at least 1')
    cutoff = timezone.now() - _window()
    total_deleted = 0
    while True:
        batch_ids = list(
            RegistrationAttempt.objects
            .filter(last_attempt_at__lt=cutoff)
            .order_by('pk')
            .values_list('pk', flat=True)[:batch_size]
        )
        if not batch_ids:
            break
        # Re-apply the cutoff during DELETE: a row refreshed after the SELECT
        # must not be removed while it is active again.
        deleted, _ = (
            RegistrationAttempt.objects
            .filter(pk__in=batch_ids, last_attempt_at__lt=cutoff)
            .delete()
        )
        total_deleted += deleted
    return total_deleted


def lockout_message(remaining_seconds):
    """Friendly, information-safe throttling message."""
    minutes = max(1, -(-remaining_seconds // 60))
    unit = 'minute' if minutes == 1 else 'minutes'
    return (
        f'Too many registration attempts. Please try again in '
        f'{minutes} {unit}.'
    )
