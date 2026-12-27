"""
Custom User Model for Kape De Manubag System
Supports Admin, Cashier, and Customer roles
"""
import threading
import uuid
from contextlib import contextmanager, nullcontext

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from kape_de_manubag.storage import private_storage


LAST_ADMIN_ERROR = (
    'Cannot remove the last administrator account. '
    'Promote another user to administrator first.'
)

EMAIL_DUPLICATE_MESSAGE = (
    'This email address is already registered. Please use another email.'
)


def normalize_email(value):
    """Strip leading/trailing whitespace from an email address."""
    return (value or '').strip()


_ADMIN_GUARD_LOCK_KEY = 0x4B444D41444D494E
_LOCAL_SAVE_LOCK = threading.RLock()


@contextmanager
def _local_save_serialization():
    """Serialise lifecycle saves on SQLite for same-process tests.

    PostgreSQL uses row locks for individual users and an advisory lock for
    administrator-removal transitions. SQLite ignores ``select_for_update``,
    so a process-local lock keeps concurrent in-process saves deterministic.
    PostgreSQL does not use this lock.
    """
    if connection.vendor == 'postgresql':
        yield
    else:
        with _LOCAL_SAVE_LOCK:
            yield


@contextmanager
def _serialized_admin_mutation():
    """Serialise changes that could remove the last active administrator.

    On PostgreSQL this takes a transaction-scoped advisory lock, so two
    transactions removing different administrator rows cannot both pass the
    last-admin check. The lock is released automatically on commit/rollback.
    On SQLite the process-local save lock is re-entrant and already held by
    ``save()`` for the whole transaction.
    """
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_advisory_xact_lock(%s)',
                [_ADMIN_GUARD_LOCK_KEY],
            )
        yield
    else:
        with _LOCAL_SAVE_LOCK:
            yield


class CustomUser(AbstractUser):
    """Extended user model with role-based access"""

    ROLE_CHOICES = [
        ('admin', 'Admin'),
        ('cashier', 'Cashier'),
        ('kitchen_staff', 'Kitchen Staff'),
        ('customer', 'Customer'),
    ]

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='customer')
    # Email is required for every account because email OTP is mandatory for
    # sign-in. Legacy rows with an empty/invalid email remain readable and
    # unrelated updates to them are not blocked (see _email_needs_validation).
    email = models.EmailField('email address', blank=False)
    auth_version = models.PositiveIntegerField(
        default=1,
        help_text='Incremented when existing sessions must be invalidated.',
    )
    phone = models.CharField(max_length=15, blank=True, null=True)
    # Avatars are private: any authenticated user may view them, anonymous
    # visitors may not.  See kape_de_manubag/storage.py.
    profile_image = models.ImageField(
        upload_to='profiles/', storage=private_storage, blank=True, null=True,
    )
    profile_image_filename = models.CharField(
        max_length=255, blank=True, default='',
        help_text='Original filename of the uploaded profile image (user-facing display only).'
    )
    deactivated_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When this account was soft-deactivated (is_active=False). '
                  'Null while the account is active.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.get_full_name() or self.username} ({self.get_role_display()})"

    @property
    def is_admin_user(self):
        return self.role == 'admin' or self.is_superuser

    @property
    def is_cashier(self):
        return self.role == 'cashier'

    @property
    def is_kitchen_staff(self):
        return self.role == 'kitchen_staff'

    @property
    def is_customer(self):
        return self.role == 'customer'

    @property
    def is_customer_account(self):
        """True only for an active, non-staff customer account."""
        return (
            self.is_active
            and self.role == 'customer'
            and not self.is_staff
            and not self.is_superuser
        )

    # ── Soft-deactivation workflow ──────────────────────────────────────────
    # Accounts are deactivated, never deleted, so every historical record
    # (orders, finance records, reports) keeps its reference to this user.

    def deactivate(self):
        """Soft-deactivate this account (blocked for the last administrator).

        ``save()`` detects the active->inactive transition, sets
        ``deactivated_at``, bumps ``auth_version`` once, and invalidates pending
        Email OTP challenges.
        """
        self.is_active = False
        self.deactivated_at = timezone.now()
        self.save(update_fields=[
            'is_active', 'deactivated_at', 'updated_at',
        ])

    def activate(self):
        """Re-activate a deactivated account."""
        self.is_active = True
        self.deactivated_at = None
        self.save(update_fields=['is_active', 'deactivated_at', 'updated_at'])

    # ── Last-administrator protection ────────────────────────────────────────
    # An "administrator" is any active user with role='admin' or is_superuser
    # (the same definition as is_admin_user). These guards are enforced at the
    # model layer so every code path -- forms, views, the admin site, and
    # direct ORM calls -- validates role changes identically.

    @classmethod
    def other_active_admins_exist(cls, exclude_pk):
        """True if an active administrator other than ``exclude_pk`` exists."""
        return cls.objects.filter(
            is_active=True,
        ).exclude(pk=exclude_pk).filter(
            Q(role='admin') | Q(is_superuser=True),
        ).exists()

    def _removes_last_admin(self, *, old_state=None, proposed_is_active=None,
                            proposed_is_admin=None):
        """True if saving/deleting this persisted user would leave the system
        with zero active administrators.

        ``save()`` passes the row values read under ``select_for_update()``
        plus the effective proposed state (honouring ``update_fields``) so a
        stale in-memory instance cannot bypass the guard. Other callers
        (``clean()``, ``delete()`` pre-checks) use the database lookup below;
        ``save()`` rechecks again inside the transaction before writing.

        Note: ``QuerySet.update()`` (e.g. a bulk ``role`` change) bypasses
        save/delete/signals entirely, so it is not covered here; the app has
        no such code path, and ``is_staff`` alone is intentionally not part
        of the definition (it affects only Django-admin access).
        """
        if self.pk is None:
            return False                      # creating a user never removes one
        if old_state is None:
            old = type(self).objects.filter(pk=self.pk).values(
                'is_active', 'role', 'is_superuser',
            ).first()
        else:
            old = old_state
        if old is None:
            return False
        old_is_admin = (
            old['role'] == 'admin' or bool(old['is_superuser'])
        )
        if not old_is_admin or not old['is_active']:
            return False                      # not an active administrator
        if proposed_is_admin is None:
            proposed_is_admin = self.is_admin_user
        if proposed_is_active is None:
            proposed_is_active = bool(self.is_active)
        if proposed_is_admin and proposed_is_active:
            return False                      # still an active administrator
        # Administrator capability is being removed (demotion or
        # deactivation) -- only allowed while another one remains.
        return not type(self).other_active_admins_exist(self.pk)

    def _email_in_use(self):
        """True when another account (any role or status) uses this email."""
        if not self.email:
            return False
        qs = type(self).objects.filter(email__iexact=self.email)
        if self.pk is not None:
            qs = qs.exclude(pk=self.pk)
        return qs.exists()

    def _email_needs_validation(self, update_fields=None):
        """Validate email for new accounts and email changes only.

        Unrelated updates to a legacy row (for example changing a name while
        an old stored email is empty) must keep working. A caller that passes
        ``update_fields`` without ``email`` is explicitly not changing it.
        """
        if self._state.adding:
            return True
        if update_fields is not None and 'email' not in update_fields:
            return False
        old = type(self).objects.filter(pk=self.pk).values_list(
            'email', flat=True,
        ).first()
        return old is None or normalize_email(old) != self.email

    def _validate_email_value(self):
        if not self.email:
            raise ValidationError({'email': 'This field is required.'})
        try:
            validate_email(self.email)
        except ValidationError:
            raise ValidationError({'email': 'Enter a valid email address.'})

    def clean_fields(self, exclude=None):
        self.email = normalize_email(self.email)
        super().clean_fields(exclude=exclude)

    def clean(self):
        """Full validation; run by every ModelForm (including the admin site)."""
        super().clean()
        self.email = normalize_email(self.email)
        if self._email_needs_validation():
            self._validate_email_value()
        if self._email_in_use():
            raise ValidationError({'email': EMAIL_DUPLICATE_MESSAGE})
        if self._removes_last_admin():
            raise ValidationError(LAST_ADMIN_ERROR)

    def save(self, *args, **kwargs):
        # Defense in depth: .save() bypasses clean(), so enforce the rule here
        # too (covers direct ORM writes such as staff_toggle deactivating a
        # user). Callers surface the friendly message where appropriate.
        # CAUTION: raising inside a transaction.atomic() block marks the
        # connection for rollback -- callers that catch and continue querying
        # must do so inside a savepoint (see the tests).
        update_fields = kwargs.get('update_fields')
        self.email = normalize_email(self.email)

        def _duplicate_email_error():
            return ValidationError({'email': EMAIL_DUPLICATE_MESSAGE})

        # New rows have no lifecycle state or row to lock. Validate and write
        # as before; the database constraint still catches concurrent inserts.
        if self._state.adding or self.pk is None:
            self._validate_email_value()
            if self._email_in_use():
                raise _duplicate_email_error()
            try:
                super(CustomUser, self).save(*args, **kwargs)
            except IntegrityError as exc:
                if 'unique_customuser_email_ci' in str(exc):
                    raise _duplicate_email_error()
                raise
            return

        # Existing users: lock the row, evaluate lifecycle state, write, and
        # invalidate pending OTP challenges in one transaction. Never derive
        # auth_version or the last-admin decision from stale in-memory state.
        try:
            with _local_save_serialization():
                with transaction.atomic():
                    old_row = (
                        type(self).objects.select_for_update()
                        .filter(pk=self.pk)
                        .values(
                            'email', 'is_active', 'deactivated_at',
                            'auth_version', 'role', 'is_superuser',
                        )
                        .first()
                    )
                    fields = (
                        None if update_fields is None else list(update_fields)
                    )

                    def _will_save(field):
                        return fields is None or field in fields

                    # Email validation and uniqueness use the locked row as the
                    # old value. Unrelated update_fields that exclude email do
                    # not revalidate or write a possibly stale in-memory email.
                    if _will_save('email'):
                        if (
                            old_row is None
                            or normalize_email(old_row['email']) != self.email
                        ):
                            self._validate_email_value()
                        if self._email_in_use():
                            raise _duplicate_email_error()

                    # All lifecycle flags come from the locked database row.
                    email_changed = (
                        old_row is not None
                        and _will_save('email')
                        and normalize_email(old_row['email']) != self.email
                    )
                    deactivating = (
                        old_row is not None
                        and _will_save('is_active')
                        and old_row['is_active']
                        and not self.is_active
                    )
                    reactivating = (
                        old_row is not None
                        and _will_save('is_active')
                        and not old_row['is_active']
                        and self.is_active
                    )
                    security_change = email_changed or deactivating

                    # Evaluate the last-admin guard against the effective
                    # post-save state, honouring update_fields. Only a removal
                    # of an active administrator needs the cross-row lock.
                    if old_row is not None:
                        proposed_role = (
                            self.role if _will_save('role')
                            else old_row['role']
                        )
                        proposed_is_superuser = (
                            bool(self.is_superuser)
                            if _will_save('is_superuser')
                            else bool(old_row['is_superuser'])
                        )
                        proposed_is_admin = (
                            proposed_role == 'admin' or proposed_is_superuser
                        )
                        proposed_is_active = (
                            bool(self.is_active) if _will_save('is_active')
                            else bool(old_row['is_active'])
                        )
                        old_is_active_admin = (
                            (old_row['role'] == 'admin'
                             or bool(old_row['is_superuser']))
                            and bool(old_row['is_active'])
                        )
                        admin_removal_candidate = (
                            old_is_active_admin
                            and not (proposed_is_active and proposed_is_admin)
                        )
                    else:
                        proposed_is_active = bool(self.is_active)
                        proposed_is_admin = self.is_admin_user
                        admin_removal_candidate = False

                    admin_lock = (
                        _serialized_admin_mutation()
                        if admin_removal_candidate else nullcontext()
                    )
                    with admin_lock:
                        if admin_removal_candidate and self._removes_last_admin(
                            old_state=old_row,
                            proposed_is_active=proposed_is_active,
                            proposed_is_admin=proposed_is_admin,
                        ):
                            raise ValidationError(LAST_ADMIN_ERROR)

                        # Policy for a combined email change and deactivation:
                        # one save is one lifecycle transition. auth_version
                        # increments exactly once, and all pending challenges are
                        # invalidated once. The reason is 'email_change' when
                        # the email changed in that save, else 'deactivated'.
                        if deactivating:
                            # Use the locked lifecycle value, never a stale
                            # in-memory timestamp, to set deactivated_at.
                            stored_deactivated_at = old_row['deactivated_at']
                            if stored_deactivated_at is not None:
                                self.deactivated_at = stored_deactivated_at
                            else:
                                self.deactivated_at = timezone.now()
                            if fields is not None:
                                for field in (
                                    'deactivated_at', 'auth_version', 'updated_at',
                                ):
                                    if field not in fields:
                                        fields.append(field)
                        elif reactivating:
                            self.deactivated_at = None
                            if fields is not None:
                                for field in (
                                    'deactivated_at', 'updated_at',
                                ):
                                    if field not in fields:
                                        fields.append(field)
                        if security_change:
                            self.auth_version = (
                                (old_row['auth_version'] or 1) + 1
                            )
                            if (
                                fields is not None
                                and 'auth_version' not in fields
                            ):
                                fields.append('auth_version')
                        if fields is not None:
                            kwargs['update_fields'] = fields

                        super(CustomUser, self).save(*args, **kwargs)

                        if security_change:
                            from . import email_otp
                            reason = (
                                'email_change' if email_changed
                                else 'deactivated'
                            )
                            email_otp.invalidate_pending_challenges(
                                self, reason,
                            )
        except IntegrityError as exc:
            # Concurrent edits can pass the check above and then hit the
            # case-insensitive unique database constraint. Report that race
            # with the same friendly validation message.
            if 'unique_customuser_email_ci' in str(exc):
                raise _duplicate_email_error()
            raise

    def delete(self, *args, **kwargs):
        # Permanent deletion is disabled: user accounts are soft-deactivated
        # instead (is_active=False, deactivated_at set), so historical records
        # (orders, finance records, reports) keep their references intact.
        # Bulk ``QuerySet.delete()`` is blocked by the ``pre_delete`` signal.
        if self._removes_last_admin():
            raise ValidationError(LAST_ADMIN_ERROR)
        self.deactivate()
        return 0, {}  # nothing was removed from the database

    class Meta:
        verbose_name = 'User'
        verbose_name_plural = 'Users'
        constraints = [
            models.UniqueConstraint(
                Lower('email'),
                condition=~Q(email=''),
                name='unique_customuser_email_ci',
            ),
        ]


SOFT_DELETE_ERROR = (
    'User accounts cannot be deleted from the database. '
    'Deactivate them instead.'
)


@receiver(pre_delete, sender=CustomUser)
def _block_hard_delete(sender, instance, **kwargs):
    """Block *any* hard delete of a user, including bulk ``QuerySet.delete()``
    (which bypasses ``CustomUser.delete()``). Soft-deactivation -- via
    ``deactivate()`` or ``CustomUser.delete()`` -- is the only way to remove
    access, preserving every historical reference to the account.

    CAUTION: raising inside ``transaction.atomic()`` marks the connection for
    rollback; callers that catch the exception and keep querying must do so
    inside a savepoint (see the tests).
    """
    raise ValidationError(SOFT_DELETE_ERROR)


class FailedLoginAttempt(models.Model):
    """Tracks failed login attempts to protect against brute-force attacks.

    One row exists per tracked entity: the submitted ``username`` and/or the
    client ``ip`` address. Both are counted independently so that both
    "many passwords for one account" and "many accounts from one machine"
    attacks hit a lockout. Rows are written for usernames that do not exist
    too, so the lockout behaviour never reveals whether an account exists.
    """

    SCOPE_USERNAME = 'username'
    SCOPE_IP = 'ip'
    SCOPE_CHOICES = [
        (SCOPE_USERNAME, 'Username'),
        (SCOPE_IP, 'IP address'),
    ]

    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    # Normalized username (lowercased, stripped) or IP string. Plaintext on
    # purpose: this is an internal audit table, and keeping it debuggable
    # outweighs the negligible privacy cost of a failed-attempt log.
    value = models.CharField(max_length=255)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = 'Failed login attempt'
        verbose_name_plural = 'Failed login attempts'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_failed_login_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.get_scope_display()}: {self.value} ({self.attempts})'


class PasswordResetAttempt(models.Model):
    """Throttle counters for password-reset requests (Phase 5C).

    One row per tracked entity: a keyed one-way hash of the requested
    email address (HMAC-SHA256 over the casefolded address with the
    deployment ``SECRET_KEY`` — the raw address is never stored) and/or
    the client IP address. Both counters are independent so that repeated
    requests for one account and wide sweeps across many addresses from
    one machine are each throttled.

    Deliberately separate from ``FailedLoginAttempt``: the login limiter
    stores raw usernames/IPs and its success path *deletes* counters —
    reusing it would both expose reset-target identifiers and let any
    successful login erase reset throttling.
    """

    SCOPE_EMAIL = 'email'
    SCOPE_IP = 'ip'
    SCOPE_CHOICES = [
        (SCOPE_EMAIL, 'Email (keyed hash)'),
        (SCOPE_IP, 'IP address'),
    ]

    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    # SCOPE_EMAIL: 64-char HMAC-SHA256 hex digest of the normalized email.
    # SCOPE_IP: the client IP string (as in FailedLoginAttempt — an IP is
    # not personal data in the same sense as an email address, and the
    # login limiter already stores it plaintext by documented decision).
    value = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField()

    class Meta:
        verbose_name = 'Password reset attempt'
        verbose_name_plural = 'Password reset attempts'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_password_reset_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.get_scope_display()}: {self.value[:12]}… ({self.attempts})'


class RegistrationAttempt(models.Model):
    """Throttle counters for public customer registration (Phase 1).

    Counters are stored in the database so every Gunicorn worker sees the
    same values. Email keys are HMAC-SHA256 digests and never store the raw
    address; IP keys store the resolved client IP string.
    """

    SCOPE_EMAIL = 'email'
    SCOPE_IP = 'ip'
    SCOPE_CHOICES = [
        (SCOPE_EMAIL, 'Email (keyed hash)'),
        (SCOPE_IP, 'IP address'),
    ]

    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    value = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField()

    class Meta:
        verbose_name = 'Registration attempt'
        verbose_name_plural = 'Registration attempts'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_registration_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.get_scope_display()}: {self.value[:12]}… ({self.attempts})'


class EmailChangeAttempt(models.Model):
    """Throttle counters for email-change requests (Phase 6 Step 4).

    One row per tracked entity: the numeric PK of the requesting user (as a
    string — scope 'user') and optionally the client IP (scope 'ip').  Both
    counters are independent.  The user counter binds to the account requesting
    the change so the target email address is never stored.

    Throttled requests are not counted: a stale counter expires on its own.
    """
    SCOPE_USER = 'user'
    SCOPE_IP = 'ip'
    SCOPE_CHOICES = [
        (SCOPE_USER, 'User'),
        (SCOPE_IP, 'IP address'),
    ]
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    value = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField()

    class Meta:
        verbose_name = 'Email change attempt'
        verbose_name_plural = 'Email change attempts'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_email_change_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.get_scope_display()}: {self.value[:12]}… ({self.attempts})'


class StaffMFADevice(models.Model):
    """A staff member's confirmed TOTP authenticator (Phase 5D).

    The shared TOTP secret is **never** stored in plaintext: it is a Fernet
    token produced with a key derived from ``MFA_ENCRYPTION_KEY`` (or, when
    that is unset, HKDF from ``SECRET_KEY``). A row only exists once the
    member has proved possession of the secret by entering a valid code, so
    there is no "half-enabled" state.

    ``last_used_timestep`` stores the most recently accepted TOTP time step
    so the same 6-digit code (or an earlier one) can never be replayed, even
    if it is presented inside the normal ±1 step clock-drift window.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='mfa_device',
    )
    secret_encrypted = models.TextField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_used_timestep = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Staff MFA device'
        verbose_name_plural = 'Staff MFA devices'

    def __str__(self):
        state = 'confirmed' if self.confirmed_at else 'pending'
        return f'{self.user_id} ({state})'


class MFARecoveryCode(models.Model):
    """One single-use MFA recovery code, stored only as a password hash.

    Plaintext codes are shown to the member exactly once, at generation
    time. Verification uses Django's password hasher, so a database leak
    does not expose usable recovery codes.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='mfa_recovery_codes',
    )
    code_hash = models.CharField(max_length=128)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'MFA recovery code'
        verbose_name_plural = 'MFA recovery codes'

    def __str__(self):
        return f'{self.user_id} ({"used" if self.used_at else "unused"})'


class EmailOTPChallenge(models.Model):
    """One pending email OTP challenge (never stores the plaintext OTP)."""

    PURPOSE_LOGIN = 'login'
    PURPOSE_ADMIN = 'admin'
    PURPOSE_REGISTRATION = 'registration'
    PURPOSE_EMAIL_CHANGE = 'email_change'
    PURPOSE_CHOICES = [
        (PURPOSE_LOGIN, 'Login'),
        (PURPOSE_ADMIN, 'Django Admin login'),
        (PURPOSE_REGISTRATION, 'Customer registration'),
        (PURPOSE_EMAIL_CHANGE, 'Email change'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_SENDING = 'sending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENDING, 'Sending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='email_otp_challenges',
    )
    challenge_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    purpose = models.CharField(max_length=32, choices=PURPOSE_CHOICES)
    # All binding values are keyed HMAC-SHA256 hex digests. The raw session
    # token, recipient email, and OTP are never stored in this table.
    session_binding_hash = models.CharField(max_length=64)
    otp_hmac_hash = models.CharField(max_length=64)
    hash_format_version = models.PositiveSmallIntegerField(default=1)
    recipient_binding_hash = models.CharField(max_length=64)
    account_binding_hash = models.CharField(max_length=64)
    auth_version = models.PositiveIntegerField()
    attempt_count = models.PositiveIntegerField(default=0)
    resend_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    invalidated_at = models.DateTimeField(null=True, blank=True)
    invalidation_reason = models.CharField(max_length=64, blank=True, default='')
    delivery_status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING,
    )
    delivery_error_code = models.CharField(max_length=64, blank=True, default='')
    provider_message_id = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Email OTP challenge'
        verbose_name_plural = 'Email OTP challenges'
        indexes = [
            models.Index(fields=['user', 'purpose', 'created_at']),
            models.Index(fields=['expires_at']),
        ]

    def __str__(self):
        return f'{self.challenge_id} ({self.purpose})'


class EmailOTPThrottle(models.Model):
    """Persistent per-account and per-IP counters for email OTP."""

    SCOPE_SEND_USER = 'send_user'
    SCOPE_SEND_IP = 'send_ip'
    SCOPE_RESEND_USER = 'resend_user'
    SCOPE_RESEND_IP = 'resend_ip'
    SCOPE_VERIFY_USER = 'verify_user'
    SCOPE_VERIFY_IP = 'verify_ip'
    SCOPE_CHOICES = [
        (SCOPE_SEND_USER, 'Send (account)'),
        (SCOPE_SEND_IP, 'Send (IP address)'),
        (SCOPE_RESEND_USER, 'Resend (account)'),
        (SCOPE_RESEND_IP, 'Resend (IP address)'),
        (SCOPE_VERIFY_USER, 'Failed verification (account)'),
        (SCOPE_VERIFY_IP, 'Failed verification (IP address)'),
    ]

    scope = models.CharField(max_length=20, choices=SCOPE_CHOICES)
    value = models.CharField(max_length=64)
    attempt_count = models.PositiveIntegerField(default=0)
    window_start = models.DateTimeField(default=timezone.now)
    last_attempt_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Email OTP throttle'
        verbose_name_plural = 'Email OTP throttles'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_email_otp_throttle_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.scope}: {self.value[:12]}… ({self.attempt_count})'


class MFAVerificationAttempt(models.Model):
    """Throttle counters for failed MFA code / recovery-code attempts.

    Deliberately separate from ``FailedLoginAttempt`` (Phase 5B) so a burst
    of bad TOTP codes can never lock the password-login counters, and a
    successful password login can never clear MFA brute-force protection.
    Mirrors the per-user / per-IP sliding-window pattern of the login and
    password-reset limiters.
    """

    SCOPE_USER = 'user'
    SCOPE_IP = 'ip'
    SCOPE_CHOICES = [
        (SCOPE_USER, 'User'),
        (SCOPE_IP, 'IP address'),
    ]

    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    # SCOPE_USER: the numeric primary key as a string (never a username or
    # email). SCOPE_IP: the direct peer address, as in FailedLoginAttempt.
    value = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField()

    class Meta:
        verbose_name = 'MFA verification attempt'
        verbose_name_plural = 'MFA verification attempts'
        constraints = [
            models.UniqueConstraint(
                fields=['scope', 'value'],
                name='unique_mfa_verification_scope_value',
            ),
        ]

    def __str__(self):
        return f'{self.get_scope_display()}: {self.value} ({self.attempts})'
