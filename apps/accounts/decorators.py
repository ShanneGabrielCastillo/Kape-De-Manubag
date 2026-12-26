from django.shortcuts import redirect
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from functools import wraps

from .polling import poll_json_error


def admin_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            # Unauthenticated: send to login with a next= redirect so the
            # user lands back on the intended page after signing in.
            return redirect_to_login(request.get_full_path())
        if request.user.is_admin_user:
            return view_func(request, *args, **kwargs)
        messages.error(request, 'Access denied. Admin privileges required.')
        return redirect('dashboard:index')
    return wrapper


def cashier_or_admin_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            # Unauthenticated: send to login with a next= redirect.
            # Previously this fell through to the role check and redirected
            # to menu:index, which could be used to probe endpoint existence.
            return redirect_to_login(request.get_full_path())
        if request.user.is_admin_user or request.user.is_cashier:
            return view_func(request, *args, **kwargs)
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('menu:index')
    return wrapper


def kitchen_staff_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if request.user.is_kitchen_staff:
            return view_func(request, *args, **kwargs)
        messages.error(request, 'Access denied. Kitchen Staff privileges required.')
        return redirect('menu:index')
    return wrapper


def kitchen_or_admin_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if request.user.is_kitchen_staff or request.user.is_admin_user:
            return view_func(request, *args, **kwargs)
        messages.error(request, 'Access denied.')
        return redirect('menu:index')
    return wrapper


def customer_required(view_func):
    """Allow only active, non-staff accounts with the customer role.

    Anonymous users go to login with a safe ``next`` parameter. Staff,
    superusers, inactive accounts, conflicting-flag accounts, and other
    non-customer accounts are sent back to the public menu.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            login_url = redirect_to_login(request.get_full_path()).url
            response = poll_json_error(
                request, 'auth_required',
                'Your session has ended. Sign in again to continue.',
                status=401, redirect_to=login_url,
            )
            if response is not None:
                return response
            return redirect_to_login(request.get_full_path())
        if request.user.is_customer_account:
            return view_func(request, *args, **kwargs)
        response = poll_json_error(
            request, 'forbidden',
            'Customer account required.',
            status=403,
        )
        if response is not None:
            return response
        messages.error(request, 'Access denied. Customer account required.')
        return redirect('menu:index')
    return wrapper


def poll_kitchen_staff_required(view_func):
    """Kitchen-staff-only view whose failures are JSON for marked polls.

    Polling counterpart of ``kitchen_staff_required`` for the kitchen board's
    JSON snapshot. Unmarked requests keep the existing redirect behaviour so
    the endpoint can still be opened directly in a browser.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            login_url = redirect_to_login(request.get_full_path()).url
            response = poll_json_error(
                request, 'auth_required',
                'Your session has ended. Sign in again to resume live updates.',
                status=401, redirect_to=login_url,
            )
            if response is not None:
                return response
            return redirect_to_login(request.get_full_path())

        if request.user.is_kitchen_staff:
            return view_func(request, *args, **kwargs)

        response = poll_json_error(
            request, 'forbidden',
            'Kitchen staff privileges are required for the kitchen board.',
            status=403,
        )
        if response is not None:
            return response
        messages.error(request, 'Access denied. Kitchen Staff privileges required.')
        return redirect('menu:index')
    return wrapper


def poll_staff_required(view_func):
    """Cashier/admin-only view whose failures are JSON for marked polls.

    This is the polling counterpart of ``cashier_or_admin_required``. For a
    request that is *not* marked as a poll (see ``accounts.polling``) the
    behaviour is identical to the existing decorator, so these views remain
    safe to open directly in a browser. For a marked poll, an expired
    session returns JSON 401 with the login URL and an insufficient role
    returns JSON 403, letting the client pause polling and react without
    following an HTML redirect.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            login_url = redirect_to_login(request.get_full_path()).url
            response = poll_json_error(
                request, 'auth_required',
                'Your session has ended. Sign in again to resume live updates.',
                status=401, redirect_to=login_url,
            )
            if response is not None:
                return response
            return redirect_to_login(request.get_full_path())

        if request.user.is_admin_user or request.user.is_cashier:
            return view_func(request, *args, **kwargs)

        response = poll_json_error(
            request, 'forbidden',
            'Staff privileges are required for live updates.',
            status=403,
        )
        if response is not None:
            return response
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('menu:index')
    return wrapper


def staff_session_required(view_func):
    """Allow only active cashier/admin/owner accounts for staff session APIs.

    Guest requests get JSON 401 (or a login redirect for normal navigation).
    Authenticated users outside the approved staff set -- customers, kitchen
    staff, and deactivated accounts -- get JSON 403 for AJAX/fetch requests
    and are redirected to the menu for normal navigation.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            login_url = redirect_to_login(request.get_full_path()).url
            response = poll_json_error(
                request, 'auth_required',
                'Your session has ended. Sign in again to continue.',
                status=401, redirect_to=login_url,
            )
            if response is not None:
                return response
            return redirect_to_login(request.get_full_path())

        if (
            getattr(request.user, 'is_active', False)
            and (request.user.is_admin_user or request.user.is_cashier)
        ):
            return view_func(request, *args, **kwargs)

        response = poll_json_error(
            request, 'forbidden',
            'Staff privileges are required.',
            status=403,
        )
        if response is not None:
            return response
        messages.error(request, 'Access denied. Staff privileges required.')
        return redirect('menu:index')
    return wrapper
