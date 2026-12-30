"""Email OTP authentication service.

Security model
--------------
* Six-digit OTP generated with ``secrets.randbelow(1_000_000)`` and formatted
  with leading zeros.
* Only a keyed HMAC-SHA256 digest is stored. The key is derived from
  ``SECRET_KEY`` with HKDF and a dedicated salt/info string. The HMAC binds the
  hash version, user, challenge UUID, purpose, and OTP.
* The plaintext OTP is never stored in the database, session, logs, audit
  metadata, URLs, or browser storage. It is only rendered into the email body
  sent to the account's registered address.
* Challenges are one-time use. Consumption uses a conditional database update
  so concurrent verification can only succeed once (row locks also serialize
  PostgreSQL transactions).
* Resending rotates the OTP on the same challenge row, keeps attempts
  cumulative, and invalidates the previous OTP immediately.
* Throttles are stored in ``EmailOTPThrottle`` with transactional row locking
  and deterministic account/IP scope ordering.
* The authenticated session proof is a server-side session record checked on
  every request by ``EmailOTPProofMiddleware``.
"""
import hashlib
import hmac
import logging
import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from functools import lru_cache

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DatabaseError, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from kape_de_manubag import email_transport

from . import client_ip
from .models import (
    CustomUser, EmailOTPChallenge, EmailOTPThrottle, normalize_email,
)

logger = logging.getLogger(__name__)

SESSION_PENDING = 'email_otp_pending'
SESSION_PROOF = 'email_otp_proof'
PROOF_METHOD = 'email_otp'
HASH_FORMAT_VERSION = 1

OTP_LENGTH = 6
OTP_TTL_SECONDS = 300
PENDING_LOGIN_WINDOW_SECONDS = 900
RESEND_COOLDOWN_SECONDS = 60
MAX_ATTEMPTS_PER_CHALLENGE = 5

_DEFAULT_LIMITS = {
    EmailOTPThrottle.SCOPE_SEND_USER: ('EMAIL_OTP_SEND_MAX_PER_ACCOUNT', 10, 3600),
    EmailOTPThrottle.SCOPE_SEND_IP: ('EMAIL_OTP_SEND_MAX_PER_IP', 30, 3600),
    EmailOTPThrottle.SCOPE_RESEND_USER: ('EMAIL_OTP_RESEND_MAX_PER_ACCOUNT', 5, 3600),
    EmailOTPThrottle.SCOPE_RESEND_IP: ('EMAIL_OTP_RESEND_MAX_PER_IP', 20, 3600),
    EmailOTPThrottle.SCOPE_VERIFY_USER: (
        'EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT', 10, 900,
    ),
    EmailOTPThrottle.SCOPE_VERIFY_IP: (
        'EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP', 20, 900,
    ),
}

_SAFE_MESSAGES = {
    'account_inactive': 'This account is not active.',
    'email_missing': (
        'This account does not have a usable email address. '
        'Contact an administrator.'
    ),
    'email_invalid': (
        'This account does not have a usable email address. '
        'Contact an administrator.'
    ),
    'rate_limited': 'Too many requests. Please try again later.',
    'resend_cooldown': 'Please wait before requesting another code.',
    'no_pending': 'Your verification session has ended. Please sign in again.',
    'invalid_code': 'That code is invalid. Check the six-digit code and try again.',
    'expired': 'That code has expired. Request a new code.',
    'attempt_limit': 'Too many incorrect attempts. Request a new code.',
    'auth_rejected': 'Please sign in again.',
    'invalid_request': 'That request could not be completed.',
}
_DELIVERY_MESSAGE = (
    'We could not send a verification code right now. Please try again shortly.'
)


class EmailOTPError(Exception):
    """A safe error raised by the email OTP service."""

    def __init__(self, code, *, retry_after=None):
        self.code = code
        self.retry_after = retry_after
        if code in _SAFE_MESSAGES:
            self.message = _SAFE_MESSAGES[code]
        elif code.startswith('provider_') or code in (
            'email_not_configured', 'uncertain_delivery', 'idempotency_conflict',
        ):
            self.message = _DELIVERY_MESSAGE
        else:
            self.message = _SAFE_MESSAGES['invalid_request']
        super().__init__(self.code)


# ── Keyed HMAC primitives ────────────────────────────────────────────────────

@lru_cache(maxsize=8)
def _derived_key(secret_key):
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b'kape-de-manubag-email-otp-v1',
        info=b'email-otp-hmac-sha256',
    )
    return hkdf.derive(str(secret_key).encode('utf-8'))


def _hmac_hex(*parts):
    key = _derived_key(settings.SECRET_KEY)
    message = '\x1f'.join(str(part) for part in parts).encode('utf-8')
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def generate_otp():
    """Return a cryptographically secure six-digit OTP string."""
    return f'{secrets.randbelow(1_000_000):06d}'


def otp_hmac(user_id, challenge_id, purpose, otp, *,
             version=HASH_FORMAT_VERSION):
    return _hmac_hex(
        'otp', version, user_id, str(challenge_id), purpose, otp,
    )


def session_binding_hash(binding_token):
    return _hmac_hex('session', binding_token)


def recipient_binding_hash(email):
    return _hmac_hex(
        'recipient', normalize_email(email).casefold(),
    )


def account_binding_hash(user):
    return _hmac_hex('account', user.pk, user.get_username())


def _otp_matches(challenge, otp):
    expected = otp_hmac(
        challenge.user_id,
        challenge.challenge_id,
        challenge.purpose,
        otp,
        version=challenge.hash_format_version,
    )
    return constant_time_compare(expected, challenge.otp_hmac_hash)


# ── Email/account validation and masking ─────────────────────────────────────

def email_is_usable(email):
    value = normalize_email(email)
    if not value:
        return False
    try:
        validate_email(value)
    except ValidationError:
        return False
    return True


def validate_account_for_otp(user):
    if user is None or not getattr(user, 'is_active', False):
        raise EmailOTPError('account_inactive')
    email = normalize_email(getattr(user, 'email', ''))
    if not email:
        raise EmailOTPError('email_missing')
    if not email_is_usable(email):
        raise EmailOTPError('email_invalid')


def mask_email(email):
    """Mask an address for display: ``a***@example.com``."""
    value = normalize_email(email)
    if not value or '@' not in value:
        return ''
    local, domain = value.rsplit('@', 1)
    if not local:
        return ''
    if len(local) <= 1:
        visible = '*'
    else:
        visible = local[0] + '***'
    return f'{visible}@{domain}'


# ── Settings helpers ─────────────────────────────────────────────────────────

def _ttl_seconds():
    return int(getattr(settings, 'EMAIL_OTP_TTL_SECONDS', OTP_TTL_SECONDS))


def _pending_window_seconds():
    return int(getattr(
        settings, 'EMAIL_OTP_PENDING_WINDOW_SECONDS',
        PENDING_LOGIN_WINDOW_SECONDS,
    ))


def _resend_cooldown_seconds():
    return int(getattr(
        settings, 'EMAIL_OTP_RESEND_COOLDOWN_SECONDS',
        RESEND_COOLDOWN_SECONDS,
    ))


def _max_attempts():
    return int(getattr(
        settings, 'EMAIL_OTP_MAX_ATTEMPTS', MAX_ATTEMPTS_PER_CHALLENGE,
    ))


def _scope_limits(scope):
    setting_name, default_limit, default_window = _DEFAULT_LIMITS[scope]
    return (
        int(getattr(settings, setting_name, default_limit)),
        int(getattr(settings, setting_name + '_WINDOW_SECONDS', default_window)),
    )


def _client_ip(request):
    return client_ip.get_client_ip(request)


@contextmanager
def _safe_email_otp_transaction(operation):
    """Roll back and convert database failures into the safe service error."""
    try:
        with transaction.atomic():
            yield
    except DatabaseError:
        logger.error('Email OTP %s failed (database error)', operation)
        raise EmailOTPError('invalid_request')


def _scope_pairs(scopes, user, request):
    ip = _client_ip(request)
    pairs = []
    for scope in scopes:
        if scope.endswith('_user'):
            if user is not None:
                pairs.append((scope, str(user.pk)))
        else:
            if ip:
                pairs.append((scope, ip))
    # Deterministic order avoids deadlocks when two requests lock both the
    # account and IP throttle rows.
    pairs.sort(key=lambda item: (item[0], item[1]))
    return pairs


def _remaining_seconds(row, limit, window, now):
    if row is None or row.attempt_count < limit:
        return None
    elapsed = (now - row.window_start).total_seconds()
    remaining = int(window.total_seconds() - elapsed)
    if remaining <= 0:
        return None
    return max(1, remaining)


def throttle_remaining(scope, value, now=None):
    """Return seconds until a throttle allows another action, or ``None``."""
    if not value:
        return None
    now = now or timezone.now()
    limit, window_seconds = _scope_limits(scope)
    row = EmailOTPThrottle.objects.filter(scope=scope, value=value).first()
    return _remaining_seconds(row, limit, timedelta(seconds=window_seconds), now)


def _check_throttle_limits(pairs, now):
    remaining = None
    for scope, value in pairs:
        limit, window_seconds = _scope_limits(scope)
        row = EmailOTPThrottle.objects.filter(scope=scope, value=value).first()
        seconds = _remaining_seconds(
            row, limit, timedelta(seconds=window_seconds), now,
        )
        if seconds is not None:
            remaining = max(remaining or 0, seconds)
    if remaining is not None:
        raise EmailOTPError('rate_limited', retry_after=remaining)


def _lock_throttle_rows(pairs, now):
    """Lock throttle rows in deterministic order; caller in transaction."""
    locked = []
    for scope, value in sorted(pairs):
        limit, window_seconds = _scope_limits(scope)
        row, _created = EmailOTPThrottle.objects.get_or_create(
            scope=scope,
            value=value,
            defaults={
                'attempt_count': 0,
                'window_start': now,
                'last_attempt_at': now,
            },
        )
        row = EmailOTPThrottle.objects.select_for_update().get(pk=row.pk)
        locked.append((
            row, limit, timedelta(seconds=window_seconds),
        ))
    return locked


def _check_locked_throttle_limits(locked, now):
    """Check limits while holding row locks; never increments counters."""
    remaining = None
    for row, limit, window in locked:
        seconds = _remaining_seconds(row, limit, window, now)
        if seconds is not None:
            remaining = max(remaining or 0, seconds)
    if remaining is not None:
        raise EmailOTPError('rate_limited', retry_after=remaining)


def _increment_locked_throttles(locked, now, *, enforce_limit=True):
    """Increment already-locked counters, enforcing limits atomically.

    Check every locked row before saving any increment. If a later row would
    exceed its limit, no earlier row is written, so a caller that catches the
    safe error cannot accidentally commit a partial increment.
    """
    for row, limit, window in locked:
        if row.window_start <= now - window:
            row.attempt_count = 0
            row.window_start = now
        if enforce_limit and row.attempt_count >= limit:
            remaining = _remaining_seconds(row, limit, window, now)
            raise EmailOTPError(
                'rate_limited',
                retry_after=remaining or 1,
            )

    for row, limit, window in locked:
        row.attempt_count += 1
        row.last_attempt_at = now
        row.save(update_fields=[
            'attempt_count', 'window_start', 'last_attempt_at', 'updated_at',
        ])


def _claim_throttles(pairs, now, *, enforce_limit=True):
    """Atomically increment counters; caller must be inside a transaction."""
    locked = _lock_throttle_rows(pairs, now)
    _increment_locked_throttles(locked, now, enforce_limit=enforce_limit)


# ── Audit logging (safe, best effort, outside state transactions) ────────────

def _log_event(user, action, challenge, *, detail=''):
    from apps.audit.services import log_action
    try:
        # A savepoint keeps a failed audit INSERT from leaving an enclosing
        # challenge/auth transaction unusable. Audit is always best effort.
        with transaction.atomic():
            log_action(
                user,
                action,
                challenge,
                detail=detail[:500],
            )
    except Exception:
        # Audit logging is best effort and must never break authentication.
        logger.error('Email OTP audit write failed (action=%s)', action)


# ── Pending session state ────────────────────────────────────────────────────

def set_pending_session(request, challenge, binding, *, next_url='', extra=None):
    request.session[SESSION_PENDING] = {
        'challenge_id': str(challenge.challenge_id),
        'binding': binding,
        'uid': challenge.user_id,
        'purpose': challenge.purpose,
        'next': next_url or '',
        'issued_at': int(time.time()),
        'extra': extra or {},
    }


def get_pending_session(request):
    data = request.session.get(SESSION_PENDING)
    if not isinstance(data, dict):
        return None
    try:
        return {
            'challenge_id': str(data['challenge_id']),
            'binding': str(data['binding']),
            'uid': int(data['uid']),
            'purpose': str(data['purpose']),
            'next': str(data.get('next') or ''),
            'issued_at': int(data.get('issued_at') or 0),
            'extra': data.get('extra') if isinstance(data.get('extra'), dict) else {},
        }
    except (KeyError, TypeError, ValueError):
        return None


def clear_pending_session(request):
    request.session.pop(SESSION_PENDING, None)
    # Legacy TOTP pending login state must never survive alongside email OTP.
    request.session.pop('mfa_pending', None)


# ── Delivery ─────────────────────────────────────────────────────────────────

def otp_idempotency_key(challenge, generation):
    return f'kdm-email-otp-{challenge.challenge_id}-{int(generation)}'


def _send_challenge_email(challenge, otp, generation):
    user = CustomUser.objects.filter(pk=challenge.user_id).first()
    if user is None:
        raise EmailOTPError('account_inactive')
    subject = 'Kape De Manubag — Your sign-in verification code'
    if challenge.purpose == EmailOTPChallenge.PURPOSE_EMAIL_CHANGE:
        subject = 'Kape De Manubag — Confirm your email change'
    body = render_to_string('accounts/email_otp_email.html', {
        'user': user,
        'otp': otp,
        'purpose': challenge.purpose,
        'expires_minutes': max(1, _ttl_seconds() // 60),
        'site_name': 'Kape De Manubag',
    })
    try:
        provider_id = email_transport.send_email(
            user.email,
            subject,
            body,
            idempotency_key=otp_idempotency_key(challenge, generation),
            timeout=email_transport.timeout_seconds(),
            user_agent='kdm-email-otp/1',
        )
    except email_transport.EmailTransportError as exc:
        code = exc.code
        try:
            EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
                delivery_status=EmailOTPChallenge.STATUS_FAILED,
                delivery_error_code=code[:64],
            )
        except DatabaseError:
            logger.error(
                'Email OTP delivery failure state update failed (database error)'
            )
        _log_event(
            user, 'email_otp.delivery_failed', challenge,
            detail=f'purpose={challenge.purpose} code={code}',
        )
        raise EmailOTPError(code) from exc
    except Exception:
        code = email_transport.ERROR_PROVIDER_UNKNOWN
        try:
            EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
                delivery_status=EmailOTPChallenge.STATUS_FAILED,
                delivery_error_code=code,
            )
        except DatabaseError:
            logger.error(
                'Email OTP delivery failure state update failed (database error)'
            )
        _log_event(
            user, 'email_otp.delivery_failed', challenge,
            detail=f'purpose={challenge.purpose} code={code}',
        )
        raise EmailOTPError(code)

    try:
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            delivery_status=EmailOTPChallenge.STATUS_SENT,
            delivery_error_code='',
            provider_message_id=provider_id[:255],
        )
    except DatabaseError:
        logger.error('Email OTP delivery status update failed (database error)')
        raise EmailOTPError('invalid_request')
    challenge.delivery_status = EmailOTPChallenge.STATUS_SENT
    challenge.delivery_error_code = ''
    challenge.provider_message_id = provider_id[:255]
    _log_event(
        user, 'email_otp.delivery_succeeded', challenge,
        detail=f'purpose={challenge.purpose}',
    )
    return provider_id


# ── Challenge creation, resend, verification ─────────────────────────────────

def start_challenge(request, user, purpose, *, next_url='', extra=None):
    """Create and send one OTP challenge. No authenticated session is created.

    Returns the challenge on success. Raises ``EmailOTPError`` on invalid
    account/email, throttle, or delivery failure. On delivery failure the
    pending session is cleared so no challenge can be verified.
    """
    if purpose not in dict(EmailOTPChallenge.PURPOSE_CHOICES):
        raise EmailOTPError('invalid_request')
    validate_account_for_otp(user)

    now = timezone.now()
    ttl = _ttl_seconds()
    pending_window = _pending_window_seconds()
    old_pending = get_pending_session(request)
    binding = secrets.token_urlsafe(32)
    otp = generate_otp()
    challenge_id = uuid.uuid4()
    old_challenge = None

    try:
        with transaction.atomic():
            if old_pending is not None and old_pending['uid'] == user.pk:
                old_challenge = (
                    EmailOTPChallenge.objects.select_for_update()
                    .filter(
                        challenge_id=old_pending['challenge_id'],
                        user=user,
                        consumed_at__isnull=True,
                        invalidated_at__isnull=True,
                    )
                    .first()
                )
                if old_challenge is not None:
                    old_challenge.invalidated_at = now
                    old_challenge.invalidation_reason = 'superseded'
                    old_challenge.save(update_fields=[
                        'invalidated_at', 'invalidation_reason',
                    ])

            send_pairs = _scope_pairs(
                (EmailOTPThrottle.SCOPE_SEND_IP,
                 EmailOTPThrottle.SCOPE_SEND_USER),
                user, request,
            )
            _claim_throttles(send_pairs, now, enforce_limit=True)

            challenge = EmailOTPChallenge.objects.create(
                user=user,
                challenge_id=challenge_id,
                purpose=purpose,
                session_binding_hash=session_binding_hash(binding),
                otp_hmac_hash=otp_hmac(user.pk, challenge_id, purpose, otp),
                hash_format_version=HASH_FORMAT_VERSION,
                recipient_binding_hash=recipient_binding_hash(user.email),
                account_binding_hash=account_binding_hash(user),
                auth_version=user.auth_version,
                created_at=now,
                expires_at=now + timedelta(seconds=ttl),
                last_sent_at=now,
                delivery_status=EmailOTPChallenge.STATUS_PENDING,
            )
    except EmailOTPError:
        raise
    except DatabaseError:
        logger.error('Email OTP challenge creation failed (database error)')
        raise EmailOTPError('invalid_request')

    if old_challenge is not None:
        _log_event(
            user, 'email_otp.challenge_invalidated', old_challenge,
            detail='purpose=%s reason=superseded' % old_challenge.purpose,
        )
    _log_event(
        user, 'email_otp.challenge_created', challenge,
        detail=f'purpose={purpose}',
    )

    try:
        _send_challenge_email(challenge, otp, generation=1)
    except EmailOTPError:
        clear_pending_session(request)
        raise

    set_pending_session(
        request, challenge, binding, next_url=next_url, extra=extra,
    )
    return challenge


# Public alias with a descriptive name.
create_challenge = start_challenge


def resend_challenge(request, now=None):
    """Rotate the OTP for the current pending challenge and resend it."""
    pending = get_pending_session(request)
    if pending is None:
        raise EmailOTPError('no_pending')
    now = now or timezone.now()
    cooldown = _resend_cooldown_seconds()
    pending_window = _pending_window_seconds()
    ttl = _ttl_seconds()
    binding = pending['binding']
    events = []
    send_info = None
    failure = None
    challenge = None
    user = None

    with _safe_email_otp_transaction('resend'):
        challenge = (
            EmailOTPChallenge.objects.select_for_update()
            .filter(
                challenge_id=pending['challenge_id'],
                user_id=pending['uid'],
            )
            .first()
        )
        pending_deadline = challenge is not None and (
            challenge.created_at + timedelta(seconds=pending_window)
        )
        if challenge is None:
            failure = EmailOTPError('no_pending')
        elif pending['purpose'] != challenge.purpose:
            failure = EmailOTPError('auth_rejected')
        elif challenge.consumed_at is not None:
            failure = EmailOTPError('invalid_code')
        elif pending_deadline <= now:
            if challenge.invalidated_at is None:
                challenge.invalidated_at = now
                challenge.invalidation_reason = 'pending_window_expired'
                challenge.save(update_fields=[
                    'invalidated_at', 'invalidation_reason',
                ])
            events.append((
                'email_otp.expired',
                'purpose=%s reason=pending_window' % challenge.purpose,
            ))
            failure = EmailOTPError('expired')
        elif challenge.invalidated_at is not None and (
            challenge.invalidation_reason != 'expired'
        ):
            reason = challenge.invalidation_reason
            if reason == 'pending_window_expired':
                failure = EmailOTPError('expired')
            elif reason == 'attempt_limit':
                failure = EmailOTPError('attempt_limit')
            else:
                failure = EmailOTPError('invalid_code')

        if failure is None:
            if not constant_time_compare(
                session_binding_hash(binding), challenge.session_binding_hash,
            ):
                failure = EmailOTPError('auth_rejected')
            else:
                user = CustomUser.objects.filter(pk=challenge.user_id).first()
                try:
                    validate_account_for_otp(user)
                except EmailOTPError as exc:
                    failure = exc
                if failure is None and (
                    account_binding_hash(user) != challenge.account_binding_hash
                    or recipient_binding_hash(user.email) != challenge.recipient_binding_hash
                    or user.auth_version != challenge.auth_version
                ):
                    failure = EmailOTPError('auth_rejected')

        if failure is None:
            if challenge.last_sent_at is not None:
                elapsed = (now - challenge.last_sent_at).total_seconds()
                if elapsed < cooldown:
                    failure = EmailOTPError(
                        'resend_cooldown',
                        retry_after=max(1, int(cooldown - elapsed)),
                    )

        if failure is None:
            resend_pairs = _scope_pairs(
                (EmailOTPThrottle.SCOPE_RESEND_IP,
                 EmailOTPThrottle.SCOPE_RESEND_USER),
                user, request,
            )
            _claim_throttles(resend_pairs, now, enforce_limit=True)

            otp = generate_otp()
            new_resend_count = challenge.resend_count + 1
            new_expires = min(
                now + timedelta(seconds=ttl),
                challenge.created_at + timedelta(seconds=pending_window),
            )
            challenge.resend_count = new_resend_count
            challenge.otp_hmac_hash = otp_hmac(
                user.pk, challenge.challenge_id, challenge.purpose, otp,
                version=challenge.hash_format_version,
            )
            challenge.expires_at = new_expires
            challenge.last_sent_at = now
            challenge.invalidated_at = None
            challenge.invalidation_reason = ''
            challenge.delivery_status = EmailOTPChallenge.STATUS_PENDING
            challenge.delivery_error_code = ''
            challenge.provider_message_id = ''
            challenge.save(update_fields=[
                'resend_count', 'otp_hmac_hash', 'expires_at', 'last_sent_at',
                'invalidated_at', 'invalidation_reason', 'delivery_status',
                'delivery_error_code', 'provider_message_id',
            ])
            send_info = (challenge, otp, new_resend_count + 1)
            events.append((
                'email_otp.resend_requested',
                'purpose=%s generation=%s' % (
                    challenge.purpose, new_resend_count + 1,
                ),
            ))

    for action, detail in events:
        _log_event(user, action, challenge, detail=detail)
    if failure is not None:
        if challenge is not None and failure.code in (
            'auth_rejected', 'account_inactive', 'email_missing', 'email_invalid',
        ):
            _log_event(
                user, 'email_otp.auth_rejected', challenge,
                detail='purpose=%s reason=%s' % (
                    challenge.purpose, failure.code,
                ),
            )
        raise failure

    challenge, otp, generation = send_info
    try:
        _send_challenge_email(challenge, otp, generation)
    except EmailOTPError:
        # The previous OTP was already rotated out; keep the pending session
        # so the user can retry after the cooldown, but raise the safe error.
        raise
    return challenge


resend_otp = resend_challenge


def _lock_and_load_pending_challenge(pending, now, events):
    """Lock and validate a pending challenge.

    Returns ``(challenge, user, failure)`` where ``failure`` is an
    ``EmailOTPError`` or ``None``. State changes (for example expiry
    invalidation) are saved before returning so they commit with the caller's
    transaction.
    """
    challenge = (
        EmailOTPChallenge.objects.select_for_update()
        .filter(
            challenge_id=pending['challenge_id'],
            user_id=pending['uid'],
        )
        .first()
    )
    if challenge is None:
        return None, None, EmailOTPError('no_pending')
    if pending['purpose'] != challenge.purpose:
        return challenge, None, EmailOTPError('auth_rejected')
    if challenge.consumed_at is not None:
        return challenge, None, EmailOTPError('invalid_code')
    if challenge.invalidated_at is not None:
        reason = challenge.invalidation_reason
        if reason in ('expired', 'pending_window_expired'):
            events.append((
                'email_otp.expired',
                'purpose=%s reason=%s' % (challenge.purpose, reason),
            ))
            return challenge, None, EmailOTPError('expired')
        if reason == 'attempt_limit':
            return challenge, None, EmailOTPError('attempt_limit')
        return challenge, None, EmailOTPError('invalid_code')
    pending_deadline = (
        challenge.created_at + timedelta(seconds=_pending_window_seconds())
    )
    if pending_deadline <= now:
        challenge.invalidated_at = now
        challenge.invalidation_reason = 'pending_window_expired'
        challenge.save(update_fields=['invalidated_at', 'invalidation_reason'])
        events.append((
            'email_otp.expired',
            'purpose=%s reason=pending_window' % challenge.purpose,
        ))
        return challenge, None, EmailOTPError('expired')
    if challenge.expires_at <= now:
        challenge.invalidated_at = now
        challenge.invalidation_reason = 'expired'
        challenge.save(update_fields=['invalidated_at', 'invalidation_reason'])
        events.append((
            'email_otp.expired',
            'purpose=%s reason=otp_expired' % challenge.purpose,
        ))
        return challenge, None, EmailOTPError('expired')
    if not constant_time_compare(
        session_binding_hash(pending['binding']), challenge.session_binding_hash,
    ):
        return challenge, None, EmailOTPError('auth_rejected')
    user = CustomUser.objects.filter(pk=challenge.user_id).first()
    try:
        validate_account_for_otp(user)
    except EmailOTPError as exc:
        return challenge, user, exc
    if (
        account_binding_hash(user) != challenge.account_binding_hash
        or recipient_binding_hash(user.email) != challenge.recipient_binding_hash
        or user.auth_version != challenge.auth_version
    ):
        return challenge, user, EmailOTPError('auth_rejected')
    return challenge, user, None


def verify_otp(request, raw_otp, *, now=None):
    """Verify and atomically consume the pending challenge's OTP.

    Returns ``{'challenge': challenge, 'user': user, 'pending': pending}`` on
    success. Raises ``EmailOTPError`` with a safe code on any failure.
    """
    pending = get_pending_session(request)
    if pending is None:
        raise EmailOTPError('no_pending')
    now = now or timezone.now()
    otp = (raw_otp or '').strip().replace(' ', '')
    events = []
    failure = None
    success = None
    challenge = None
    user = None

    with _safe_email_otp_transaction('verification'):
        challenge, user, failure = _lock_and_load_pending_challenge(
            pending, now, events,
        )

        if failure is None:
            verify_pairs = _scope_pairs(
                (EmailOTPThrottle.SCOPE_VERIFY_IP,
                 EmailOTPThrottle.SCOPE_VERIFY_USER),
                user, request,
            )
            try:
                locked_throttles = _lock_throttle_rows(verify_pairs, now)
                _check_locked_throttle_limits(locked_throttles, now)
            except EmailOTPError as exc:
                failure = exc
                events.append((
                    'email_otp.verify_failed',
                    'purpose=%s reason=rate_limited' % challenge.purpose,
                ))
            else:
                max_attempts = _max_attempts()
                if challenge.attempt_count >= max_attempts:
                    if challenge.invalidated_at is None:
                        challenge.invalidated_at = now
                        challenge.invalidation_reason = 'attempt_limit'
                        challenge.save(update_fields=[
                            'invalidated_at', 'invalidation_reason',
                        ])
                    events.append((
                        'email_otp.verify_failed',
                        'purpose=%s reason=attempt_limit' % challenge.purpose,
                    ))
                    failure = EmailOTPError('attempt_limit')
                elif (
                    len(otp) != OTP_LENGTH
                    or not otp.isdigit()
                    or not _otp_matches(challenge, otp)
                ):
                    try:
                        _increment_locked_throttles(
                            locked_throttles, now, enforce_limit=True,
                        )
                    except EmailOTPError as exc:
                        failure = exc
                        events.append((
                            'email_otp.verify_failed',
                            'purpose=%s reason=rate_limited' % challenge.purpose,
                        ))
                    else:
                        new_attempts = challenge.attempt_count + 1
                        challenge.attempt_count = new_attempts
                        update_fields = ['attempt_count']
                        if new_attempts >= max_attempts:
                            challenge.invalidated_at = now
                            challenge.invalidation_reason = 'attempt_limit'
                            update_fields += [
                                'invalidated_at', 'invalidation_reason',
                            ]
                        challenge.save(update_fields=update_fields)
                        events.append((
                            'email_otp.verify_failed',
                            'purpose=%s reason=invalid_code attempts=%s' % (
                                challenge.purpose, new_attempts,
                            ),
                        ))
                        failure = EmailOTPError('invalid_code')
                else:
                    expected_hash = challenge.otp_hmac_hash
                    expected_attempts = challenge.attempt_count
                    expected_resend = challenge.resend_count
                    updated = EmailOTPChallenge.objects.filter(
                        pk=challenge.pk,
                        consumed_at__isnull=True,
                        invalidated_at__isnull=True,
                        expires_at__gt=now,
                        attempt_count=expected_attempts,
                        resend_count=expected_resend,
                        otp_hmac_hash=expected_hash,
                        auth_version=user.auth_version,
                    ).update(consumed_at=now)
                    if updated != 1:
                        # Another request consumed or rotated the challenge.
                        events.append((
                            'email_otp.verify_failed',
                            'purpose=%s reason=concurrent_state_change' % challenge.purpose,
                        ))
                        failure = EmailOTPError('invalid_code')
                    else:
                        challenge.consumed_at = now
                        events.append((
                            'email_otp.verified',
                            'purpose=%s' % challenge.purpose,
                        ))
                        success = {
                            'challenge': challenge,
                            'user': user,
                            'pending': pending,
                        }

    if success is not None:
        for action, detail in events:
            _log_event(success['user'], action, success['challenge'], detail=detail)
        return success

    for action, detail in events:
        _log_event(user, action, challenge, detail=detail)
    if (
        failure is not None
        and challenge is not None
        and failure.code in (
            'auth_rejected', 'account_inactive', 'email_missing', 'email_invalid',
        )
    ):
        _log_event(
            user, 'email_otp.auth_rejected', challenge,
            detail='purpose=%s reason=%s' % (
                challenge.purpose, failure.code,
            ),
        )
    raise failure or EmailOTPError('invalid_code')


verify_challenge = verify_otp


# ── Invalidation and session proof ───────────────────────────────────────────

def invalidate_pending_challenges(user, reason, *, now=None):
    """Invalidate every open challenge for ``user`` (password/email changes)."""
    if user is None:
        return 0
    now = now or timezone.now()
    queryset = EmailOTPChallenge.objects.filter(
        user=user,
        consumed_at__isnull=True,
        invalidated_at__isnull=True,
    )
    challenged_ids = list(queryset.values_list('pk', flat=True))
    if not challenged_ids:
        return 0
    updated = queryset.update(
        invalidated_at=now,
        invalidation_reason=(reason or 'invalidated')[:64],
    )
    for challenge in EmailOTPChallenge.objects.filter(pk__in=challenged_ids):
        _log_event(
            user, 'email_otp.challenge_invalidated', challenge,
            detail='purpose=%s reason=%s' % (
                challenge.purpose, (reason or 'invalidated')[:64],
            ),
        )
    return updated


def invalidate_challenge(request, reason='cancelled'):
    pending = get_pending_session(request)
    updated = 0
    challenge = None
    if pending is not None:
        now = timezone.now()
        with transaction.atomic():
            challenge = (
                EmailOTPChallenge.objects.select_for_update()
                .filter(
                    challenge_id=pending['challenge_id'],
                    user_id=pending['uid'],
                    consumed_at__isnull=True,
                    invalidated_at__isnull=True,
                )
                .first()
            )
            if challenge is not None:
                challenge.invalidated_at = now
                challenge.invalidation_reason = reason[:64]
                challenge.save(update_fields=[
                    'invalidated_at', 'invalidation_reason',
                ])
                updated = 1
    clear_pending_session(request)
    if challenge is not None:
        _log_event(
            challenge.user, 'email_otp.challenge_invalidated', challenge,
            detail='purpose=%s reason=%s' % (challenge.purpose, reason[:64]),
        )
    return updated


def create_session_proof(request, user):
    """Store the server-side proof that this session passed email OTP."""
    request.session[SESSION_PROOF] = {
        'uid': user.pk,
        'at': int(time.time()),
        'auth_version': user.auth_version,
        'method': PROOF_METHOD,
    }


def clear_session_proof(request):
    request.session.pop(SESSION_PROOF, None)


def _proof_max_age_seconds():
    if hasattr(settings, 'EMAIL_OTP_PROOF_MAX_AGE_SECONDS'):
        try:
            return max(1, int(settings.EMAIL_OTP_PROOF_MAX_AGE_SECONDS))
        except (TypeError, ValueError):
            pass
    try:
        return max(1, int(getattr(settings, 'SESSION_COOKIE_AGE', 86400)))
    except (TypeError, ValueError):
        return 86400


def validate_session_proof(request, user=None):
    """True only for a valid, current-account email OTP session proof."""
    if user is None:
        user = getattr(request, 'user', None)
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    if not getattr(user, 'is_active', False):
        return False
    data = request.session.get(SESSION_PROOF)
    if not isinstance(data, dict):
        return False
    try:
        uid = int(data['uid'])
        at = int(data['at'])
        auth_version = int(data['auth_version'])
        method = str(data['method'])
    except (KeyError, TypeError, ValueError):
        return False
    if method != PROOF_METHOD:
        return False
    if uid != user.pk:
        return False
    if auth_version != user.auth_version:
        return False
    now = time.time()
    if at > now + 300:
        return False
    if now - at > _proof_max_age_seconds():
        return False
    return True


def has_valid_session_proof(request):
    return validate_session_proof(request)
