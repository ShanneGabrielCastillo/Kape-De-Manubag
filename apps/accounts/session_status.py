"""Server-authoritative customer session-expiry calculation (Phase 7 Step 4).

The customer-facing warning must never invent or guess a deadline.  It uses
the same idle-activity value and timeout as ``SessionIdleTimeoutMiddleware``,
combined with Django's own session expiry methods, and returns the earlier
applicable deadline.  This module only reads session state: it never modifies
or saves the session.
"""

import math
import time

from django.conf import settings

from .middleware import LAST_ACTIVITY_KEY

DEFAULT_WARNING_SECONDS = 120


def _is_valid_number(value):
    """True for a finite real number (bools are not timestamps)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _idle_deadline(session, timeout_minutes):
    """Return the idle deadline in epoch seconds, or ``None`` when unknown."""
    if not timeout_minutes:
        return None
    last = session.get(LAST_ACTIVITY_KEY)
    if not _is_valid_number(last):
        return None
    return float(last) + float(timeout_minutes) * 60.0


def _backend_deadline(session, now):
    """Return Django's session-backend deadline in epoch seconds, if any.

    ``get_expire_at_browser_close()`` and ``get_expiry_age()`` are the
    supported session-store expiry methods.  A browser-close session has no
    absolute deadline.  If the methods fail or return unusable data, no
    backend deadline is reported rather than guessing one.
    """
    try:
        if session.get_expire_at_browser_close():
            return None
        age = session.get_expiry_age()
    except Exception:
        return None
    if not _is_valid_number(age):
        return None
    return float(now) + float(age)


def get_session_expiry_status(request, *, now=None, session=None):
    """Return safe browser session-warning data, or ``None`` if unavailable.

    The returned dictionary contains Unix timestamps in milliseconds:
    ``server_time``, ``expires_at`` and ``warning_seconds``.  No session
    key, session id, CSRF token or credential is included.
    """
    if session is None:
        session = getattr(request, 'session', None)
    if session is None:
        return None

    if now is None:
        now = time.time()
    if not _is_valid_number(now):
        return None

    timeout_minutes = getattr(settings, 'SESSION_IDLE_TIMEOUT_MINUTES', 30)
    deadlines = []
    idle_deadline = _idle_deadline(session, timeout_minutes)
    if idle_deadline is not None:
        deadlines.append(idle_deadline)
    backend_deadline = _backend_deadline(session, now)
    if backend_deadline is not None:
        deadlines.append(backend_deadline)

    if not deadlines:
        return None

    expires_at = min(deadlines)
    warning_seconds = getattr(
        settings, 'SESSION_WARNING_SECONDS', DEFAULT_WARNING_SECONDS,
    )
    if not _is_valid_number(warning_seconds):
        warning_seconds = DEFAULT_WARNING_SECONDS
    warning_seconds = max(0, int(warning_seconds))

    return {
        'server_time': int(round(float(now) * 1000)),
        'expires_at': int(round(float(expires_at) * 1000)),
        'warning_seconds': warning_seconds,
    }
