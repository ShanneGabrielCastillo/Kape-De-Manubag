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


def is_poll_request(request):
    """Return True only for a marked request to an approved polling path."""
    if request.headers.get(POLL_HEADER) != POLL_HEADER_VALUE:
        return False
    path = request.path or ''
    return any(path.startswith(prefix) for prefix in POLLING_PATH_PREFIXES)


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
            and not path.startswith(POLLING_PATH_PREFIXES)
        ):
            return path
    return fallback


def poll_json_error(request, code, message, *, status, redirect_to=None):
    """Return a JSON error for a marked poll request, else ``None``.

    Callers use the ``None`` return to fall through to their normal
    (redirect / HTML) behaviour, so unmarked requests keep the existing
    browser navigation semantics exactly.
    """
    if not is_poll_request(request):
        return None
    payload = {'error': code, 'message': message}
    if redirect_to:
        payload['redirect'] = redirect_to
    response = JsonResponse(payload, status=status)
    # Poll responses are per-request data, never reusable by a proxy/browser.
    response['Cache-Control'] = 'no-store'
    return response
