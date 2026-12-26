"""Session status and explicit continuation endpoints.

Customer endpoints are customer-only JSON views (Phase 7 Step 4).  Staff
endpoints extend the same behaviour to active cashier/admin/owner accounts.
The status endpoint is a read-only poll path; the continue endpoint is an
explicit POST that updates the existing idle-activity timestamp and saves
the session.
"""

import time

from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .decorators import customer_required, staff_session_required
from .middleware import LAST_ACTIVITY_KEY
from .session_status import get_session_expiry_status


def _no_store_json(payload, status=200):
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _unavailable():
    return _no_store_json({
        'error': 'session_status_unavailable',
        'message': 'Session expiry could not be determined.',
    }, status=503)


@customer_required
@require_GET
def customer_session_status(request):
    """Return the current effective customer session deadline.

    This is a marked poll/status path, so SessionIdleTimeoutMiddleware checks
    expiry but never refreshes the idle timer for it.  The view itself does
    not modify or save the session.
    """
    status = get_session_expiry_status(request)
    if status is None:
        return _unavailable()
    return _no_store_json(status)


@customer_required
@require_POST
def customer_session_continue(request):
    """Explicitly extend the customer's idle session.

    Only an already-valid customer request reaches this view; expired idle
    sessions are rejected by SessionIdleTimeoutMiddleware before the view
    runs.  The session is saved so Django writes its renewed expiry.
    """
    request.session[LAST_ACTIVITY_KEY] = time.time()
    request.session.save()
    status = get_session_expiry_status(request)
    if status is None:
        return _unavailable()
    return _no_store_json(status)


@staff_session_required
@require_GET
def staff_session_status(request):
    """Return the current effective staff session deadline.

    Read-only: marked as a session status path, so the idle middleware never
    refreshes the timer for it.  The view does not modify or save the session.
    """
    status = get_session_expiry_status(request)
    if status is None:
        return _unavailable()
    return _no_store_json(status)


@staff_session_required
@require_POST
def staff_session_continue(request):
    """Explicitly extend the staff member's idle session.

    Only an already-valid authorized staff request reaches this view; expired
    or deactivated sessions are rejected before the view runs.  The session is
    saved so Django writes its renewed expiry.
    """
    request.session[LAST_ACTIVITY_KEY] = time.time()
    request.session.save()
    status = get_session_expiry_status(request)
    if status is None:
        return _unavailable()
    return _no_store_json(status)
