"""
Management command: create_superuser_env

Creates an administrator-role superuser from environment variables if one
doesn't already exist. Safe to run on every deploy — skips when the required
variables are missing or the username is already present, and never resets an
existing password.

Required env vars (when creating a new superuser):
  DJANGO_SUPERUSER_USERNAME
  DJANGO_SUPERUSER_PASSWORD
  DJANGO_SUPERUSER_EMAIL

The email address is required because every account signs in with a code sent
to its registered email. It is validated for syntax before creation. Existing
username skip behavior is unchanged and never repairs or updates an existing
account. Full email addresses are never printed.

The password is validated with Django's configured AUTH_PASSWORD_VALIDATORS
before the account is created. The password is never printed.
"""
import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email

from apps.accounts.models import EMAIL_DUPLICATE_MESSAGE, normalize_email


class Command(BaseCommand):
    help = 'Create an administrator-role superuser from environment variables (idempotent).'

    def handle(self, *args, **options):
        User = get_user_model()

        username = (os.environ.get('DJANGO_SUPERUSER_USERNAME') or '').strip()
        email = normalize_email(os.environ.get('DJANGO_SUPERUSER_EMAIL'))
        password = os.environ.get('DJANGO_SUPERUSER_PASSWORD') or ''

        if not username or not password:
            self.stdout.write(
                'DJANGO_SUPERUSER_USERNAME or DJANGO_SUPERUSER_PASSWORD '
                'not set — skipping superuser creation.'
            )
            return

        if User.objects.filter(username=username).exists():
            self.stdout.write(
                f'Superuser "{username}" already exists — skipping. '
                'The existing password was not changed.'
            )
            return

        # Email is mandatory for new accounts because sign-in uses email OTP.
        if not email:
            raise CommandError(
                'Refusing to create the superuser: DJANGO_SUPERUSER_EMAIL '
                'is required when creating a new superuser.'
            )
        try:
            validate_email(email)
        except ValidationError:
            raise CommandError(
                'Refusing to create the superuser: '
                'DJANGO_SUPERUSER_EMAIL is not a valid email address.'
            )

        # Validate against the project's configured policy (length, common
        # passwords, numeric-only, similarity to the username/email). The
        # candidate user is unsaved; it exists only to give the similarity
        # validator the attributes it needs.
        if User.objects.filter(email__iexact=email).exists():
            raise CommandError(
                f'Refusing to create the superuser: {EMAIL_DUPLICATE_MESSAGE}'
            )

        candidate = User(username=username, email=email)
        try:
            validate_password(password, user=candidate)
        except ValidationError as exc:
            raise CommandError(
                'Refusing to create the superuser: the supplied password does '
                'not meet the configured password policy. ' + ' '.join(exc.messages)
            )

        User.objects.create_superuser(
            username=username,
            email=email,
            password=password,
            role='admin',
        )
        self.stdout.write(self.style.SUCCESS(
            f'Superuser "{username}" created with the administrator role.'
        ))
