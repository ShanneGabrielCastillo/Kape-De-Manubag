"""Tests for the test-only Email OTP authentication helpers."""
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import Client, TestCase

from apps.accounts import email_otp
from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import (
    DEFAULT_PASSWORD,
    establish_otp_proof,
    login_with_email_otp,
    make_user,
)


class TestUserFactoryTests(TestCase):
    def test_make_user_uses_unique_valid_emails(self):
        first = make_user()
        second = make_user()
        self.assertNotEqual(first.email, second.email)
        self.assertIn('@', first.email)
        self.assertIn('@', second.email)

    def test_make_user_preserves_explicit_email(self):
        user = make_user(email='named@example.com')
        self.assertEqual(user.email, 'named@example.com')

    def test_make_user_does_not_replace_blank_email(self):
        with self.assertRaises(ValidationError):
            make_user(email='')

    def test_make_user_uses_default_test_password(self):
        user = make_user()
        self.assertTrue(user.check_password(DEFAULT_PASSWORD))


class LoginWithEmailOTPHelperTests(TestCase):
    def test_helper_exercises_real_otp_flow_and_sets_valid_proof(self):
        user = make_user()
        client = Client()
        response = login_with_email_otp(client, user, password=DEFAULT_PASSWORD)
        self.assertEqual(response.status_code, 302)
        session = client.session
        self.assertEqual(session['_auth_user_id'], str(user.pk))
        self.assertIn('_auth_user_backend', session)
        self.assertIn('_auth_user_hash', session)
        proof = session[email_otp.SESSION_PROOF]
        self.assertEqual(proof['uid'], user.pk)
        self.assertEqual(proof['auth_version'], user.auth_version)
        self.assertEqual(proof['method'], email_otp.PROOF_METHOD)
        self.assertIsInstance(proof['at'], int)
        request = SimpleNamespace(user=user, session=session)
        self.assertTrue(email_otp.validate_session_proof(request, user))
        self.assertEqual(
            client.get('/accounts/profile/').status_code, 200,
        )

    def test_helper_rejects_bad_password_without_authenticating(self):
        user = make_user()
        client = Client()
        with self.assertRaises(AssertionError):
            login_with_email_otp(client, user, password='wrong-password')
        self.assertNotIn('_auth_user_id', client.session)

    def test_login_without_otp_does_not_authenticate(self):
        user = make_user()
        client = Client()
        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_test_1',
        ):
            response = client.post('/accounts/login/', {
                'username': user.get_username(),
                'password': DEFAULT_PASSWORD,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        self.assertNotIn('_auth_user_id', client.session)


class EstablishOTPProofHelperTests(TestCase):
    def test_helper_sets_production_proof_structure_and_fields(self):
        user = make_user()
        client = Client()
        establish_otp_proof(client, user)
        session = client.session
        self.assertEqual(session['_auth_user_id'], str(user.pk))
        self.assertIn('_auth_user_backend', session)
        self.assertIn('_auth_user_hash', session)
        proof = session[email_otp.SESSION_PROOF]
        self.assertEqual(set(proof), {'uid', 'at', 'auth_version', 'method'})
        self.assertEqual(proof['uid'], user.pk)
        self.assertEqual(proof['auth_version'], user.auth_version)
        self.assertEqual(proof['method'], 'email_otp')
        self.assertIsInstance(proof['at'], int)
        self.assertEqual(
            client.get('/accounts/profile/').status_code, 200,
        )

    def test_helper_can_represent_an_inactive_user_for_denial_tests(self):
        user = make_user()
        user.deactivate()
        client = Client()
        establish_otp_proof(client, user)
        response = client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('_auth_user_id', client.session)

    def test_proof_made_by_helper_is_rejected_after_auth_version_change(self):
        user = make_user()
        client = Client()
        establish_otp_proof(client, user)
        CustomUser.objects.filter(pk=user.pk).update(
            auth_version=user.auth_version + 1,
        )
        response = client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('_auth_user_id', client.session)
