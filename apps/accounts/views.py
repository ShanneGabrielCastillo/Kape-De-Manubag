import hashlib
import logging

from kape_de_manubag import email_transport
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import (
    login, logout, authenticate,
)
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode, url_has_allowed_host_and_scheme
from django.conf import settings
from django.views.decorators.http import require_POST, require_http_methods
from . import (
    auth_service, bruteforce, email_otp, mfa, registration_throttle,
    reset_throttle,
)
from .email_otp import EmailOTPError
from apps.accounts import email_change as _ec
from apps.accounts import email_change_throttle
from .forms import (
    CustomerRegistrationForm, LoginForm, StaffCreateForm,
    ProfileUpdateForm, StaffPasswordChangeForm, PasswordResetRequestForm,
    EmailChangeForm,
    REGISTRATION_DUPLICATE_MESSAGE,
)
from .models import CustomUser
from .validators import validate_password_strength
from apps.accounts.decorators import admin_required
from apps.audit.services import log_action
from apps.orders.cart import (
    preserve_guest_cart_after_login,
    queue_guest_cart_recovery,
)

logger = logging.getLogger(__name__)


def _default_login_redirect(user):
    """Role-appropriate landing page when no safe 'next' target exists."""
    if user.is_admin_user or user.is_cashier:
        return 'dashboard:index'
    if user.is_kitchen_staff:
        return 'kitchen:orders'
    return 'menu:index'


def _get_safe_next_url(request):
    """Return a validated, same-host redirect target or '' when unsafe.

    Uses Django's own login-view validation (``url_has_allowed_host_and_scheme``):
    rejects external hosts, protocol-relative URLs (``//evil.com``), non-HTTP
    schemes (``javascript:``, ``data:``), backslash host tricks and URL
    fragments, so the ``next`` parameter can never cause an open redirect.
    """
    next_url = request.POST.get('next') or request.GET.get('next') or ''
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return ''


def login_and_keep_guest_cart(request, user):
    """Log in and move any guest-session cart to the rotated session key.

    Cart recovery failure must not undo or hide a successful login. The old
    cart remains intact under its previous key, and a session marker lets a
    later page retry the move safely.
    """
    previous_session_key = request.session.session_key
    login(request, user)
    try:
        preserve_guest_cart_after_login(request, previous_session_key)
    except Exception:
        logger.exception('Guest cart preservation failed after login')
        queue_guest_cart_recovery(request, previous_session_key)
        if previous_session_key:
            messages.warning(
                request,
                'You are signed in, but your cart could not be restored yet. '
                'Your items are saved and will be restored when you open '
                'your cart.',
            )


def login_view(request):
    if request.user.is_authenticated:
        return redirect(_default_login_redirect(request.user))

    form = LoginForm(request, data=request.POST or None)

    if request.method == 'POST':
        # Brute-force guard: while a lockout is active, reject before any
        # credential check (the password is never even verified). The message
        # is the same whether or not the username exists, so lockouts never
        # leak account information. It is passed as a dedicated template
        # variable so the lockout notice (not the generic form error) is what
        # the user sees.
        remaining = bruteforce.get_lockout_remaining(request)
        if remaining is not None:
            return render(request, 'accounts/login.html', {
                'form': form,
                'lockout_message': bruteforce.lockout_message(remaining),
            })

        if form.is_valid():
            user = form.get_user()
            # Never follow a validated-only-at-this-point URL later: capture it
            # now and re-validate it when the email OTP challenge completes.
            next_url = _get_safe_next_url(request)

            # Email OTP is mandatory for every account type.  No authenticated
            # session exists until the OTP challenge is verified.
            try:
                auth_service.start_login_otp(request, user, next_url=next_url)
            except EmailOTPError as exc:
                if exc.code == 'rate_limited':
                    status = 429
                elif exc.code in ('provider_timeout', 'provider_auth_failed'):
                    status = 429 if exc.code == 'rate_limited' else 200
                else:
                    status = 200
                return render(request, 'accounts/login.html', {
                    'form': form,
                    'otp_error': exc.message,
                }, status=status)
            return redirect('accounts:email_otp_verify')
        else:
            # Record every failed submission -- for unknown usernames too --
            # so attackers cannot distinguish existing accounts from fake ones.
            bruteforce.register_failed_attempt(request)
            messages.error(request, 'Invalid username or password.')

    return render(request, 'accounts/login.html', {'form': form})


def register_view(request):
    """Public customer registration with persistent attempt throttling."""
    if request.user.is_authenticated:
        return redirect(_default_login_redirect(request.user))

    form = CustomerRegistrationForm(request.POST or None)

    if request.method == 'POST':
        email = request.POST.get('email', '')
        try:
            remaining = registration_throttle.claim_registration_attempt(
                request, email,
            )
        except DatabaseError:
            logger.exception('Registration throttle unavailable')
            form.add_error(
                None,
                'Registration is temporarily unavailable. Please try again shortly.',
            )
            return render(
                request, 'accounts/register.html', {'form': form}, status=503,
            )

        if remaining is not None:
            form.add_error(None, registration_throttle.lockout_message(remaining))
            return render(request, 'accounts/register.html', {'form': form}, status=429)

        if form.is_valid():
            next_url = _get_safe_next_url(request)
            try:
                with transaction.atomic():
                    user = form.save()
            except (ValidationError, IntegrityError):
                # A concurrent registration can pass form validation and then
                # hit the database uniqueness constraint. Keep the response
                # useful and generic, and never expose whether the existing
                # account is a customer or staff member.
                logger.warning('Registration duplicate conflict', exc_info=True)
                form.add_error(None, REGISTRATION_DUPLICATE_MESSAGE)
                return render(request, 'accounts/register.html', {'form': form})
            except DatabaseError:
                logger.exception('Customer registration save failed')
                form.add_error(
                    None,
                    'Registration is temporarily unavailable. Please try again shortly.',
                )
                return render(
                    request, 'accounts/register.html', {'form': form}, status=503,
                )

            # Account is created, but no authenticated session exists until
            # the email OTP is verified.
            try:
                auth_service.start_registration_otp(
                    request, user, next_url=next_url,
                )
            except EmailOTPError as exc:
                # Keep the account. No login, no provider details, and no
                # repair workflow; show a safe retry/sign-in message.
                logger.error(
                    'Registration OTP delivery failed for user pk=%s code=%s',
                    user.pk, exc.code,
                )
                status = 429 if exc.code == 'rate_limited' else 200
                return render(request, 'accounts/login.html', {
                    'form': LoginForm(request),
                    'otp_error': (
                        'Your account was created, but we could not send a '
                        'verification code right now. Please sign in to try again.'
                    ),
                }, status=status)
            return redirect('accounts:email_otp_verify')

    return render(request, 'accounts/register.html', {'form': form})


def logout_view(request):
    logout(request)
    messages.info(request, 'You have been logged out.')
    return redirect('accounts:login')


def _destroy_stored_image(storage, name):
    """Best-effort deletion of a previously stored private image.

    Returns True when the image is definitely gone -- destroyed, or
    already missing (the Cloudinary backend answers ``not found`` and
    the filesystem backend raises ``FileNotFoundError``; both mean
    "no longer there").  Returns False only when the deletion
    genuinely failed, so the caller can surface a warning instead of
    silently claiming success.  Never raises.
    """
    if not name:
        return True
    try:
        destroyed = storage.delete(name)
    except FileNotFoundError:
        return True
    except Exception as exc:
        # Storage/network failure (e.g. Cloudinary unreachable).  Only the
        # exception *class* is logged: storage/transport exception text can
        # embed signed delivery URLs or credential fragments, and the storage
        # layer's sanitization must not be relied on for third-party errors.
        logger.error(
            'Profile image deletion failed (storage_error=%s)',
            type(exc).__name__,
        )
        return False
    # FileSystemStorage.delete() returns None on success; the
    # Cloudinary backend returns an explicit bool.  Only an explicit
    # falsy (non-None) result is a failure.
    return True if destroyed is None else bool(destroyed)


@login_required
def profile_view(request):
    if request.method == 'POST':
        user = request.user
        # Remove Photo: clear the image without touching other fields.
        if request.POST.get('remove_photo') == '1':
            if user.profile_image:
                name = user.profile_image.name
                storage = user.profile_image.storage
                # Clear the database reference FIRST: an orphaned file
                # is recoverable (storage cleanup can be retried), while
                # a dangling reference would render a broken avatar on
                # every page until someone notices.
                user.profile_image = None
                user.profile_image_filename = ''
                user.save(update_fields=['profile_image', 'profile_image_filename'])
                if _destroy_stored_image(storage, name):
                    messages.success(request, 'Profile photo removed.')
                else:
                    messages.warning(
                        request,
                        'Your profile photo was removed from your profile, '
                        'but the stored image could not be deleted from '
                        'media storage. Please contact an administrator.'
                    )
            else:
                messages.success(request, 'Profile photo removed.')
            return redirect('accounts:profile')
        # Orphan control: capture the OLD image's name and storage
        # BEFORE the form is constructed.  ModelForm validation
        # (``_post_clean``) replaces the instance's FileField with the
        # new upload as soon as ``is_valid()`` runs, so any capture
        # taken after validation would read the NEW file's name and
        # delete the wrong asset.
        old_name = user.profile_image.name if user.profile_image else ''
        old_storage = user.profile_image.storage if old_name else None
        form = ProfileUpdateForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            # The old asset is destroyed only AFTER the new save has
            # committed -- if form.save() raises, the old image is
            # never touched.  When no new file was uploaded the stored
            # name is unchanged and nothing is deleted.  (If the DB
            # save fails after the new asset was uploaded, the *new*
            # asset is orphaned; that is unavoidable with any remote
            # storage and is accepted -- the old one survives.)
            user = form.save()
            new_name = user.profile_image.name if user.profile_image else ''
            if old_name and old_name != new_name:
                if not _destroy_stored_image(old_storage, old_name):
                    messages.warning(
                        request,
                        'Your new profile photo was saved, but the previous '
                        'image could not be removed from media storage. '
                        'Please contact an administrator.'
                    )
            messages.success(request, 'Profile updated successfully!')
            return redirect('accounts:profile')
    else:
        form = ProfileUpdateForm(instance=request.user)
    return render(request, 'accounts/profile.html', {
        'form': form,
        'mfa_enabled': mfa.has_confirmed_device(request.user),
        'mfa_eligible': mfa.can_enroll(request.user),
        'base_template': (
            'customers/base.html'
            if request.user.is_customer_account
            else 'base_admin.html'
        ),
    })


@login_required
@admin_required
def staff_list(request):
    staff = CustomUser.objects.filter(
        role__in=['admin', 'cashier', 'kitchen_staff']
    ).order_by('-created_at')

    q = request.GET.get('q', '').strip()
    if q:
        staff = staff.filter(
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
        )

    role_filter = request.GET.get('role', '').strip()
    if role_filter and role_filter in ['admin', 'cashier', 'kitchen_staff']:
        staff = staff.filter(role=role_filter)

    return render(request, 'accounts/staff_list.html', {
        'staff': staff,
        'search': q,
        'role_filter': role_filter,
    })


@login_required
@admin_required
def staff_create(request):
    if request.method == 'POST':
        form = StaffCreateForm(request.POST)
        if form.is_valid():
            user = form.save()
            log_action(request.user, 'staff.create', user, detail=f'role={user.role}')
            messages.success(request, f'Staff account for {user.username} created successfully!')
            return redirect('accounts:staff_list')
    else:
        form = StaffCreateForm()
    return render(request, 'accounts/staff_form.html', {'form': form, 'title': 'Add Staff'})


@login_required
@admin_required
@require_POST
def staff_toggle(request, pk):
    user = get_object_or_404(CustomUser, pk=pk)
    if user != request.user:
        try:
            if user.is_active:
                user.deactivate()
                log_action(request.user, 'staff.deactivate', user)
                status = 'deactivated'
            else:
                user.activate()
                log_action(request.user, 'staff.activate', user)
                status = 'activated'
        except ValidationError as exc:
            # The model guard blocks deactivating the last administrator;
            # keep the account active and tell the caller why.
            return JsonResponse({'success': False, 'error': ' '.join(exc.messages)})
        return JsonResponse({'success': True, 'status': status})
    return JsonResponse({'success': False, 'error': 'Cannot deactivate yourself'})


# ── Password Management Views ─────────────────────────────────────────────────

@login_required
def change_password(request):
    """Authenticated password-change for staff (admin + cashier).

    Uses Django's update_session_auth_hash() after a successful change so the
    user's session remains valid — they are NOT logged out, which is the
    expected UX for a deliberate password change (as opposed to a reset).
    The new password is hashed by Django's pipeline; it is never stored in
    plaintext or surfaced in logs/errors.

    When the request carries the ``X-Requested-With: XMLHttpRequest`` header
    (sent by the fetch-based form on the template) the view responds with JSON
    instead of a full-page render:

      • Success → {"ok": true,  "redirect": "<profile-url>"}
      • Failure → {"ok": false, "errors": {"field": ["msg", ...], ...}}

    This lets the browser display validation errors *without a page reload*,
    so the user never loses the values they have already typed.  Password
    values are never echoed back into the response — only error strings.
    """
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    form = StaffPasswordChangeForm(user=request.user, data=request.POST or None)

    if request.method == 'POST':
        if form.is_valid():
            password_error = None
            locked = None
            # Validate the old password again against the locked database row.
            # The password update, auth_version increment, and pending-challenge
            # invalidation are one transaction: any failure rolls back all
            # three, including a forced failure during challenge invalidation.
            try:
                with transaction.atomic():
                    locked = CustomUser.objects.select_for_update().get(
                        pk=request.user.pk,
                    )
                    if not locked.is_active:
                        password_error = (
                            None, 'Your account is no longer active.',
                        )
                    elif not locked.check_password(
                        form.cleaned_data['current_password'],
                    ):
                        password_error = (
                            'current_password',
                            'Your current password is incorrect.',
                        )
                    else:
                        locked.set_password(
                            form.cleaned_data['new_password1'],
                        )
                        locked.auth_version = (
                            (locked.auth_version or 1) + 1
                        )
                        email_otp.invalidate_pending_challenges(
                            locked, 'password_change',
                        )
                        locked.save(update_fields=[
                            'password', 'auth_version',
                        ])
            except CustomUser.DoesNotExist:
                locked = None
                password_error = (
                    None, 'Your account is no longer active.',
                )

            if password_error is not None:
                form.add_error(password_error[0], password_error[1])
            else:
                # Refresh only the in-memory secret state needed by Django's
                # session auth hash and the production OTP proof helper. Do not
                # write the stale request.user instance back to the database.
                request.user.password = locked.password
                request.user.auth_version = locked.auth_version
                email_otp.clear_pending_session(request)
                auth_service.update_current_session_after_credential_change(
                    request, request.user,
                )
                log_action(request.user, 'account.password_change',
                           request.user, object_repr=str(request.user))
                # Queue the success notification before responding. Django's
                # message framework stores it in the session, so it survives
                # the redirect (whether triggered client-side via JS or by a
                # plain POST fallback) and is rendered as a dismissable success
                # alert on My Profile.
                messages.success(request, 'Password changed successfully.')
                if is_ajax:
                    return JsonResponse({
                        'ok': True,
                        'redirect': reverse('accounts:profile'),
                    })
                return redirect('accounts:profile')

        # Form is invalid or the locked recheck rejected the request.
        if is_ajax:
            # Collect all field errors and non-field errors into a plain dict.
            # Passwords are NEVER included in this response — only the error
            # strings that Django generated (e.g. "too similar to username").
            errors = {}
            for field, errs in form.errors.items():
                errors[field] = list(errs)
            return JsonResponse({'ok': False, 'errors': errors})

    return render(request, 'accounts/change_password.html', {'form': form})


def password_reset_request(request):
    """Step 1 — user submits their email address.

    Sends a password-reset link to an active staff or customer account. The
    response is always the same success page whether or not a match is found
    (anti-enumeration: the user cannot tell whether an email is registered).

    Phase 5C: submissions are throttled per keyed-email-hash and per IP
    (see ``reset_throttle``).  The check runs before any account lookup or
    email delivery, and a throttled request receives the exact same
    redirect as any other — no email is sent and the response must not
    reveal that anything was suppressed.
    """
    form = PasswordResetRequestForm(data=request.POST or None)

    if request.method == 'POST' and form.is_valid():
        email = form.cleaned_data['email']

        # Brute-force guard: while throttled, reject before any account
        # lookup or email delivery.  The outward flow is identical to a
        # normal submission (same redirect target), so the requester cannot
        # distinguish throttling from success.
        remaining = reset_throttle.throttle_remaining(request, email)
        if remaining is not None:
            return redirect('accounts:password_reset_done')

        # Count every accepted submission — eligible or not — so probing
        # unknown addresses hits exactly the same counters as real ones.
        # (Throttled requests above are deliberately not re-counted: a
        # stale counter must never extend its own window.)
        reset_throttle.register_reset_request(request, email)

        # Look up any active account — staff and customers share this flow.
        # Use filter().first() rather than get() to avoid DoesNotExist
        # leaking account existence through exception timing.
        user = CustomUser.objects.filter(
            email__iexact=email,
            is_active=True,
        ).first()

        if user:
            # Build the uidb64/token pair using Django's built-in generator.
            # Tokens are HMAC-signed, embed the user's password hash and last-
            # login timestamp, and expire after PASSWORD_RESET_TIMEOUT seconds
            # (default 3 days).  No token is stored in the database.
            uid   = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)

            from django.urls import reverse
            reset_url = request.build_absolute_uri(
                reverse('accounts:password_reset_confirm',
                        kwargs={'uidb64': uid, 'token': token})
            )

            subject = 'Kape De Manubag — Password Reset'
            body = render_to_string('accounts/password_reset_email.html', {
                'user': user,
                'reset_url': reset_url,
                'site_name': 'Kape De Manubag',
            })

            try:
                digest = hashlib.sha256(
                    reset_url.encode('utf-8'),
                ).hexdigest()[:32]
                email_transport.send_email(
                    user.email,
                    subject,
                    body,
                    idempotency_key=f'kdm-password-reset-{digest}',
                    timeout=email_transport.timeout_seconds(),
                    user_agent='kdm-accounts/1',
                )
            except email_transport.EmailTransportError as exc:
                # Log only the safe code and internal PK. Never reveal the
                # failure to the requester; the same success page is shown.
                logger.error(
                    'Password reset email failed for user pk=%s code=%s',
                    user.pk, exc.code,
                )
            except Exception:
                logger.error(
                    'Password reset email failed for user pk=%s code=provider_error',
                    user.pk,
                )

        # Always redirect to the same "check your email" page regardless of
        # whether a matching account was found.
        return redirect('accounts:password_reset_done')

    return render(request, 'accounts/password_reset_request.html', {'form': form})


def password_reset_done(request):
    """Step 2 — confirmation page shown after the reset email is sent."""
    return render(request, 'accounts/password_reset_done.html')


def password_reset_confirm(request, uidb64, token):
    """Step 3 — user clicks the link and sets a new password.

    The uidb64/token pair is validated by Django's built-in token generator.
    An invalid or expired link shows a clear error and never processes a
    password change.  The new password is validated against every configured
    AUTH_PASSWORD_VALIDATORS rule before being stored.
    """
    # Decode and look up the user — treat any error as an invalid link.
    try:
        uid  = force_str(urlsafe_base64_decode(uidb64))
        user = CustomUser.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, CustomUser.DoesNotExist):
        user = None

    # Check the token is valid and unused for this user.
    token_valid = (
        user is not None
        and user.is_active
        and default_token_generator.check_token(user, token)
    )

    if not token_valid:
        return render(request, 'accounts/password_reset_confirm.html', {
            'invalid_link': True,
        })

    if request.method == 'POST':
        new_password1 = request.POST.get('new_password1', '')
        new_password2 = request.POST.get('new_password2', '')
        errors = []

        if new_password1 != new_password2:
            errors.append('The two passwords did not match.')
        else:
            from django.contrib.auth import password_validation
            from django import forms as django_forms
            # 1) Strength check (mirrors frontend JS — score >= 4/5 criteria)
            try:
                validate_password_strength(new_password1)
            except django_forms.ValidationError as exc:
                errors.extend(exc.messages)
            if not errors:
                # 2) Django's built-in validators (only run if strength passed)
                try:
                    password_validation.validate_password(new_password1, user)
                except django_forms.ValidationError as exc:
                    errors.extend(exc.messages)

        if errors:
            return render(request, 'accounts/password_reset_confirm.html', {
                'invalid_link': False,
                'errors': errors,
                'uidb64': uidb64,
                'token': token,
            })

        invalid_after_lock = False
        locked = None
        with transaction.atomic():
            try:
                locked = CustomUser.objects.select_for_update().get(pk=user.pk)
            except CustomUser.DoesNotExist:
                locked = None
                invalid_after_lock = True
            if locked is not None and (
                not locked.is_active
                or not default_token_generator.check_token(locked, token)
            ):
                invalid_after_lock = True
            if not invalid_after_lock:
                locked.set_password(new_password1)
                email_otp.invalidate_pending_challenges(
                    locked, 'password_reset',
                )
                locked.auth_version = (locked.auth_version or 1) + 1
                locked.save(update_fields=['password', 'auth_version'])
        if invalid_after_lock:
            return render(request, 'accounts/password_reset_confirm.html', {
                'invalid_link': True,
            })
        user = locked
        log_action(user, 'account.password_reset', user,
                   object_repr=str(user))
        messages.success(request, 'Your password has been reset. You can now log in.')
        return redirect('accounts:login')

    return render(request, 'accounts/password_reset_confirm.html', {
        'invalid_link': False,
        'uidb64': uidb64,
        'token': token,
    })


# ── Email change views (Phase 6 Step 4) ──────────────────────────────────────

EMAIL_CHANGE_UNAVAILABLE = (
    'That email address is not available. '
    'Please choose a different address.'
)


@require_http_methods(['GET', 'POST'])
@login_required
def change_email_view(request):
    """Step 1: authenticated user submits a proposed new email.

    Every syntactically valid submission increments the throttle (before
    any availability check or send attempt) and returns the same generic
    response, so the caller cannot distinguish available, occupied, or
    same-as-current addresses.
    """
    if request.method == 'POST':
        form = EmailChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            new_email = form.cleaned_data['new_email']

            # 1. Throttle check — before anything else.
            remaining = email_change_throttle.throttle_remaining(
                request, request.user
            )
            if remaining is not None:
                messages.warning(
                    request,
                    'You have requested too many email changes. '
                    'Please try again later.',
                )
                return redirect('accounts:email_change')

            # 2. Increment throttle — every syntactically valid submission
            #    counts, including occupied/same addresses and failures.
            email_change_throttle.register_email_change_request(
                request, request.user
            )

            # 3. Fresh OTP to the CURRENT registered email. Availability of
            #    the proposed address is checked only after this OTP succeeds,
            #    so this step does not disclose whether the new address is free.
            try:
                auth_service.start_email_change_otp(
                    request, request.user, new_email,
                    next_url=reverse('accounts:email_change'),
                )
            except EmailOTPError as exc:
                logger.error(
                    'Email change OTP start failed for user pk=%s code=%s',
                    request.user.pk, exc.code,
                )
                if exc.code == 'rate_limited':
                    messages.warning(request, exc.message)
                else:
                    messages.error(
                        request,
                        'We could not start email verification right now. '
                        'Please try again later.',
                    )
                return redirect('accounts:email_change')
            messages.info(
                request,
                'Enter the verification code sent to your current email address.',
            )
            return redirect('accounts:email_otp_verify')
    else:
        form = EmailChangeForm(user=request.user)
    return render(request, 'accounts/email_change_request.html', {
        'form': form,
        'base_template': (
            'customers/base.html'
            if request.user.is_customer_account
            else 'base_admin.html'
        ),
    })


def _validate_ec_token_light(token):
    """Cryptographic-only token check for the GET pre-flight.

    Returns the payload dict, or None on any failure.
    Does NOT lock the user row or perform state rechecks.
    """
    try:
        return _ec.decode_email_change_token(token)
    except (signing.SignatureExpired, signing.BadSignature):
        return None


@require_http_methods(['GET', 'POST'])
def confirm_email_change(request, token):
    """Step 2: user clicks the verification link.

    GET  — validates token cryptographically, renders a confirmation page.
           No DB write, no email send, no audit entry.
    POST — independently re-validates everything, acquires a row lock,
           rechecks active/ce/pw state, writes the new email, registers
           on-commit callbacks for the audit entry and old-address
           security notification.
    """
    if request.method == 'GET':
        payload = _validate_ec_token_light(token)
        if payload is None:
            return render(request, 'accounts/email_change_confirm.html',
                          {'invalid_link': True})
        proposed = payload.get('email', '')
        return render(request, 'accounts/email_change_confirm.html', {
            'valid': True,
            'token': token,
            'proposed_email': proposed,
        })

    # POST — full independent re-validation and atomic update.
    try:
        payload = _ec.decode_email_change_token(token)
    except (signing.SignatureExpired, signing.BadSignature):
        return render(request, 'accounts/email_change_confirm.html',
                      {'invalid_link': True})

    new_email = _ec.normalize_email(payload.get('email', ''))
    result = 'invalid'
    locked_user = None

    try:
        with transaction.atomic():
            # 1. Lock the user row — serialises concurrent confirmations on PG.
            try:
                locked_user = CustomUser.objects.select_for_update().get(
                    pk=payload.get('uid'),
                )
            except CustomUser.DoesNotExist:
                result = 'invalid'
            else:
                # 2. Recheck active state under the lock.
                if not locked_user.is_active:
                    result = 'invalid'

                # 3. Recheck current-email binding (stale-token detection).
                elif locked_user.email.strip().casefold() != payload.get('ce', ''):
                    result = 'invalid'

                # 4. Recheck password-state digest.
                elif not _ec.verify_password_state(locked_user, payload):
                    result = 'invalid'

                else:
                    # 5. Availability check using the locked row's pk.
                    if CustomUser.objects.filter(
                        email__iexact=new_email,
                    ).exclude(pk=locked_user.pk).exists():
                        result = 'unavailable'
                    else:
                        # 6. Capture the exact stored email BEFORE modifying.
                        #    old_email preserves original casing for the
                        #    security notification. payload['ce'] is casefolded
                        #    and is used only for the stale-token check above.
                        old_email = locked_user.email

                        # 7. CustomUser.save() detects the email change,
                        #    bumps auth_version once, and invalidates pending
                        #    OTP challenges in this transaction.
                        locked_user.email = new_email
                        locked_user.save(update_fields=[
                            'email', 'updated_at',
                        ])

                        # 8. Register post-commit callbacks inside the block so
                        #    they fire only on a successful commit.
                        transaction.on_commit(
                            lambda u=locked_user, old=old_email, new=new_email:
                                _ec_post_commit(u, old, new)
                        )
                        result = 'success'

    except ValidationError as exc:
        # CustomUser.save() converts the duplicate-email IntegrityError into
        # ValidationError({'email': EMAIL_DUPLICATE_MESSAGE}).  Catching here
        # (outside the atomic block) means the connection is clean — no
        # TransactionManagementError risk.
        from .models import EMAIL_DUPLICATE_MESSAGE as _EDM
        email_errs = getattr(exc, 'message_dict', {}).get('email', [])
        if any(_EDM in str(m) for m in email_errs):
            result = 'unavailable'
        else:
            raise  # last-admin guard or unexpected constraint

    if result == 'success':
        if (request.user.is_authenticated
                and locked_user is not None
                and request.user.pk == locked_user.pk):
            # Preserve only the confirming session: refresh its auth hash and
            # email OTP proof with the new auth_version. Other sessions fail
            # proof validation on their next request.
            email_otp.clear_pending_session(request)
            auth_service.update_current_session_after_credential_change(
                request, locked_user,
            )
            messages.success(
                request,
                'Your email address has been updated. '
                'A security notification has been sent to your previous address.',
            )
            return redirect('accounts:profile')
        messages.success(
            request,
            'Your email address has been updated. '
            'A security notification has been sent to your previous address.',
        )
        return redirect('accounts:login')

    if result == 'unavailable':
        return render(request, 'accounts/email_change_confirm.html', {
            'address_unavailable': True,
            'message': EMAIL_CHANGE_UNAVAILABLE,
        })
    return render(request, 'accounts/email_change_confirm.html',
                  {'invalid_link': True})


def _ec_post_commit(user, old_email, new_email):
    """Fire after a successful email-change commit: audit + notification."""
    log_action(user, 'account.email_change', user)
    try:
        subject = 'Kape De Manubag — Your email address was changed'
        body = render_to_string(
            'accounts/email_change_notification.html',
            {
                'new_email': new_email,
                'site_name': 'Kape De Manubag',
                'support_text': (
                    'If you did not make this change, '
                    'contact us immediately.'
                ),
            },
        )
        digest = hashlib.sha256(
            f'{old_email}\x1f{new_email}'.encode('utf-8'),
        ).hexdigest()[:32]
        email_transport.send_email(
            old_email,
            subject,
            body,
            idempotency_key=f'kdm-email-change-notify-{user.pk}-{digest}',
            timeout=email_transport.timeout_seconds(),
            user_agent='kdm-accounts/1',
        )
    except email_transport.EmailTransportError as exc:
        logger.error(
            'Email change notification send failed for user pk=%s code=%s',
            user.pk, exc.code,
        )
    except Exception:
        logger.error(
            'Email change notification send failed for user pk=%s code=provider_error',
            user.pk,
        )
