"""Unified email OTP authentication orchestration.

Only successful email OTP verification may call ``login()`` (through the
existing ``login_and_keep_guest_cart`` helper) or establish an authenticated
session.  Registration, normal login, Django Admin login, and email-change
re-authentication all use the same challenge service here.
"""
import hashlib
import logging

from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.urls import reverse
from django.template.loader import render_to_string

from kape_de_manubag import email_transport

from . import bruteforce, client_ip, email_otp, mfa
from . import email_change as email_change_tokens
from .email_otp import EmailOTPError
from .models import CustomUser, EmailOTPChallenge, normalize_email

logger = logging.getLogger(__name__)


def default_landing_url(user):
    if user.is_admin_user or user.is_cashier:
        return reverse('dashboard:index')
    if user.is_kitchen_staff:
        return reverse('kitchen:orders')
    return reverse('menu:index')


def _safe_next(request, raw, default='', *, prefix=None):
    return mfa.safe_next_url(request, raw, default, prefix=prefix)


def _clear_login_failures(request, user):
    bruteforce.clear_failed_attempts_for(
        user.username, client_ip.get_client_ip(request),
    )


def _login_after_otp(request, user):
    """Call the existing login helper only after OTP verification succeeded."""
    from .views import login_and_keep_guest_cart

    # Legacy TOTP pending state must never survive alongside email OTP.
    request.session.pop('mfa_pending', None)
    request.session.pop('mfa_verified', None)
    login_and_keep_guest_cart(request, user)


def start_login_otp(request, user, *, next_url=''):
    """Start email OTP after username/password authentication."""
    return email_otp.start_challenge(
        request, user, EmailOTPChallenge.PURPOSE_LOGIN, next_url=next_url,
    )


def start_registration_otp(request, user, *, next_url=''):
    """Start email OTP after creating a customer account (no login yet)."""
    return email_otp.start_challenge(
        request, user, EmailOTPChallenge.PURPOSE_REGISTRATION,
        next_url=next_url,
    )


def start_admin_otp(request, user, *, next_url=''):
    """Start email OTP after Django Admin credential validation."""
    # Django Admin requires an active staff account. A superuser flag alone
    # with is_staff=False must not gain admin access through this flow.
    if (
        user is None
        or not getattr(user, 'is_active', False)
        or not getattr(user, 'is_staff', False)
    ):
        raise EmailOTPError('auth_rejected')
    return email_otp.start_challenge(
        request, user, EmailOTPChallenge.PURPOSE_ADMIN, next_url=next_url,
    )


def start_email_change_otp(request, user, new_email, *, next_url=''):
    """Start fresh OTP verification on the current registered email."""
    if (
        user is None
        or not request.user.is_authenticated
        or request.user.pk != user.pk
        or not email_otp.validate_session_proof(request, request.user)
    ):
        raise EmailOTPError('auth_rejected')
    return email_otp.start_challenge(
        request,
        user,
        EmailOTPChallenge.PURPOSE_EMAIL_CHANGE,
        next_url=next_url,
        extra={'new_email': new_email},
    )


def _send_email_change_confirmation(request, user, new_email):
    """Send the signed new-address confirmation through the shared transport."""
    token = email_change_tokens.make_email_change_token(user, new_email)
    confirm_url = request.build_absolute_uri(
        reverse('accounts:email_change_confirm', args=[token]),
    )
    body = render_to_string('accounts/email_change_email.html', {
        'user': user,
        'confirm_url': confirm_url,
        'site_name': 'Kape De Manubag',
    })
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()[:32]
    return email_transport.send_email(
        new_email,
        'Kape De Manubag — Confirm your new email address',
        body,
        idempotency_key=f'kdm-email-change-confirm-{digest}',
        timeout=email_transport.timeout_seconds(),
        user_agent='kdm-accounts/1',
    )


def verify_email_otp(request, raw_otp):
    """Verify the pending email OTP and perform the purpose-specific finish.

    Returns a dictionary with ``redirect_url`` and ``user``.  Never creates an
    authenticated session before the underlying service has atomically
    consumed the challenge.
    """
    result = email_otp.verify_otp(request, raw_otp)
    challenge = result['challenge']
    user = result['user']
    pending = result['pending']
    purpose = challenge.purpose
    next_url = pending.get('next') or ''
    extra = pending.get('extra') or {}

    if purpose == EmailOTPChallenge.PURPOSE_EMAIL_CHANGE:
        # Email change is an authenticated action; the current session must
        # still be valid and belong to the account whose OTP was consumed.
        if (
            not request.user.is_authenticated
            or request.user.pk != user.pk
            or not email_otp.validate_session_proof(request, request.user)
        ):
            email_otp.clear_pending_session(request)
            raise EmailOTPError('auth_rejected')

        email_otp.clear_pending_session(request)
        new_email = normalize_email(extra.get('new_email'))
        # Availability is checked only after the fresh OTP succeeds, so the
        # OTP step never disclosed whether the proposed address is available.
        same = new_email.casefold() == (user.email or '').strip().casefold()
        taken = bool(new_email) and CustomUser.objects.filter(
            email__iexact=new_email,
        ).exclude(pk=user.pk).exists()
        if not new_email or same or taken:
            messages.info(
                request,
                'If that address is eligible, a verification email has been sent.',
            )
            return {
                'redirect_url': reverse('accounts:email_change'),
                'user': user,
                'purpose': purpose,
            }
        try:
            _send_email_change_confirmation(request, user, new_email)
        except email_transport.EmailTransportError:
            logger.error(
                'Email change confirmation send failed for user pk=%s',
                user.pk,
            )
            messages.error(
                request,
                'We could not send a confirmation email right now. '
                'Please try again later.',
            )
            return {
                'redirect_url': reverse('accounts:email_change'),
                'user': user,
                'purpose': purpose,
            }
        messages.info(
            request,
            'A confirmation email has been sent to the new address. '
            'Open the link in that email to finish changing your email.',
        )
        return {
            'redirect_url': reverse('accounts:email_change'),
            'user': user,
            'purpose': purpose,
        }

    # Login, registration, and Django Admin login all create the session only
    # here, after the one-time challenge was successfully consumed.
    if purpose == EmailOTPChallenge.PURPOSE_ADMIN:
        if not user.is_staff:
            email_otp.clear_pending_session(request)
            raise EmailOTPError('auth_rejected')

    email_otp.clear_pending_session(request)
    _login_after_otp(request, user)
    email_otp.create_session_proof(request, user)
    _clear_login_failures(request, user)

    if purpose == EmailOTPChallenge.PURPOSE_ADMIN:
        default = reverse('admin:index')
        redirect_url = _safe_next(
            request, next_url, default, prefix='/admin/',
        )
    elif purpose == EmailOTPChallenge.PURPOSE_REGISTRATION:
        redirect_url = _safe_next(
            request, next_url, reverse('menu:index'),
        )
        messages.success(
            request,
            'Welcome to Kape De Manubag! Your customer account is ready.',
        )
    else:
        redirect_url = _safe_next(
            request, next_url, default_landing_url(user),
        )
        messages.success(
            request,
            f'Welcome back, {user.first_name or user.username}!',
        )

    return {
        'redirect_url': redirect_url,
        'user': user,
        'purpose': purpose,
    }


def update_current_session_after_credential_change(request, user):
    """Rotate the session auth hash and refresh the email OTP proof.

    Keeps the confirming session authenticated while the incremented
    ``auth_version`` invalidates every other session.
    """
    update_session_auth_hash(request, user)
    email_otp.create_session_proof(request, user)
