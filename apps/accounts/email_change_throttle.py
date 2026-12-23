"""Rate limiting for email-change requests (Phase 6 Step 4).

Deliberately separate from every other throttle limiter in this project.
Counters are stored in the database so all Gunicorn workers share state.
The user counter key is the account's numeric PK (never an email address).

Configuration (Django settings):
* ``EMAIL_CHANGE_MAX_PER_USER`` (default 3)  — per-account threshold.
* ``EMAIL_CHANGE_MAX_PER_IP``   (default 10) — per-IP threshold.
* ``EMAIL_CHANGE_THROTTLE_MINUTES`` (default 60) — sliding window.
"""
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Case, F, Value, When
from django.utils import timezone

from . import client_ip
from .models import EmailChangeAttempt


def _window():
    return timedelta(
        minutes=getattr(settings, 'EMAIL_CHANGE_THROTTLE_MINUTES', 60)
    )


def _threshold(scope):
    if scope == EmailChangeAttempt.SCOPE_USER:
        return getattr(settings, 'EMAIL_CHANGE_MAX_PER_USER', 3)
    return getattr(settings, 'EMAIL_CHANGE_MAX_PER_IP', 10)


def _client_ip(request):
    return client_ip.get_client_ip(request)


def throttle_remaining(request, user):
    """Seconds until another request may proceed, or ``None`` when allowed."""
    now = timezone.now()
    duration = _window()
    remaining = None
    pairs = (
        (EmailChangeAttempt.SCOPE_USER, str(user.pk) if user else None),
        (EmailChangeAttempt.SCOPE_IP, _client_ip(request)),
    )
    for scope, value in pairs:
        if not value:
            continue
        row = EmailChangeAttempt.objects.filter(
            scope=scope, value=value
        ).first()
        if row is None or row.attempts < _threshold(scope):
            continue
        seconds = int(
            (duration - (now - row.last_attempt_at)).total_seconds()
        )
        if seconds > 0:
            remaining = max(remaining or 0, seconds)
    return remaining


def _increment_counter(scope, value, now, duration):
    cutoff = now - duration
    for _ in range(3):
        row, _ = EmailChangeAttempt.objects.get_or_create(
            scope=scope, value=value,
            defaults={'attempts': 0, 'last_attempt_at': now},
        )
        updated = EmailChangeAttempt.objects.filter(pk=row.pk).update(
            attempts=Case(
                When(last_attempt_at__lte=cutoff, then=Value(1)),
                default=F('attempts') + 1,
            ),
            last_attempt_at=now,
        )
        if updated:
            return
    raise DatabaseError('Could not update email-change throttle counter.')


def register_email_change_request(request, user):
    """Record one request for the user PK + reliable IP.

    Called for every syntactically valid submission, regardless of whether
    the address is available or whether Resend delivers the email.
    """
    now = timezone.now()
    duration = _window()
    pairs = (
        (EmailChangeAttempt.SCOPE_USER, str(user.pk) if user else None),
        (EmailChangeAttempt.SCOPE_IP, _client_ip(request)),
    )
    with transaction.atomic():
        for scope, value in pairs:
            if not value:
                continue
            _increment_counter(scope, value, now, duration)
