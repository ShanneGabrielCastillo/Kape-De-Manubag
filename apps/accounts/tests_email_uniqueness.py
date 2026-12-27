"""Tests for globally unique, case-insensitive user email addresses."""
from io import StringIO
from unittest import mock

from django.contrib.auth.forms import UserChangeForm
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.accounts.forms import ProfileUpdateForm, StaffCreateForm
from apps.accounts.models import CustomUser, EMAIL_DUPLICATE_MESSAGE
from apps.accounts.otp_test_support import (
    establish_otp_proof, login_with_email_otp,
)

PASSWORD = 'StrongPass!234'


class EmailUniquenessTests(TestCase):
    def _user(self, username='user1', email='', **extra):
        return CustomUser.objects.create_user(
            username=username, email=email, password=PASSWORD, **extra
        )

    # 1. New email succeeds.
    def test_create_with_new_email_succeeds(self):
        user = self._user(email='new@example.com')
        self.assertEqual(user.email, 'new@example.com')

    # 2. Same email fails.
    def test_duplicate_email_fails(self):
        self._user('first', 'shanne@gmail.com')
        with self.assertRaises(ValidationError) as ctx:
            self._user('second', 'shanne@gmail.com')
        self.assertIn(EMAIL_DUPLICATE_MESSAGE, ctx.exception.messages)

    # 3. Different roles cannot share an email.
    def test_different_roles_cannot_share_email(self):
        self._user('admin1', 'shared@example.com', role='admin')
        for username, role in [
            ('cashier1', 'cashier'),
            ('kitchen1', 'kitchen_staff'),
            ('customer1', 'customer'),
        ]:
            with self.assertRaises(ValidationError):
                self._user(username, 'shared@example.com', role=role)

    # 4. Case-insensitive comparison.
    def test_case_insensitive_duplicate(self):
        self._user('first', 'shanne@gmail.com')
        for email in ('SHANNE@GMAIL.COM', 'Shanne@Gmail.com'):
            with self.assertRaises(ValidationError):
                self._user('other_' + email[:3], email)
        self.assertEqual(CustomUser.objects.count(), 1)

    # 5. Leading/trailing whitespace is normalized and cannot bypass validation.
    def test_whitespace_trimmed_and_duplicate_rejected(self):
        user = self._user('first', '  shanne@gmail.com  ')
        self.assertEqual(user.email, 'shanne@gmail.com')
        with self.assertRaises(ValidationError):
            self._user('second', ' shanne@gmail.com ')

    # 6. Inactive accounts reserve their email.
    def test_inactive_account_reserves_email(self):
        self._user('inactive', 'inactive@example.com', is_active=False)
        with self.assertRaises(ValidationError):
            self._user('newer', 'INACTIVE@example.com')

    # 7. Deactivated accounts reserve their email.
    def test_deactivated_account_reserves_email(self):
        user = self._user('deactivated', 'gone@example.com')
        user.deactivate()
        with self.assertRaises(ValidationError):
            self._user('newer', 'gone@example.com')

    # 8a. Staff creation view path.
    def test_staff_create_view_rejects_duplicate(self):
        admin = self._user('admin', 'admin@example.com', role='admin',
                           is_staff=True, is_superuser=True)
        self._user('existing', 'taken@example.com', role='cashier')
        establish_otp_proof(self.client, admin)
        response = self.client.post('/accounts/staff/create/', {
            'username': 'newstaff',
            'first_name': 'New',
            'last_name': 'Staff',
            'email': ' TAKEN@example.com ',
            'role': 'cashier',
            'password1': PASSWORD,
            'password2': PASSWORD,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(EMAIL_DUPLICATE_MESSAGE, response.context['form'].errors['email'])
        self.assertFalse(CustomUser.objects.filter(username='newstaff').exists())
        # Other valid inputs are preserved for re-display.
        self.assertEqual(response.context['form'].data['first_name'], 'New')

    def test_staff_create_view_accepts_new_email(self):
        admin = self._user('admin', 'admin@example.com', role='admin',
                           is_staff=True, is_superuser=True)
        establish_otp_proof(self.client, admin)
        response = self.client.post('/accounts/staff/create/', {
            'username': 'newstaff',
            'first_name': 'New',
            'last_name': 'Staff',
            'email': ' fresh@example.com ',
            'role': 'cashier',
            'password1': PASSWORD,
            'password2': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        created = CustomUser.objects.get(username='newstaff')
        self.assertEqual(created.email, 'fresh@example.com')

    # 8b. Profile update path.
    def test_profile_update_form_does_not_include_email_field(self):
        """Email is no longer part of ProfileUpdateForm — it has its own flow."""
        user = self._user('noemail', 'noemail@example.com')
        form = ProfileUpdateForm(
            data={'first_name': 'No', 'last_name': 'Email', 'phone': ''},
            instance=user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn('email', form.fields)

    def test_profile_update_cannot_change_email_via_profile_form(self):
        """Submitting email through ProfileUpdateForm does not change it."""
        user = self._user('noemail2', 'original@example.com')
        form = ProfileUpdateForm(
            data={
                'first_name': 'No', 'last_name': 'Email', 'phone': '',
                'email': 'hacked@example.com',   # injected — should be ignored
            },
            instance=user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.email, 'original@example.com')

    # 8c. Admin change form uses model validation.
    def test_admin_user_form_rejects_duplicate(self):
        self._user('first', 'first@example.com')
        user = self._user('second', 'second@example.com')
        form = UserChangeForm(
            data={
                'username': 'second',
                'email': 'first@example.com',
                'first_name': '', 'last_name': '', 'is_active': 'on',
                'role': 'customer',
                'date_joined_0': '2025-01-01', 'date_joined_1': '00:00:00',
            },
            instance=user,
        )
        self.assertFalse(form.is_valid())
        self.assertIn(EMAIL_DUPLICATE_MESSAGE, form.errors['email'])

    # 8d. Management command path.
    def test_create_superuser_env_rejects_duplicate_email(self):
        self._user('existing', 'taken@example.com')
        # The command reads its inputs from the environment; set and restore.
        import os
        old = {k: os.environ.get(k) for k in (
            'DJANGO_SUPERUSER_USERNAME', 'DJANGO_SUPERUSER_PASSWORD',
            'DJANGO_SUPERUSER_EMAIL',
        )}
        os.environ.update({
            'DJANGO_SUPERUSER_USERNAME': 'newadmin',
            'DJANGO_SUPERUSER_PASSWORD': PASSWORD,
            'DJANGO_SUPERUSER_EMAIL': ' TAKEN@example.com ',
        })
        try:
            with self.assertRaises(CommandError):
                call_command('create_superuser_env', stdout=StringIO())
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertFalse(CustomUser.objects.filter(username='newadmin').exists())

    # 8e. ORM create_superuser path.
    def test_create_superuser_duplicate_email_rejected(self):
        self._user('existing', 'taken@example.com')
        with self.assertRaises(ValidationError):
            CustomUser.objects.create_superuser(
                username='root2', email='TAKEN@example.com', password=PASSWORD
            )

    # 9. Database constraint blocks bypasses of save().
    def test_database_constraint_blocks_duplicate(self):
        self._user('first', 'first@example.com')
        second = self._user('second', 'second@example.com')
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CustomUser.objects.filter(pk=second.pk).update(
                    email='FIRST@example.com'
                )

    def test_blank_emails_rejected_for_new_accounts(self):
        with self.assertRaises(ValidationError):
            self._user('blank1', '')
        with self.assertRaises(ValidationError):
            self._user('blank2', '   ')
        self.assertEqual(CustomUser.objects.count(), 0)

    # 10. Existing login still requires Email OTP.
    def test_login_still_works(self):
        user = self._user('loginuser', 'login@example.com')
        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_test_1',
        ):
            response = self.client.post('/accounts/login/', {
                'username': 'loginuser', 'password': PASSWORD,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        self.assertNotIn('_auth_user_id', self.client.session)
        response = login_with_email_otp(self.client, user, password=PASSWORD)
        self.assertEqual(response.status_code, 302)
        self.assertIn('_auth_user_id', self.client.session)
