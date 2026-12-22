"""
Brute-force login protection for the Kape De Manubag login view.

Failed logins are counted per *username* and per *client IP* (two independent
counters). When either counter reaches its threshold, that username and/or IP
is temporarily locked out for a cooldown period. The checks run *before*
authentication, so during a lockout no credential is ever verified and the
lockout is never extended by continued hammering.

Deliberate anti-enumeration properties:

* Every failed attempt is recorded regardless of whether the username exists,
  so the lockout message and behaviour are identical for known and unknown
  accounts.
* Counters use a sliding window: attempts older than the cooldown period are
  forgotten, so a stale counter can never lock anyone out.

Configuration (Django settings, all optional):

* ``LOGIN_MAX_ATTEMPTS_PER_USERNAME`` (default 5)  — per-account threshold.
* ``LOGIN_MAX_ATTEMPTS_PER_IP`` (default 10)        — per-IP threshold, kept
  higher so staff sharing one office/public IP are not locked out by one
  colleague's mistakes.
* ``LOGIN_LOCKOUT_MINUTES`` (default 15)            — cooldown length.
"""
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Case, F, Value, When
from django.utils import timezone

from . import client_ip
from .models import FailedLoginAttempt


def _lockout_duration():
    return timedelta(minutes=getattr(settings, 'LOGIN_LOCKOUT_MINUTES', 15))


def _threshold(scope):
    if scope == FailedLoginAttempt.SCOPE_USERNAME:
        return getattr(settings, 'LOGIN_MAX_ATTEMPTS_PER_USERNAME', 5)
    return getattr(settings, 'LOGIN_MAX_ATTEMPTS_PER_IP', 10)


def normalize_username(raw):
    """Normalize a submitted username for counting (strip + casefold)."""
    return (raw or '').strip().casefold()


def _client_ip(request):
    """Return the reliable client IP, or '' when no IP bucket is safe.

    Uses the shared resolver (``client_ip``): no forwarded header is trusted
    by default, and on Render production the shared proxy address is not used
    as a global bucket.
    """
    return client_ip.get_client_ip(request)


def _increment_counter(scope, value, now, duration):
    """Atomically increment one counter, resetting an expired window.

    The conditional UPDATE runs in one SQL statement, so concurrent failures
    cannot lose increments. A missing row (for example, removed by cleanup
    between get_or_create and update) is retried a bounded number of times.
    """
    cutoff = now - duration
    for _ in range(3):
        row, _ = FailedLoginAttempt.objects.get_or_create(
            scope=scope, value=value,
            defaults={'attempts': 0, 'last_attempt_at': now},
        )
        updated = FailedLoginAttempt.objects.filter(pk=row.pk).update(
            attempts=Case(
                When(last_attempt_at__lte=cutoff, then=Value(1)),
                default=F('attempts') + 1,
            ),
            last_attempt_at=now,
        )
        if updated:
            return
    raise DatabaseError('Could not update failed-login counter.')


def register_failed_attempt(request):
    """Record one failed login for the submitted username and reliable IP.

    Counters reset automatically once older than the lockout window, so a
    handful of mistakes spread over days never adds up to a lockout. Both
    counters update in one transaction; a database error rolls both back.
    """
    username = normalize_username(request.POST.get('username'))
    ip = _client_ip(request)
    now = timezone.now()
    duration = _lockout_duration()

    pairs = (
        (FailedLoginAttempt.SCOPE_USERNAME, username),
        (FailedLoginAttempt.SCOPE_IP, ip),
    )
    with transaction.atomic():
        for scope, value in pairs:
            if not value:
                continue
            _increment_counter(scope, value, now, duration)


def get_lockout_remaining(request):
    """Seconds left in any active lockout for this request, or ``None``.

    Returns the longer of the username/IP lockouts. A lockout is active only
    while the most recent attempt is still inside the cooldown window, so it
    always expires on its own.
    """
    username = normalize_username(request.POST.get('username'))
    ip = _client_ip(request)
    now = timezone.now()
    duration = _lockout_duration()

    remaining = None
    for scope, value in (
        (FailedLoginAttempt.SCOPE_USERNAME, username),
        (FailedLoginAttempt.SCOPE_IP, ip),
    ):
        if not value:
            continue
        row = FailedLoginAttempt.objects.filter(scope=scope, value=value).first()
        if row is None or row.attempts < _threshold(scope):
            continue
        seconds = int((duration - (now - row.last_attempt_at)).total_seconds())
        if seconds > 0:
            remaining = max(remaining or 0, seconds)
    return remaining


def clear_failed_attempts_for(username, ip):
    """Reset only the known username's counter (e.g. after MFA success).

    ``ip`` is kept for caller compatibility and is deliberately not cleared:
    a successful login must not erase the shared IP counter or another
    username's protection.
    """
    del ip
    normalized = normalize_username(username)
    if not normalized:
        return
    FailedLoginAttempt.objects.filter(
        scope=FailedLoginAttempt.SCOPE_USERNAME, value=normalized,
    ).delete()


def clear_failed_attempts(request):
    """Reset only the submitted username's counter after a successful login.

    The shared IP counter and every other username's counter remain intact.
    """
    normalized = normalize_username(request.POST.get('username'))
    if not normalized:
        return
    FailedLoginAttempt.objects.filter(
        scope=FailedLoginAttempt.SCOPE_USERNAME, value=normalized,
    ).delete()


def lockout_message(remaining_seconds):
    """Friendly, information-safe message shown while a lockout is active."""
    minutes = max(1, -(-remaining_seconds // 60))   # ceil division
    unit = 'minute' if minutes == 1 else 'minutes'
    return (
        f'Too many failed login attempts. Please try again in '
        f'{minutes} {unit}.'
    )
