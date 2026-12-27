"""Shared transactional email transport (Resend HTTPS API).

All application email (email OTP, password reset, email-change verification,
old-address notification, and staff reply notifications) goes through this
module.  It uses the Resend HTTPS API directly with an explicit timeout; it
never uses SMTP or a console fallback.

Failures are raised as :class:`EmailTransportError` with a short, safe code.
The transport never logs or includes the recipient, message body, API key, or
raw provider response in an error.
"""
from email.utils import parseaddr
from functools import lru_cache
from typing import Mapping, Optional

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

RESEND_API_URL = 'https://api.resend.com'
RESEND_EMAILS_PATH = '/emails'

DEFAULT_TIMEOUT_SECONDS = 15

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

SAFE_ERROR_CODES = frozenset({
    ERROR_EMAIL_NOT_CONFIGURED,
    ERROR_PROVIDER_TIMEOUT,
    ERROR_PROVIDER_AUTH,
    ERROR_PROVIDER_REJECTED,
    ERROR_PROVIDER_RATE_LIMIT,
    ERROR_PROVIDER_UNAVAILABLE,
    ERROR_PROVIDER_CONNECTION,
    ERROR_PROVIDER_UNKNOWN,
    ERROR_UNCERTAIN_DELIVERY,
    ERROR_IDEMPOTENCY_CONFLICT,
})

# Domains that are obvious placeholders.  A correctly formatted address on one
# of these domains cannot deliver mail and must not be accepted in production.
PLACEHOLDER_EMAIL_DOMAINS = frozenset({
    'example.com',
    'example.org',
    'example.net',
    'yourdomain.com',
    'your-domain.com',
    'placeholder.com',
})


class EmailTransportError(Exception):
    """A safe, classified email delivery failure."""

    def __init__(self, code):
        self.code = code if code in SAFE_ERROR_CODES else ERROR_PROVIDER_UNKNOWN
        # The exception message is a safe code only: never provider text,
        # recipient, body, or credentials.
        super().__init__(self.code)


def timeout_seconds():
    try:
        value = int(getattr(settings, 'RESEND_TIMEOUT_SECONDS',
                            DEFAULT_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_SECONDS
    return max(1, value)


def sender_address():
    """Return the plain sender address from ``DEFAULT_FROM_EMAIL``."""
    raw = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
    if not raw:
        return ''
    _name, address = parseaddr(raw)
    return (address or '').strip()


def sender_is_placeholder(address=None):
    address = (address if address is not None else sender_address()).strip()
    if not address or '@' not in address:
        return True
    domain = address.rsplit('@', 1)[1].strip().lower().rstrip('.')
    if not domain:
        return True
    if domain in PLACEHOLDER_EMAIL_DOMAINS:
        return True
    # Subdomains of the reserved example domains are placeholders too.
    return any(domain.endswith('.' + item) for item in PLACEHOLDER_EMAIL_DOMAINS)


def sender_is_valid(address=None):
    address = (address if address is not None else sender_address()).strip()
    if not address:
        return False
    try:
        validate_email(address)
    except ValidationError:
        return False
    return True


def is_configured():
    """True when a live send can be attempted safely."""
    api_key = (getattr(settings, 'RESEND_API_KEY', '') or '').strip()
    address = sender_address()
    if not api_key or not sender_is_valid(address):
        return False
    if not getattr(settings, 'DEBUG', False) and sender_is_placeholder(address):
        return False
    return True


def configuration_errors():
    """Return safe system-check errors for production email configuration."""
    errors = []
    api_key = (getattr(settings, 'RESEND_API_KEY', '') or '').strip()
    address = sender_address()
    raw_sender = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
    if not api_key:
        errors.append(('accounts.E003', 'RESEND_API_KEY is not set.'))
    if not raw_sender or not sender_is_valid(address):
        errors.append((
            'accounts.E004',
            'DEFAULT_FROM_EMAIL is missing or not a valid sender address.',
        ))
    elif sender_is_placeholder(address):
        errors.append((
            'accounts.E005',
            'DEFAULT_FROM_EMAIL uses a placeholder sender domain.',
        ))
    return errors


def _safe_error_code(exc):
    """Map a requests/provider exception to one of the approved safe codes."""
    if isinstance(exc, EmailTransportError):
        return exc.code
    if isinstance(exc, requests.exceptions.Timeout):
        return ERROR_PROVIDER_TIMEOUT
    if isinstance(exc, requests.exceptions.ConnectionError):
        return ERROR_PROVIDER_CONNECTION
    status = getattr(exc, 'status_code', None)
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None
    if status_int in (401, 403):
        return ERROR_PROVIDER_AUTH
    if status_int == 409:
        return ERROR_IDEMPOTENCY_CONFLICT
    if status_int in (400, 422):
        return ERROR_PROVIDER_REJECTED
    if status_int == 429:
        return ERROR_PROVIDER_RATE_LIMIT
    if status_int is not None and 500 <= status_int <= 599:
        return ERROR_PROVIDER_UNAVAILABLE
    name = type(exc).__name__.lower()
    if 'timeout' in name:
        return ERROR_PROVIDER_TIMEOUT
    if 'connection' in name:
        return ERROR_PROVIDER_CONNECTION
    return ERROR_PROVIDER_UNKNOWN


def extract_provider_message_id(payload):
    """Return a validated non-empty provider message ID, or ''."""
    if not isinstance(payload, Mapping):
        return ''
    value = payload.get('id')
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > 255:
        return ''
    return value


def send_email(recipient, subject, text, *, idempotency_key=None,
               timeout=None, user_agent='kdm-email/1'):
    """Send one plain-text email through the Resend HTTPS API.

    Returns the validated provider message ID on success.  Raises
    :class:`EmailTransportError` with a safe code on any failure.  The caller
    must never treat a failure as delivery, and must never authenticate a user
    from a delivery response.
    """
    if not is_configured():
        raise EmailTransportError(ERROR_EMAIL_NOT_CONFIGURED)

    recipient = (recipient or '').strip()
    if not recipient:
        raise EmailTransportError(ERROR_PROVIDER_REJECTED)

    api_key = (getattr(settings, 'RESEND_API_KEY', '') or '').strip()
    sender = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
    url = getattr(settings, 'RESEND_API_URL', RESEND_API_URL).rstrip('/') + RESEND_EMAILS_PATH
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {api_key}',
        'User-Agent': user_agent,
    }
    if idempotency_key:
        headers['Idempotency-Key'] = str(idempotency_key)
    payload = {
        'from': sender,
        'to': [recipient],
        'subject': subject,
        'text': text,
    }
    if timeout is None:
        timeout = timeout_seconds()
    try:
        timeout = max(1, int(timeout))
    except (TypeError, ValueError):
        timeout = timeout_seconds()

    try:
        response = requests.request(
            'post', url, json=payload, headers=headers, timeout=timeout,
        )
    except Exception as exc:
        raise EmailTransportError(_safe_error_code(exc)) from exc

    status = getattr(response, 'status_code', None)
    if status not in (200, 201):
        err = requests.exceptions.HTTPError(
            f'HTTP {status}', response=response,
        )
        err.status_code = str(status)
        raise EmailTransportError(_safe_error_code(err))

    try:
        response_json = response.json()
    except Exception as exc:
        raise EmailTransportError(ERROR_PROVIDER_UNKNOWN) from exc

    provider_id = extract_provider_message_id(response_json)
    if not provider_id:
        raise EmailTransportError(ERROR_PROVIDER_UNKNOWN)
    return provider_id
