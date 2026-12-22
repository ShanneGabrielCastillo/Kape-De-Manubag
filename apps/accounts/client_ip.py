"""Safe client-IP resolution for the authentication rate limiters.

Login, password-reset, and MFA throttling share this resolver. It applies the
same trusted-header policy as ``registration_throttle``:

* No forwarded header is trusted by default.
* Only an explicitly allowlisted, proxy-owned single-value header is accepted
  (currently ``CF-Connecting-IP``). Arbitrary names, including
  ``X-Forwarded-For``, ``Forwarded`` and ``X-Real-IP``, raise
  ``ImproperlyConfigured``.
* The header value must be one valid IP address; comma-separated chains and
  invalid values are rejected.

When no verified header supplies the address, ``AUTH_IP_FALLBACK`` decides
whether ``REMOTE_ADDR`` is used:

* ``disabled``: no IP bucket (return ``''``). This is the effective default on
  Render production, where ``REMOTE_ADDR`` is the shared proxy address and
  using it would let one visitor lock out everyone.
* ``remote_addr``: use the direct peer address. This is the effective default
  outside Render production, where the peer address identifies the visitor.
* ``auto``: resolve from the current environment (``disabled`` on Render
  production, otherwise ``remote_addr``). Settings normally resolve this at
  startup; the mode is kept here for defensive overrides in tests.

If a trusted header is configured but missing or invalid, the configured
fallback policy still applies.
"""
import ipaddress
import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

# Reuse the single approved allowlist from the registration implementation so
# the trusted-header policy cannot drift between limiters.
from .registration_throttle import ALLOWED_TRUSTED_IP_HEADERS

IP_FALLBACK_AUTO = 'auto'
IP_FALLBACK_DISABLED = 'disabled'
IP_FALLBACK_REMOTE_ADDR = 'remote_addr'
ALLOWED_IP_FALLBACKS = {
    IP_FALLBACK_AUTO,
    IP_FALLBACK_DISABLED,
    IP_FALLBACK_REMOTE_ADDR,
}


def _valid_ip(value):
    value = (value or '').strip()
    if not value:
        return ''
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return ''


def _configured_trusted_header():
    """Return the canonical trusted header name, or '' if none is configured."""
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


def _fallback_mode():
    raw = getattr(settings, 'AUTH_IP_FALLBACK', IP_FALLBACK_AUTO)
    mode = (raw or '').strip().lower()
    if mode not in ALLOWED_IP_FALLBACKS:
        raise ImproperlyConfigured(
            'AUTH_IP_FALLBACK must be "auto", "disabled" or "remote_addr".'
        )
    if mode == IP_FALLBACK_AUTO:
        render = os.environ.get('RENDER', '').strip().lower() in {
            '1', 'true', 'yes', 'on',
        }
        return (
            IP_FALLBACK_DISABLED
            if render and not getattr(settings, 'DEBUG', False)
            else IP_FALLBACK_REMOTE_ADDR
        )
    return mode


def get_client_ip(request):
    """Resolve the client IP used by login, reset, and MFA throttling.

    Returns a validated IP string, or ``''`` when no reliable client address
    is available and the fallback is disabled.
    """
    header = _configured_trusted_header()
    if header:
        meta_key = 'HTTP_' + header.upper().replace('-', '_')
        trusted_value = _valid_ip(request.META.get(meta_key, ''))
        if trusted_value:
            return trusted_value

    if _fallback_mode() == IP_FALLBACK_REMOTE_ADDR:
        return _valid_ip(request.META.get('REMOTE_ADDR', ''))
    return ''
