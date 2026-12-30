"""Admin/direct-model email-change and deactivation invalidation tests."""
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import CustomUser, EmailOTPChallenge
from apps.accounts.otp_test_support import (
    DEFAULT_PASSWORD,
    establish_otp_proof,
    make_user,
)


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
    EMAIL_OTP_SEND_MAX_PER_ACCOUNT=100,
    EMAIL_OTP_SEND_MAX_PER_IP=100,
)
class AdminInvalidationTests(TestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_test_1',
        )
        self.send_mock = patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = CustomUser.objects.create_superuser(
            username='root_admin',
            email='root_admin@example.com',
            password=DEFAULT_PASSWORD,
            role='admin',
        )
        self.target = make_user(
            'target_customer', role='customer', password=DEFAULT_PASSWORD,
        )
        self.admin_client = Client()
        establish_otp_proof(self.admin_client, self.admin)

    def _change_url(self, user):
        return reverse('admin:accounts_customuser_change', args=[user.pk])

    def _form_data(self, user, **overrides):
        data = {
            'username': user.username,
            'first_name': '',
            'last_name': '',
            'email': user.email,
            'is_active': 'on',
            'role': user.role,
            'is_staff': 'on' if user.is_staff else '',
            'is_superuser': 'on' if user.is_superuser else '',
            'phone': '',
            'profile_image': '',
            'date_joined_0': user.date_joined.strftime('%Y-%m-%d'),
            'date_joined_1': user.date_joined.strftime('%H:%M:%S'),
            'groups': [],
            'user_permissions': [],
        }
        data.update(overrides)
        return data

    def _pending_login_challenge(self, user):
        client = Client()
        response = client.post('/accounts/login/', {
            'username': user.username,
            'password': DEFAULT_PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        challenge = EmailOTPChallenge.objects.filter(
            user=user,
            purpose='login',
            consumed_at__isnull=True,
        ).latest('created_at')
        return client, challenge

    def _target_session(self):
        client = Client()
        establish_otp_proof(client, self.target)
        self.assertEqual(
            client.get('/accounts/profile/').status_code, 200,
        )
        return client

    def test_admin_email_change_bumps_version_once_invalidates_session_and_challenge(self):
        old_version = self.target.auth_version
        target_client = self._target_session()
        pending_client, challenge = self._pending_login_challenge(self.target)
        response = self.admin_client.post(
            self._change_url(self.target),
            self._form_data(self.target, email='Changed@Example.com'),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, 'Changed@example.com')
        self.assertEqual(self.target.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'email_change')
        self.assertEqual(
            target_client.get('/accounts/profile/').status_code, 302,
        )
        self.assertNotIn('_auth_user_id', target_client.session)
        # The pending login session is still unauthenticated and cannot verify.
        response = pending_client.post(
            '/accounts/email-otp/verify/', {'otp': '123456'},
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('_auth_user_id', pending_client.session)

    def test_admin_email_change_enforces_case_insensitive_uniqueness(self):
        other = make_user('other_customer')
        old_version = self.target.auth_version
        old_email = self.target.email
        response = self.admin_client.post(
            self._change_url(self.target),
            self._form_data(self.target, email=other.email.upper()),
        )
        self.assertEqual(response.status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, old_email)
        self.assertEqual(self.target.auth_version, old_version)

    def test_admin_email_change_normalizes_and_validates_email(self):
        old_version = self.target.auth_version
        old_email = self.target.email
        response = self.admin_client.post(
            self._change_url(self.target),
            self._form_data(self.target, email='not-an-email'),
        )
        self.assertEqual(response.status_code, 200)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, old_email)
        self.assertEqual(self.target.auth_version, old_version)

    def test_admin_deactivation_sets_timestamp_bumps_once_and_invalidates(self):
        old_version = self.target.auth_version
        target_client = self._target_session()
        pending_client, challenge = self._pending_login_challenge(self.target)
        data = self._form_data(self.target)
        data.pop('is_active')
        response = self.admin_client.post(
            self._change_url(self.target), data,
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertIsNotNone(self.target.deactivated_at)
        self.assertEqual(self.target.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'deactivated')
        self.assertEqual(
            target_client.get('/accounts/profile/').status_code, 302,
        )
        self.assertNotIn('_auth_user_id', target_client.session)

    def test_admin_reactivation_does_not_restore_session_or_challenge(self):
        old_version = self.target.auth_version
        target_client = self._target_session()
        pending_client, challenge = self._pending_login_challenge(self.target)
        data = self._form_data(self.target)
        data.pop('is_active')
        self.assertEqual(
            self.admin_client.post(
                self._change_url(self.target), data,
            ).status_code,
            302,
        )
        self.target.refresh_from_db()
        deactivated_version = self.target.auth_version
        self.assertEqual(deactivated_version, old_version + 1)
        challenge.refresh_from_db()
        invalidated_at = challenge.invalidated_at
        self.assertIsNotNone(invalidated_at)

        response = self.admin_client.post(
            self._change_url(self.target), self._form_data(self.target),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)
        self.assertIsNone(self.target.deactivated_at)
        # Reactivation must not bump auth_version again.
        self.assertEqual(self.target.auth_version, deactivated_version)
        challenge.refresh_from_db()
        self.assertEqual(challenge.invalidated_at, invalidated_at)
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(
            target_client.get('/accounts/profile/').status_code, 302,
        )
        self.assertNotIn('_auth_user_id', target_client.session)
        self.assertNotIn('_auth_user_id', pending_client.session)

    def test_unchanged_admin_save_does_not_bump_or_invalidate(self):
        old_version = self.target.auth_version
        pending_client, challenge = self._pending_login_challenge(self.target)
        response = self.admin_client.post(
            self._change_url(self.target), self._form_data(self.target),
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.auth_version, old_version)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.invalidated_at)

    def test_direct_model_email_change_and_deactivation_invalidate_once(self):
        old_version = self.target.auth_version
        target_client = self._target_session()
        _pending_client, challenge = self._pending_login_challenge(self.target)
        self.target.email = 'Direct@Example.com'
        self.target.save(update_fields=['email'])
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, 'Direct@Example.com')
        self.assertEqual(self.target.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertEqual(challenge.invalidation_reason, 'email_change')
        self.assertEqual(
            target_client.get('/accounts/profile/').status_code, 302,
        )

        version_before_deactivate = self.target.auth_version
        self.target.deactivate()
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertIsNotNone(self.target.deactivated_at)
        self.assertEqual(
            self.target.auth_version, version_before_deactivate + 1,
        )
        # Calling deactivate() again is a no-op for version/challenge state.
        self.target.deactivate()
        self.target.refresh_from_db()
        self.assertEqual(
            self.target.auth_version, version_before_deactivate + 1,
        )
