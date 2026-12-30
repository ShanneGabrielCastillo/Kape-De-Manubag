"""Request middleware for the accounts app.

* ``EmailOTPProofMiddleware`` -- forces every authenticated session to carry
  the server-side email OTP proof for the current account/auth version.
* ``ActiveUserMiddleware`` -- logs out sessions whose account has been
  deactivated (or deleted), so deactivation takes effect immediately.
* ``SessionIdleTimeoutMiddleware`` -- expires authenticated sessions after a
  configurable period of inactivity.
* ``MFAEnforcementMiddleware`` -- legacy TOTP enforcement; a valid email OTP
  proof satisfies it.
"""

import time
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import SESSION_KEY, logout
from django.shortcuts import redirect
from django.urls import reverse

from . import email_otp, mfa
from .polling import (
    is_json_fetch_request,
    is_poll_request,
    is_session_status_path,
    poll_json_error,
    poll_return_url,
)


class EmailOTPProofMiddleware:
    """Reject authenticated sessions that lack a valid email OTP proof.

    Runs after session/authentication/message middleware and before active-user,
    idle-timeout, and MFA enforcement.  Existing sessions created before the
    cutover have no proof and are logged out immediately (no session rows are
    bulk-deleted and SECRET_KEY is not rotated).
    """

    PUBLIC_AUTH_PATHS = frozenset({
        '/accounts/login/',
        '/accounts/register/',
        '/accounts/logout/',
        '/accounts/email-otp/verify/',
        '/accounts/email-otp/resend/',
        '/accounts/email-otp/cancel/',
        '/admin/login/',
        '/admin/logout/',
    })

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_public_auth_path(self, path):
        return (
            path in self.PUBLIC_AUTH_PATHS
            or path.startswith('/accounts/password/reset/')
            or path.startswith('/static/')
            or path.startswith('/media/')
        )

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            return self.get_response(request)
        if email_otp.validate_session_proof(request, user):
            return self.get_response(request)

        previous_session_key = request.session.session_key
        user_pk = user.pk
        logout(request)
        # Keep any cart recoverable by the anonymous session. The old cart is
        # moved/merged by the existing guest cart recovery helper on a later
        # request.
        if previous_session_key:
            try:
                from apps.orders.cart import queue_guest_cart_recovery
                queue_guest_cart_recovery(request, previous_session_key)
            except Exception:
                pass
        messages.error(request, 'Please sign in again to continue.')
        from apps.audit.services import log_action
        try:
            log_action(
                None, 'email_otp.auth_rejected', None,
                object_type='customuser', object_id=str(user_pk),
                detail='reason=missing_or_invalid_session_proof',
            )
        except Exception:
            pass

        if self._is_public_auth_path(request.path):
            return self.get_response(request)

        is_admin_path = request.path.startswith('/admin/')
        target = reverse('admin:login') if is_admin_path else reverse('accounts:login')
        raw_next = request.get_full_path()
        if raw_next and raw_next != target:
            target = f'{target}?next={quote(raw_next)}'
        response = poll_json_error(
            request, 'auth_required',
            'Please sign in again to continue.',
            status=401, redirect_to=target,
        )
        if response is not None:
            return response
        return redirect(target)


class ActiveUserMiddleware:
    """Log out any session whose account is deactivated (or deleted).

    If the session stores a user id but ``request.user`` is anonymous, the
    account is either deactivated or no longer exists -- in both cases the
    session is invalid and is flushed. Anonymous users and the login page
    itself pass straight through (no redirect loop). No extra database query
    is performed: Django already resolved ``request.user`` for us.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.path != '/accounts/login/'
            and not request.user.is_authenticated
            and request.session.get(SESSION_KEY) is not None
        ):
            # logout() flushes the session (removing _auth_user_id); the
            # notice is queued into the fresh session so it is shown on the
            # login page after the redirect.
            logout(request)
            messages.error(
                request,
                'Your account has been deactivated. '
                'Please contact an administrator.',
            )
            # A polling client cannot follow a redirect to the login page —
            # it would receive HTML where it expects JSON. The session is
            # still logged out above; only the failure representation changes.
            response = poll_json_error(
                request, 'auth_required',
                'Your account is no longer active. Sign in again to continue.',
                status=401, redirect_to=reverse('accounts:login'),
            )
            if response is not None:
                return response
            return redirect('accounts:login')
        return self.get_response(request)


# Key under which the idle timeout middleware stores the last-activity
# timestamp (epoch seconds, so it round-trips safely through Django's JSON
# session serializer).
LAST_ACTIVITY_KEY = 'last_activity'


# Paths that must stay reachable while an MFA step is pending, otherwise the
# challenge screen itself (or logout) would redirect in a loop.
MFA_EXEMPT_PREFIXES = (
    '/accounts/login/',
    '/accounts/logout/',
    '/accounts/mfa/',
    '/admin/login/',
    '/admin/logout/',
    '/health/',
    '/static/',
    '/media/',
    '/favicon.ico',
)


class MFAEnforcementMiddleware:
    """Block MFA-enrolled accounts from any page until the session is verified.

    * An authenticated account with a confirmed device whose session has not
      passed MFA (or whose verification is older than
      ``MFA_SESSION_MAX_AGE_SECONDS``) is redirected to the challenge view.
      This is what stops direct navigation to ``/admin/`` or any staff URL.
    * Accounts without a confirmed device are only blocked from ``/admin/``,
      and only when ``MFA_REQUIRE_ADMIN_ENROLLMENT`` is enabled. It defaults
      to off so the rollout cannot lock out the existing administrator; turn
      it on once every admin has enrolled.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        # Email OTP is the login verification method. A valid email OTP proof
        # satisfies MFA enforcement and must never be sent to TOTP setup or a
        # TOTP challenge, even when MFA_REQUIRE_ADMIN_ENROLLMENT is enabled.
        if (
            user is not None
            and user.is_authenticated
            and email_otp.validate_session_proof(request, user)
        ):
            return self.get_response(request)
        if (
            user is not None
            and user.is_authenticated
            and (mfa.is_staff_user(user) or mfa.requires_admin_mfa(user))
            and not request.path.startswith(MFA_EXEMPT_PREFIXES)
        ):
            device = mfa.get_device(user)
            if device is None or not device.confirmed_at:
                if (
                    request.path.startswith('/admin/')
                    and getattr(settings, 'MFA_REQUIRE_ADMIN_ENROLLMENT', False)
                ):
                    messages.error(
                        request,
                        'Set up two-factor authentication before using the admin site.',
                    )
                    response = poll_json_error(
                        request, 'mfa_setup_required',
                        'Two-factor authentication setup is required.',
                        status=403, redirect_to=reverse('accounts:mfa_setup'),
                    )
                    if response is not None:
                        return response
                    return redirect('accounts:mfa_setup')
            elif not mfa.session_is_verified(request):
                # A marked poll is issued by a page, so sending the user back
                # to the polling URL after verification would show raw JSON.
                # Ordinary navigation keeps its exact-path redirect.
                next_url = (
                    poll_return_url(request)
                    if (is_poll_request(request) or is_json_fetch_request(request))
                    else request.get_full_path()
                )
                target = (
                    f"{reverse('accounts:mfa_challenge')}"
                    f"?next={quote(next_url)}"
                )
                # Never bypass the check: the poll is refused, with the
                # challenge URL in the body so the client can navigate there.
                response = poll_json_error(
                    request, 'mfa_required',
                    'Two-factor verification is required.',
                    status=403, redirect_to=target,
                )
                if response is not None:
                    return response
                return redirect(target)
        return self.get_response(request)


class SessionIdleTimeoutMiddleware:
    """Expire authenticated sessions after a period of inactivity.

    On every request from an authenticated user, the time since the last
    recorded activity is checked against ``SESSION_IDLE_TIMEOUT_MINUTES``. If
    the session has been idle longer than that, the user is logged out
    (session flushed) and sent to the login page with a friendly notice.
    Otherwise the activity timestamp is refreshed so the timer slides.

    The timestamp is stored as epoch seconds (a float) because Django's JSON
    session serializer converts ``datetime`` objects back into strings on
    read. To avoid a session-store write on *every* request, the timestamp is
    only refreshed when at least ``SESSION_IDLE_ACTIVITY_STEP_SECONDS`` have
    elapsed since the last recorded one.

    Settings are read at request time (not import time) so tests can use
    ``override_settings``.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and request.path != '/accounts/login/':
            response = self._enforce_idle_timeout(request)
            if response is not None:
                return response
        return self.get_response(request)

    def _enforce_idle_timeout(self, request):
        timeout_minutes = getattr(settings, 'SESSION_IDLE_TIMEOUT_MINUTES', 30)
        if not timeout_minutes:
            return None  # disabled (0 / None)

        now = time.time()
        last = request.session.get(LAST_ACTIVITY_KEY)

        # Guard against non-numeric values (corrupt/tampered session data)
        # so a bad timestamp can never turn into a 500 on the whole request.
        if last is not None and isinstance(last, (int, float)) \
                and now - last > timeout_minutes * 60:
            # logout() flushes the session; the notice is queued afterwards so
            # it lands in the fresh session and is shown on the login page.
            logout(request)
            messages.error(
                request,
                'Your session has expired due to inactivity. '
                'Please log in again.',
            )
            request.session[LAST_ACTIVITY_KEY] = now  # fresh session timestamp
            response = poll_json_error(
                request, 'session_expired',
                'Your session expired due to inactivity. Sign in again.',
                status=401, redirect_to=reverse('accounts:login'),
            )
            if response is not None:
                return response
            return redirect('accounts:login')

        # Polling requests are background traffic: they must NOT slide the
        # idle timer, otherwise an unattended page would keep its session
        # alive indefinitely. The expiry check above still applies, so a
        # poll can never outlive the idle window. The read-only customer and
        # staff session status endpoints are also always treated as status
        # requests.
        if is_poll_request(request) or is_session_status_path(request.path or ''):
            return None

        # Slide the timer, but only write to the session store at most once
        # per step (avoids a DB/session write on every single request).
        step = getattr(settings, 'SESSION_IDLE_ACTIVITY_STEP_SECONDS', 60)
        if last is None or not isinstance(last, (int, float)) \
                or now - last >= step:
            request.session[LAST_ACTIVITY_KEY] = now
        return None
