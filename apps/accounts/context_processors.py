"""Template context helpers for the customer session-expiry warning."""

from .session_status import get_session_expiry_status

# Token-gated customer pages are standalone templates and must not receive or
# display the authenticated customer warning.
_TOKEN_GATED_PATH_PREFIXES = (
    '/orders/waiting/',
    '/orders/track/',
)


def customer_session_warning(request):
    user = getattr(request, 'user', None)
    if not (
        user is not None
        and user.is_authenticated
        and getattr(user, 'is_customer_account', False)
    ):
        return {}

    path = getattr(request, 'path', '') or ''
    if path.startswith(_TOKEN_GATED_PATH_PREFIXES):
        return {}

    status = get_session_expiry_status(request)
    if status is None:
        return {}
    return {'customer_session_status': status}
