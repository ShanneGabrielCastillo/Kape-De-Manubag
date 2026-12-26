"""Template context helpers for the customer and staff session-expiry warnings."""

from .session_status import get_session_expiry_status

# Token-gated customer pages are standalone templates and must not receive or
# display the authenticated customer warning.
_TOKEN_GATED_PATH_PREFIXES = (
    '/orders/waiting/',
    '/orders/track/',
)


def _is_staff_session_user(user):
    """True for active cashier/admin/owner accounts (kitchen staff excluded)."""
    return bool(
        user is not None
        and user.is_authenticated
        and getattr(user, 'is_active', False)
        and (
            getattr(user, 'is_admin_user', False)
            or getattr(user, 'is_cashier', False)
        )
    )


def customer_session_warning(request):
    user = getattr(request, 'user', None)
    if (
        user is not None
        and user.is_authenticated
        and getattr(user, 'is_customer_account', False)
    ):
        path = getattr(request, 'path', '') or ''
        if path.startswith(_TOKEN_GATED_PATH_PREFIXES):
            return {}
        status = get_session_expiry_status(request)
        if status is None:
            return {}
        return {'customer_session_status': status}

    if _is_staff_session_user(user):
        status = get_session_expiry_status(request)
        if status is None:
            return {}
        return {'staff_session_status': status}

    return {}
