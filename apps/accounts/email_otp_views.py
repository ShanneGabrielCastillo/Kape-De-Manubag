"""Email OTP verification, resend, and cancellation views.

All state-changing endpoints require POST and Django's CSRF protection. OTP
values are never put in URLs, hidden fields, or browser storage.
"""
from datetime import timedelta

from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_http_methods

from . import auth_service, email_otp
from .email_otp import EmailOTPError
from .models import EmailOTPChallenge


def _context_for_pending(request, pending):
    challenge = (
        EmailOTPChallenge.objects
        .select_related('user')
        .filter(
            challenge_id=pending['challenge_id'],
            user_id=pending['uid'],
        )
        .first()
    )
    if challenge is None:
        return None, None
    user = challenge.user
    now = timezone.now()
    cooldown = email_otp._resend_cooldown_seconds()
    cooldown_remaining = 0
    if challenge.last_sent_at is not None:
        elapsed = (now - challenge.last_sent_at).total_seconds()
        if elapsed < cooldown:
            cooldown_remaining = max(1, int(cooldown - elapsed))
    expires_at = challenge.expires_at
    ttl_remaining = max(0, int((expires_at - now).total_seconds()))
    context = {
        'masked_email': email_otp.mask_email(user.email),
        'purpose': challenge.purpose,
        'expires_minutes': max(1, email_otp._ttl_seconds() // 60),
        'expires_in_seconds': ttl_remaining,
        'expires_at': expires_at,
        'resend_cooldown_seconds': cooldown_remaining,
    }
    return challenge, context


@never_cache
@require_http_methods(['GET', 'POST'])
def email_otp_verify(request):
    pending = email_otp.get_pending_session(request)
    if pending is None:
        messages.error(
            request, 'Your verification session has ended. Please sign in again.',
        )
        return redirect('accounts:login')

    challenge, context = _context_for_pending(request, pending)
    if challenge is None:
        email_otp.clear_pending_session(request)
        messages.error(
            request, 'Your verification session has ended. Please sign in again.',
        )
        return redirect('accounts:login')

    if request.method == 'POST':
        raw_otp = (
            request.POST.get('otp')
            or request.POST.get('code')
            or request.POST.get('verification_code')
            or ''
        )
        try:
            result = auth_service.verify_email_otp(request, raw_otp)
        except EmailOTPError as exc:
            if exc.code in ('no_pending', 'auth_rejected'):
                email_otp.clear_pending_session(request)
                messages.error(request, exc.message)
                return redirect('accounts:login')
            status = 429 if exc.code in (
                'rate_limited', 'resend_cooldown',
            ) else 400
            # Refresh expiry/cooldown display for the re-rendered page.
            _challenge_now, refreshed = _context_for_pending(request, pending)
            if refreshed is not None:
                context = refreshed
            context['error'] = exc.message
            return render(
                request, 'accounts/email_otp_verify.html', context, status=status,
            )
        return redirect(result['redirect_url'])

    return render(request, 'accounts/email_otp_verify.html', context)


@never_cache
@require_POST
def email_otp_resend(request):
    pending = email_otp.get_pending_session(request)
    if pending is None:
        messages.error(
            request, 'Your verification session has ended. Please sign in again.',
        )
        return redirect('accounts:login')
    try:
        email_otp.resend_challenge(request)
    except EmailOTPError as exc:
        if exc.code in (
            'no_pending', 'auth_rejected', 'expired', 'attempt_limit',
        ):
            email_otp.clear_pending_session(request)
            messages.error(request, exc.message)
            return redirect('accounts:login')
        messages.warning(request, exc.message)
        return redirect('accounts:email_otp_verify')
    messages.success(request, 'A new verification code has been sent.')
    return redirect('accounts:email_otp_verify')


@never_cache
@require_POST
def email_otp_cancel(request):
    pending = email_otp.get_pending_session(request)
    purpose = pending.get('purpose') if pending else ''
    email_otp.invalidate_challenge(request, reason='cancelled')
    messages.info(request, 'Verification cancelled.')
    if purpose == EmailOTPChallenge.PURPOSE_EMAIL_CHANGE and request.user.is_authenticated:
        return redirect('accounts:email_change')
    return redirect('accounts:login')
