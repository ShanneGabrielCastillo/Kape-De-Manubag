"""Rate limiting for password-reset requests (Phase 5C).

Deliberately separate from the login brute-force limiter
(``apps.accounts.bruteforce``): the login limiter stores raw usernames
and *deletes* counters on successful login — both semantics are wrong
for password-reset throttling, where the reset target must not be
stored in plaintext and a successful login by one person must never
erase another account's reset protection.

Design (mirrors the login limiter's sliding-window pattern):

* Failed/total requests are counted per *keyed email hash* and per
  *client IP* (two independent counters). When either counter reaches
  its threshold, further requests are throttled for a cooldown period.
* The email identifier is a keyed one-way hash — HMAC-SHA256 over the
  casefolded address with the deployment ``SECRET_KEY`` — so throttle
  records never contain raw email addresses and cannot be reversed to
  enumerate staff addresses even if the table leaks.
* The check runs *before* any account lookup or email delivery, so a
  throttled request never touches user rows and never sends mail.
* Throttled requests are deliberately NOT counted: a stale counter can
  never extend its own lockout, so throttling is temporary and a person
  who reaches the limit can request again once the window expires.

Configuration (Django settings, all optional):

* ``RESET_MAX_PER_EMAIL``   (default 3)  — per-address threshold.
* ``RESET_MAX_PER_IP``      (default 10) — per-IP threshold, kept higher
  so several legitimate staff resets from one office IP do not collide.
* ``RESET_THROTTLE_MINUTES`` (default 15) — cooldown length.

Limits are intentionally aligned with the login limiter's shape
(per-username 5 / per-IP 10 / 15 minutes): reset emails are low-volume
operational mail, so a small per-address quota stops mailbox flooding
while the higher per-IP quota tolerates shared office addresses.
"""
import hashlib
import hmac
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Case, F, Value, When
from django.utils import timezone

from . import client_ip
from .models import PasswordResetAttempt


def _window():
    return timedelta(minutes=getattr(settings, 'RESET_THROTTLE_MINUTES', 15))


def _threshold(scope):
    if scope == PasswordResetAttempt.SCOPE_EMAIL:
        return getattr(settings, 'RESET_MAX_PER_EMAIL', 3)
    return getattr(settings, 'RESET_MAX_PER_IP', 10)


def normalize_email(raw):
    """Normalize a submitted email for hashing (strip + casefold).

    One consistent normalization for the per-email counter regardless of
    how the address is typed ('User@Example.COM ' == 'user@example.com').
    The view's account lookup stays ``email__iexact`` — unchanged."""
    return (raw or '').strip().casefold()


def keyed_email_identifier(email):
    """One-way keyed identifier for the requested email address.

    HMAC-SHA256 keyed with the deployment SECRET_KEY over the normalized
    address: not reversible without the secret, so the throttle table
    never stores (or leaks) raw email addresses."""
    normalized = normalize_email(email)
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'),
        normalized.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()


def _client_ip(request):
    """Return the reliable client IP, or '' when no IP bucket is safe."""
    return client_ip.get_client_ip(request)


def throttle_remaining(request, email):
    """Seconds until this request may proceed, or ``None`` if allowed.

    Returns the longer of the per-email and per-IP windows. A counter only
    throttles while its most recent request is still inside the window, so
    every throttle expires on its own — no permanent lockout."""
    now = timezone.now()
    duration = _window()
    remaining = None

    pairs = (
        (PasswordResetAttempt.SCOPE_EMAIL,
         keyed_email_identifier(email) if email else None),
        (PasswordResetAttempt.SCOPE_IP, _client_ip(request)),
    )
    for scope, value in pairs:
        if not value:
            continue
        row = PasswordResetAttempt.objects.filter(
            scope=scope, value=value).first()
        if row is None or row.attempts < _threshold(scope):
            continue
        seconds = int((duration - (now - row.last_attempt_at)).total_seconds())
        if seconds > 0:
            remaining = max(remaining or 0, seconds)
    return remaining


def _increment_counter(scope, value, now, duration):
    """Atomically increment one counter, resetting an expired window.

    The conditional UPDATE runs in one SQL statement, so concurrent requests
    cannot lose increments. A missing row is retried a bounded number of
    times (for example, if cleanup removed a stale row concurrently).
    """
    cutoff = now - duration
    for _ in range(3):
        row, _ = PasswordResetAttempt.objects.get_or_create(
            scope=scope, value=value,
            defaults={'attempts': 0, 'last_attempt_at': now},
        )
        updated = PasswordResetAttempt.objects.filter(pk=row.pk).update(
            attempts=Case(
                When(last_attempt_at__lte=cutoff, then=Value(1)),
                default=F('attempts') + 1,
            ),
            last_attempt_at=now,
        )
        if updated:
            return
    raise DatabaseError('Could not update password-reset counter.')


def register_reset_request(request, email):
    """Record one accepted request for the hashed email + reliable IP.

    Called for every accepted submission — eligible or not — so attackers
    probing unknown addresses hit exactly the same counters as real ones.
    Both counters update in one transaction; a database error rolls both
    back.
    """
    now = timezone.now()
    duration = _window()
    email_value = keyed_email_identifier(email) if email else None

    pairs = (
        (PasswordResetAttempt.SCOPE_EMAIL, email_value),
        (PasswordResetAttempt.SCOPE_IP, _client_ip(request)),
    )
    with transaction.atomic():
        for scope, value in pairs:
            if not value:
                continue
            _increment_counter(scope, value, now, duration)
