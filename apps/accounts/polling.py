"""Shared helpers for browser polling requests.

A request is treated as a *poll* only when it carries the
``X-KDM-Poll: 1`` header **and** its path is on the allowlist below. Both
conditions are required:

* the header alone must not let an arbitrary page skip the idle-timer
  refresh (it would otherwise be possible to keep a session alive forever
  by marking ordinary navigation requests), and
* the path alone must not turn ordinary navigation into a JSON error
  response when a session expires mid-click.

The allowlist is deliberately small: it contains only endpoints the polling
frontend is allowed to call on an interval. Add a prefix here when a new
polling endpoint is introduced in a later stage.
"""

import re
from urllib.parse import urlparse

from django.http import JsonResponse


POLL_HEADER = 'X-KDM-Poll'
POLL_HEADER_VALUE = '1'

# Path prefixes that may be polled. Keep this list explicit — a prefix such
# as '/orders/' would mark every order-management navigation as a poll.
POLLING_PATH_PREFIXES = (
    '/orders/api/live/',
    '/orders/api/awaiting-count/',
    '/orders/api/track/',
    '/orders/api/waiting/',
    '/orders/api/queue-board/',
    # The dashboard's live refresh: the summary snapshot and the chart data
    # are fetched with X-KDM-Poll, so an expired session / lost role returns
    # JSON 401/403 instead of an HTML login page (which the page cannot
    # parse and would otherwise retry on every event).
    '/dashboard/summary/',
    '/dashboard/chart-data/',
    '/menu/api/product-stock/',
    # The menu app is mounted at the site root, so its stock snapshot is
    # served from /api/product-stock/ (the /menu/... form never matched).
    '/api/product-stock/',
    '/kitchen/api/',
)

# Phase 5 chat polling: exact chat API paths only. Patterns are anchored so an
# unrelated extra path under a chat API prefix is never treated as a poll.
POLLING_PATH_PATTERNS = (
    re.compile(r'^/customers/messages/api/$'),
    re.compile(r'^/customers/session/status/$'),
    re.compile(r'^/accounts/session/status/$'),
    re.compile(r'^/messages/manage/api/unread/$'),
    re.compile(r'^/messages/manage/\d+/api/$'),
)

# Exact read-only session status paths.  They must never refresh the idle
# timer, even if a caller forgets the poll header.
SESSION_STATUS_PATH = '/customers/session/status/'
STAFF_SESSION_STATUS_PATH = '/accounts/session/status/'
SESSION_STATUS_PATHS = (SESSION_STATUS_PATH, STAFF_SESSION_STATUS_PATH)


def is_session_status_path(path):
    """True only for an exact customer or staff session status endpoint."""
    return path in SESSION_STATUS_PATHS


def _is_poll_path(path):
    if any(path.startswith(prefix) for prefix in POLLING_PATH_PREFIXES):
        return True
    return any(pattern.match(path) for pattern in POLLING_PATH_PATTERNS)


def is_json_fetch_request(request):
    """True for polling or explicit JSON fetch calls (not page navigation).

    A normal browser navigation sends ``Accept: text/html`` and does not set
    ``X-Requested-With``, so it keeps redirect/HTML behaviour. Fetch clients
    send the XHR header or ``Accept: application/json`` and need JSON errors.
    """
    if is_poll_request(request):
        return True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    accept = request.headers.get('Accept', '')
    return 'application/json' in accept and 'text/html' not in accept


def is_poll_request(request):
    """Return True only for a marked request to an approved polling path."""
    if request.headers.get(POLL_HEADER) != POLL_HEADER_VALUE:
        return False
    path = request.path or ''
    return _is_poll_path(path)


def poll_return_url(request, fallback='/'):
    """Best-effort ordinary page URL to return to after a refused poll.

    A polling request is made by a page, not by the user, so redirecting the
    user (or the poll itself) back to the JSON endpoint would show raw JSON.
    Prefer the same-site ``Referer`` when it points at an ordinary, non-polling
    page; otherwise fall back to the site root. The value is only used as a
    login ``next=`` target, never for authorization, so a missing/unhelpful
    Referer simply means the fallback is used.
    """
    referer = request.headers.get('Referer')
    if referer:
        parsed = urlparse(referer)
        path = parsed.path or ''
        same_host = not parsed.netloc or parsed.netloc == request.get_host()
        if (
            same_host
            and path.startswith('/')
            and not _is_poll_path(path)
        ):
            return path
    return fallback


def poll_json_error(request, code, message, *, status, redirect_to=None):
    """Return a JSON error for a marked poll request, else ``None``.

    Callers use the ``None`` return to fall through to their normal
    (redirect / HTML) behaviour, so unmarked requests keep the existing
    browser navigation semantics exactly.
    """
    if not (is_poll_request(request) or is_json_fetch_request(request)):
        return None
    payload = {'error': code, 'message': message}
    if redirect_to:
        payload['redirect'] = redirect_to
    response = JsonResponse(payload, status=status)
    # Poll responses are per-request data, never reusable by a proxy/browser.
    response['Cache-Control'] = 'no-store'
    return response
