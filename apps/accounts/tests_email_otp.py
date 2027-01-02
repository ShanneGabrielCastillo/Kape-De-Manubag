"""Focused tests for mandatory email OTP authentication (Phase 1)."""
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock

from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.db.models.query import QuerySet
from django.test import (
    Client, RequestFactory, TestCase, TransactionTestCase, override_settings,
)
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.contrib.auth.tokens import default_token_generator

from apps.accounts import auth_service, bruteforce, email_otp, mfa
from apps.accounts.email_otp import EmailOTPError
from apps.accounts.models import (
    CustomUser, EmailOTPChallenge, EmailOTPThrottle, FailedLoginAttempt,
    MFARecoveryCode, StaffMFADevice,
)
from apps.audit.models import AuditLog
from apps.orders.models import Cart, CartItem
from apps.menu.models import Product, Category

PASSWORD = 'kdm-email-otp-Test-123!'
LOGIN_URL = '/accounts/login/'
REGISTER_URL = '/accounts/register/'
VERIFY_URL = '/accounts/email-otp/verify/'
RESEND_URL = '/accounts/email-otp/resend/'
CANCEL_URL = '/accounts/email-otp/cancel/'
EMAIL_RE = re.compile(r'\b\d{6}\b')


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
    RESEND_TIMEOUT_SECONDS=15,
    EMAIL_OTP_SEND_MAX_PER_ACCOUNT=100,
    EMAIL_OTP_SEND_MAX_PER_IP=100,
    EMAIL_OTP_RESEND_MAX_PER_ACCOUNT=100,
    EMAIL_OTP_RESEND_MAX_PER_IP=100,
    EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=100,
    EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=100,
)
class EmailOTPBaseTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.sent = []
        patcher = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            side_effect=self._fake_send,
        )
        self.send_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_send(self, recipient, subject, text, **kwargs):
        self.sent.append({
            'recipient': recipient,
            'subject': subject,
            'text': text,
            'idempotency_key': kwargs.get('idempotency_key'),
            'timeout': kwargs.get('timeout'),
            'user_agent': kwargs.get('user_agent'),
        })
        return f're_test_{len(self.sent)}'

    def make_user(self, username='otp_user', role='customer', **kwargs):
        values = {
            'username': username,
            'email': f'{username}@example.com',
            'password': PASSWORD,
            'role': role,
        }
        values.update(kwargs)
        return CustomUser.objects.create_user(**values)

    def last_otp(self, index=-1):
        text = self.sent[index]['text']
        match = EMAIL_RE.search(text)
        self.assertIsNotNone(match, 'OTP email body must contain a six-digit code')
        return match.group(0)

    def start_login(self, username='otp_user', password=PASSWORD, **extra):
        return self.client.post(
            LOGIN_URL, {'username': username, 'password': password}, **extra,
        )

    def complete_login(self, username='otp_user', password=PASSWORD):
        response = self.start_login(username, password)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        otp = self.last_otp()
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302, response.content)
        self.assertIn(SESSION_KEY, self.client.session)
        return response, otp

    def challenge(self):
        return EmailOTPChallenge.objects.order_by('-created_at').first()


class ModelAndPolicyTests(EmailOTPBaseTestCase):
    def test_custom_user_requires_valid_email_on_create_and_change(self):
        with self.assertRaises(ValidationError):
            CustomUser.objects.create_user(
                username='no_email', password=PASSWORD, role='customer',
            )
        with self.assertRaises(ValidationError):
            CustomUser.objects.create_user(
                username='bad_email', email='not-an-email',
                password=PASSWORD, role='customer',
            )
        user = self.make_user('legacy_email')
        user.email = 'bad-again'
        with self.assertRaises(ValidationError):
            user.save()
        user.refresh_from_db()
        self.assertEqual(user.email, 'legacy_email@example.com')

    def test_email_whitespace_normalized(self):
        user = CustomUser.objects.create_user(
            username='spaced_email', email='  spaced@example.com  ',
            password=PASSWORD, role='customer',
        )
        self.assertEqual(user.email, 'spaced@example.com')

    def test_new_email_constraint_not_added_to_legacy_rows(self):
        user = self.make_user('legacy_unrelated')
        CustomUser.objects.filter(pk=user.pk).update(email='')
        user.refresh_from_db()
        # An unrelated update must not be blocked for a legacy empty email.
        user.first_name = 'Updated'
        user.save(update_fields=['first_name'])
        user.refresh_from_db()
        self.assertEqual(user.first_name, 'Updated')

    def test_auth_version_defaults_to_one(self):
        user = self.make_user('auth_version_default')
        self.assertEqual(user.auth_version, 1)


class EmailOTPServiceTests(EmailOTPBaseTestCase):
    def test_generation_is_six_digits_and_preserves_leading_zeros(self):
        self.assertEqual(len(email_otp.generate_otp()), 6)
        self.assertTrue(email_otp.generate_otp().isdigit())
        with mock.patch('apps.accounts.email_otp.secrets.randbelow', return_value=42):
            self.assertEqual(email_otp.generate_otp(), '000042')

    def test_hmac_binds_user_challenge_purpose_and_otp(self):
        user = self.make_user('hmac_user')
        cid = '12345678-1234-5678-1234-567812345678'
        h1 = email_otp.otp_hmac(user.pk, cid, 'login', '123456')
        h2 = email_otp.otp_hmac(user.pk, cid, 'login', '123456')
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, email_otp.otp_hmac(user.pk, cid, 'login', '123457'))
        self.assertNotEqual(h1, email_otp.otp_hmac(user.pk, cid, 'admin', '123456'))

    def test_otp_is_not_stored_plaintext_in_challenge_or_session(self):
        self.make_user('storage_user')
        fixed_otp = '836471'
        with mock.patch(
            'apps.accounts.email_otp.generate_otp', return_value=fixed_otp,
        ):
            response = self.start_login('storage_user')
        self.assertEqual(response.status_code, 302)
        otp = self.last_otp()
        self.assertEqual(otp, fixed_otp)
        challenge = self.challenge()
        pending = dict(self.client.session[email_otp.SESSION_PENDING])
        self.assertEqual(
            set(pending),
            {
                'challenge_id', 'binding', 'uid', 'purpose', 'next',
                'issued_at', 'extra',
            },
        )
        self.assertEqual(pending['purpose'], EmailOTPChallenge.PURPOSE_LOGIN)
        self.assertEqual(pending['extra'], {})
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertNotIn(email_otp.SESSION_PROOF, self.client.session)

        def contains_text(value, needle):
            if isinstance(value, str):
                return needle in value
            if isinstance(value, dict):
                return any(
                    contains_text(key, needle) or contains_text(item, needle)
                    for key, item in value.items()
                )
            if isinstance(value, (list, tuple, set)):
                return any(contains_text(item, needle) for item in value)
            return needle in str(value)

        challenge_fields = EmailOTPChallenge.objects.filter(
            pk=challenge.pk,
        ).values().get()
        for field_name, field_value in challenge_fields.items():
            self.assertFalse(
                contains_text(field_value, otp),
                f'Plaintext OTP found in challenge field {field_name}',
            )
        self.assertFalse(
            contains_text(pending, otp),
            'Plaintext OTP found in pending session data',
        )
        self.assertFalse(
            contains_text(dict(self.client.session), otp),
            'Plaintext OTP found in pending session store',
        )
        self.assertNotEqual(challenge.otp_hmac_hash, otp)
        self.assertRegex(challenge.otp_hmac_hash, r'^[0-9a-f]{64}$')
        self.assertEqual(challenge.delivery_status, EmailOTPChallenge.STATUS_SENT)
        self.assertTrue(challenge.provider_message_id.startswith('re_test_'))

        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertNotIn(email_otp.SESSION_PENDING, self.client.session)
        self.assertFalse(
            contains_text(dict(self.client.session), otp),
            'Plaintext OTP found in session after verification',
        )

    def test_wrong_code_increments_attempts_without_session(self):
        user = self.make_user('wrong_code')
        self.start_login('wrong_code')
        otp = self.last_otp()
        wrong = '000000' if otp != '000000' else '000001'
        response = self.client.post(VERIFY_URL, {'otp': wrong})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(SESSION_KEY, self.client.session)
        challenge = self.challenge()
        self.assertEqual(challenge.attempt_count, 1)
        self.assertIsNone(challenge.consumed_at)

    def test_expired_code_is_rejected_and_invalidated(self):
        self.make_user('expired_code')
        self.start_login('expired_code')
        otp = self.last_otp()
        EmailOTPChallenge.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(SESSION_KEY, self.client.session)
        challenge = self.challenge()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'expired')

    def test_resend_after_otp_expiry_works_within_pending_window(self):
        self.make_user('expired_resend')
        self.start_login('expired_resend')
        old_otp = self.last_otp()
        EmailOTPChallenge.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1),
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        response = self.client.post(VERIFY_URL, {'otp': old_otp})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        challenge = self.challenge()
        self.assertEqual(challenge.resend_count, 1)
        self.assertIsNone(challenge.invalidated_at)
        new_otp = self.last_otp()
        response = self.client.post(VERIFY_URL, {'otp': new_otp})
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_reused_code_cannot_authenticate_twice(self):
        user = self.make_user('reuse_code')
        response = self.start_login('reuse_code')
        self.assertEqual(response.status_code, 302)
        otp = self.last_otp()
        challenge = self.challenge()
        pending_data = dict(self.client.session[email_otp.SESSION_PENDING])
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)
        challenge.refresh_from_db()
        consumed_at = challenge.consumed_at
        self.assertIsNotNone(consumed_at)

        # Replay the original pending context in a fresh anonymous session.
        replay = Client()
        replay.raise_request_exception = False
        replay_session = replay.session
        replay_session[email_otp.SESSION_PENDING] = pending_data
        replay_session.save()
        replay_response = replay.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(replay_response.status_code, 400)
        self.assertNotIn(SESSION_KEY, replay.session)
        self.assertNotIn(email_otp.SESSION_PROOF, replay.session)

        challenge.refresh_from_db()
        self.assertEqual(challenge.consumed_at, consumed_at)
        self.assertIsNone(challenge.invalidated_at)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(
                user=user, consumed_at__isnull=False,
            ).count(),
            1,
        )
        authenticated_sessions = sum(
            1 for session in Session.objects.all()
            if session.get_decoded().get(SESSION_KEY) == str(user.pk)
        )
        self.assertEqual(authenticated_sessions, 1)
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 200)

    def test_verify_database_error_is_safe_and_rolls_back(self):
        self.make_user('db_verify_fail')
        self.start_login('db_verify_fail')
        otp = self.last_otp()
        challenge = self.challenge()
        old_hash = challenge.otp_hmac_hash
        original_update = QuerySet.update

        def fail_consumption(queryset, **kwargs):
            if (
                queryset.model is EmailOTPChallenge
                and 'consumed_at' in kwargs
            ):
                raise DatabaseError('simulated verification database failure')
            return original_update(queryset, **kwargs)

        with mock.patch.object(QuerySet, 'update', fail_consumption):
            with self.assertLogs(
                'apps.accounts.email_otp', level='ERROR',
            ) as logs:
                response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(any(otp in line for line in logs.output))
        self.assertFalse(any('simulated' in line for line in logs.output))
        self.assertFalse(otp in response.content.decode())
        self.assertNotIn(
            'simulated verification database failure',
            response.content.decode(),
        )
        challenge.refresh_from_db()
        self.assertIsNone(challenge.consumed_at)
        self.assertEqual(challenge.attempt_count, 0)
        self.assertEqual(challenge.otp_hmac_hash, old_hash)
        self.assertIsNone(challenge.invalidated_at)
        self.assertFalse(
            EmailOTPThrottle.objects.filter(
                scope__in=(
                    EmailOTPThrottle.SCOPE_VERIFY_USER,
                    EmailOTPThrottle.SCOPE_VERIFY_IP,
                ),
            ).exists()
        )
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_resend_database_error_is_safe_and_rolls_back(self):
        self.make_user('db_resend_fail')
        self.start_login('db_resend_fail')
        challenge = self.challenge()
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        challenge.refresh_from_db()
        old_hash = challenge.otp_hmac_hash
        old_last_sent = challenge.last_sent_at
        original_save = EmailOTPChallenge.save

        def fail_rotation(instance, *args, **kwargs):
            update_fields = kwargs.get('update_fields') or []
            if 'otp_hmac_hash' in update_fields:
                raise DatabaseError('simulated resend database failure')
            return original_save(instance, *args, **kwargs)

        with mock.patch.object(
            EmailOTPChallenge, 'save', fail_rotation,
        ), mock.patch(
            'apps.accounts.email_otp.generate_otp', return_value='654321',
        ), self.assertLogs(
            'apps.accounts.email_otp', level='ERROR',
        ) as logs:
            response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(any('654321' in line for line in logs.output))
        self.assertFalse(any('simulated' in line for line in logs.output))
        self.assertNotIn('654321', response.content.decode())
        self.assertNotIn(
            'simulated resend database failure', response.content.decode(),
        )
        challenge.refresh_from_db()
        self.assertEqual(challenge.resend_count, 0)
        self.assertEqual(challenge.otp_hmac_hash, old_hash)
        self.assertEqual(challenge.last_sent_at, old_last_sent)
        self.assertIsNone(challenge.invalidated_at)
        self.assertFalse(
            EmailOTPThrottle.objects.filter(
                scope__in=(
                    EmailOTPThrottle.SCOPE_RESEND_USER,
                    EmailOTPThrottle.SCOPE_RESEND_IP,
                ),
            ).exists()
        )

        # A later valid resend works after the transient transaction failure.
        response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.sent), 2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.resend_count, 1)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_attempt_limit_five_blocks_the_correct_code(self):
        self.make_user('attempt_limit')
        self.start_login('attempt_limit')
        otp = self.last_otp()
        wrong = '000000' if otp != '000000' else '000001'
        for _ in range(5):
            response = self.client.post(VERIFY_URL, {'otp': wrong})
            self.assertEqual(response.status_code, 400)
        challenge = self.challenge()
        self.assertEqual(challenge.attempt_count, 5)
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'attempt_limit')
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_resend_rotates_code_and_invalidates_previous(self):
        self.make_user('resend_user')
        self.start_login('resend_user')
        old_otp = self.last_otp()
        EmailOTPChallenge.objects.update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        new_otp = self.last_otp()
        challenge = self.challenge()
        self.assertEqual(challenge.resend_count, 1)
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0]['idempotency_key'], self.sent[1]['idempotency_key'])
        if old_otp != new_otp:
            response = self.client.post(VERIFY_URL, {'otp': old_otp})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(SESSION_KEY, self.client.session)
        response = self.client.post(VERIFY_URL, {'otp': new_otp})
        self.assertEqual(response.status_code, 302)

    def test_resend_keeps_attempts_cumulative(self):
        self.make_user('resend_attempts')
        self.start_login('resend_attempts')
        otp = self.last_otp()
        wrong = '000000' if otp != '000000' else '000001'
        self.client.post(VERIFY_URL, {'otp': wrong})
        EmailOTPChallenge.objects.update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        self.client.post(RESEND_URL)
        challenge = self.challenge()
        self.assertEqual(challenge.attempt_count, 1)
        self.assertEqual(challenge.resend_count, 1)

    def test_resend_cooldown_blocks_immediate_resend(self):
        self.make_user('cooldown_user')
        self.start_login('cooldown_user')
        response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.challenge().resend_count, 0)

    @override_settings(
        EMAIL_OTP_RESEND_MAX_PER_ACCOUNT=2,
        EMAIL_OTP_RESEND_MAX_PER_IP=100,
        EMAIL_OTP_SEND_MAX_PER_ACCOUNT=100,
        EMAIL_OTP_SEND_MAX_PER_IP=100,
    )
    def test_resend_hourly_limit(self):
        self.make_user('resend_limit')
        self.start_login('resend_limit')
        for _ in range(2):
            EmailOTPChallenge.objects.update(
                last_sent_at=timezone.now() - timedelta(seconds=61),
            )
            response = self.client.post(RESEND_URL)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.sent), 3)
        EmailOTPChallenge.objects.update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        self.client.post(RESEND_URL)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.challenge().resend_count, 2)

    @override_settings(
        EMAIL_OTP_SEND_MAX_PER_ACCOUNT=2,
        EMAIL_OTP_SEND_MAX_PER_IP=100,
    )
    def test_initial_send_account_hourly_limit(self):
        self.make_user('send_limit')
        self.assertEqual(self.start_login('send_limit').status_code, 302)
        self.assertEqual(self.start_login('send_limit').status_code, 302)
        self.assertEqual(len(self.sent), 2)
        response = self.start_login('send_limit')
        self.assertEqual(response.status_code, 429)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 2)

    def test_session_binding_tampering_is_rejected(self):
        self.make_user('binding_user')
        self.start_login('binding_user')
        otp = self.last_otp()
        session = self.client.session
        pending = dict(session['email_otp_pending'])
        pending['binding'] = 'tampered'
        session['email_otp_pending'] = pending
        session.save()
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertTrue(AuditLog.objects.filter(
            action='email_otp.auth_rejected',
        ).exists())

    def test_account_binding_change_invalidates_challenge(self):
        user = self.make_user('account_bind')
        self.start_login('account_bind')
        otp = self.last_otp()
        CustomUser.objects.filter(pk=user.pk).update(username='account_bind_changed')
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_recipient_binding_change_invalidates_challenge(self):
        user = self.make_user('recipient_bind')
        self.start_login('recipient_bind')
        otp = self.last_otp()
        CustomUser.objects.filter(pk=user.pk).update(email='other@example.com')
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_auth_version_binding_change_invalidates_challenge(self):
        user = self.make_user('version_bind')
        self.start_login('version_bind')
        otp = self.last_otp()
        CustomUser.objects.filter(pk=user.pk).update(
            auth_version=user.auth_version + 1,
        )
        response = self.client.post(VERIFY_URL, {'otp': otp})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_missing_and_invalid_email_block_challenge_creation(self):
        user = self.make_user('missing_email')
        CustomUser.objects.filter(pk=user.pk).update(email='')
        response = self.start_login('missing_email')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 0)
        CustomUser.objects.filter(pk=user.pk).update(email='not-an-email')
        response = self.start_login('missing_email')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.sent), 0)

    def test_delivery_failure_does_not_authenticate(self):
        self.make_user('delivery_fail')
        self.send_mock.side_effect = email_otp.EmailOTPError('provider_timeout')
        # The transport normally raises EmailTransportError; mimic that too.
        from kape_de_manubag import email_transport
        self.send_mock.side_effect = email_transport.EmailTransportError('provider_timeout')
        response = self.start_login('delivery_fail')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        challenge = self.challenge()
        self.assertEqual(challenge.delivery_status, EmailOTPChallenge.STATUS_FAILED)
        self.assertEqual(challenge.delivery_error_code, 'provider_timeout')
        self.assertNotIn('email_otp_pending', self.client.session)

    def test_resend_delivery_failure_invalidates_old_code(self):
        from kape_de_manubag import email_transport
        self.make_user('resend_fail')
        self.start_login('resend_fail')
        old_otp = self.last_otp()
        old_hash = self.challenge().otp_hmac_hash
        EmailOTPChallenge.objects.update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        self.send_mock.side_effect = email_transport.EmailTransportError('provider_rejected')
        response = self.client.post(RESEND_URL)
        self.assertEqual(response.status_code, 302)
        challenge = self.challenge()
        self.assertEqual(challenge.delivery_status, EmailOTPChallenge.STATUS_FAILED)
        self.assertNotEqual(challenge.otp_hmac_hash, old_hash)
        self.send_mock.side_effect = self._fake_send
        response = self.client.post(VERIFY_URL, {'otp': old_otp})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_no_otp_or_email_in_audit_or_logs(self):
        self.make_user('privacy_user')
        capture = []
        handler = logging.Handler()
        handler.emit = lambda record: capture.append(record.getMessage())
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            _, otp = self.complete_login('privacy_user')
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        blob = '\n'.join(capture)
        self.assertNotIn(otp, blob)
        self.assertNotIn('privacy_user@example.com', blob)
        audit_blob = ' '.join(
            f'{entry.detail} {entry.object_repr} {entry.object_type}'
            for entry in AuditLog.objects.all()
        )
        self.assertNotIn(otp, audit_blob)
        self.assertNotIn('privacy_user@example.com', audit_blob)
        self.assertTrue(AuditLog.objects.filter(action='email_otp.challenge_created').exists())
        self.assertTrue(AuditLog.objects.filter(action='email_otp.delivery_succeeded').exists())
        self.assertTrue(AuditLog.objects.filter(action='email_otp.verified').exists())


class LoginFlowTests(EmailOTPBaseTestCase):
    def test_customer_login_requires_otp_then_reaches_menu(self):
        self.make_user('customer_role', role='customer')
        response = self.start_login('customer_role')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        self.assertNotIn(SESSION_KEY, self.client.session)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertRedirects(response, reverse('menu:index'))
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(self.client.get(reverse('menu:index')).status_code, 200)

    def test_every_role_uses_email_otp(self):
        cases = [
            ('customer_x', 'customer', 'customer', False, '/'),
            ('cashier_x', 'cashier', 'cashier', False, '/dashboard/'),
            ('admin_x', 'admin', 'admin', False, '/dashboard/'),
            ('owner_x', 'admin', 'admin', True, '/dashboard/'),
            ('super_x', 'customer', 'customer', True, '/dashboard/'),
            ('kitchen_x', 'kitchen_staff', 'kitchen_staff', False, '/kitchen/'),
        ]
        for username, role, expected_role, is_super, target in cases:
            with self.subTest(username=username):
                self.client.logout()
                user = CustomUser.objects.create_user(
                    username=username, email=f'{username}@example.com',
                    password=PASSWORD, role=role, is_superuser=is_super,
                )
                self.assertEqual(user.role, expected_role)
                response = self.start_login(username)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, VERIFY_URL)
                self.assertNotIn(SESSION_KEY, self.client.session)
                response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, target)
                self.assertIn(SESSION_KEY, self.client.session)

    def test_incorrect_password_uses_existing_bruteforce(self):
        self.make_user('wrong_pw')
        response = self.start_login('wrong_pw', 'wrong')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 0)
        self.assertEqual(FailedLoginAttempt.objects.filter(
            scope='username', value='wrong_pw').get().attempts, 1)

    def test_safe_next_preserved_and_external_rejected(self):
        self.make_user('next_user', role='admin', is_staff=True)
        response = self.client.post(
            LOGIN_URL + '?next=/orders/pos/',
            {'username': 'next_user', 'password': PASSWORD},
        )
        self.assertEqual(response.url, VERIFY_URL)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/orders/pos/')
        self.client.logout()
        self.client.post(
            LOGIN_URL + '?next=https://evil.example/phish',
            {'username': 'next_user', 'password': PASSWORD},
        )
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.url, '/dashboard/')

    def test_login_clears_username_counter_after_otp(self):
        self.make_user('clear_counter')
        FailedLoginAttempt.objects.create(
            scope='username', value='clear_counter', attempts=2,
            last_attempt_at=timezone.now(),
        )
        self.complete_login('clear_counter')
        self.assertFalse(FailedLoginAttempt.objects.filter(
            scope='username', value='clear_counter').exists())

    def test_cancel_invalidates_challenge_and_returns_login(self):
        self.make_user('cancel_user')
        self.start_login('cancel_user')
        challenge = self.challenge()
        response = self.client.post(CANCEL_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, LOGIN_URL)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'cancelled')
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_resend_and_cancel_require_post_and_csrf(self):
        self.make_user('method_user')
        self.start_login('method_user')
        self.assertEqual(self.client.get(RESEND_URL).status_code, 405)
        self.assertEqual(self.client.get(CANCEL_URL).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        # Start a pending login first, then POST without CSRF token.
        csrf_client.post(LOGIN_URL, {'username': 'method_user', 'password': PASSWORD})
        self.assertEqual(csrf_client.post(RESEND_URL).status_code, 403)
        self.assertEqual(csrf_client.post(CANCEL_URL).status_code, 403)

    def test_guest_cart_is_preserved_after_otp_login(self):
        self.make_user('cart_user')
        session = self.client.session
        session.save()
        old_key = session.session_key
        category = Category.objects.create(name='Coffee')
        product = Product.objects.create(
            name='Cart Coffee', price='100.00', category=category,
        )
        old_cart = Cart.objects.create(session_key=old_key)
        CartItem.objects.create(
            cart=old_cart, product=product, size='none', quantity=2,
            unit_price='100.00',
        )
        self.start_login('cart_user')
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        new_key = self.client.session.session_key
        self.assertNotEqual(new_key, old_key)
        moved = Cart.objects.get(pk=old_cart.pk)
        self.assertEqual(moved.session_key, new_key)
        self.assertEqual(moved.cart_items.get().quantity, 2)


class RegistrationFlowTests(EmailOTPBaseTestCase):
    REGISTRATION = {
        'username': 'new_otp_customer',
        'first_name': 'New',
        'last_name': 'Customer',
        'email': 'new.otp@example.com',
        'password1': PASSWORD,
        'password2': PASSWORD,
    }

    def test_registration_creates_account_without_login_then_verifies(self):
        response = self.client.post(REGISTER_URL, self.REGISTRATION)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        user = CustomUser.objects.get(username='new_otp_customer')
        self.assertEqual(user.role, 'customer')
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]['recipient'], 'new.otp@example.com')
        response = self.client.post(
            VERIFY_URL, {'otp': self.last_otp()}, follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertContains(response, 'Welcome to Kape De Manubag')

    def test_registration_delivery_failure_keeps_account_and_does_not_login(self):
        from kape_de_manubag import email_transport
        self.send_mock.side_effect = email_transport.EmailTransportError(
            'provider_timeout',
        )
        response = self.client.post(REGISTER_URL, self.REGISTRATION)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(CustomUser.objects.filter(
            username='new_otp_customer',
            email='new.otp@example.com',
        ).exists())
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertContains(response, 'could not send')
        self.assertNotContains(response, 'provider_timeout')

    def test_registration_invalid_and_duplicate_email_still_blocked(self):
        self.make_user('existing_email', email='exists@example.com')
        bad = dict(self.REGISTRATION, username='bad_email_user', email='not-an-email')
        response = self.client.post(REGISTER_URL, bad)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 0)
        duplicate = dict(
            self.REGISTRATION, username='dupe_email_user',
            email='EXISTS@EXAMPLE.COM',
        )
        response = self.client.post(REGISTER_URL, duplicate)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.sent), 0)
        self.assertFalse(CustomUser.objects.filter(
            username='dupe_email_user').exists())

    def test_registration_preserves_guest_cart_after_otp(self):
        session = self.client.session
        session.save()
        old_key = session.session_key
        category = Category.objects.create(name='Bakery')
        product = Product.objects.create(
            name='Registration Pastry', price='50.00', category=category,
        )
        old_cart = Cart.objects.create(session_key=old_key)
        CartItem.objects.create(
            cart=old_cart, product=product, size='none', quantity=1,
            unit_price='50.00',
        )
        self.client.post(REGISTER_URL, self.REGISTRATION)
        self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        new_key = self.client.session.session_key
        old_cart.refresh_from_db()
        self.assertEqual(old_cart.session_key, new_key)


class AdminLoginFlowTests(EmailOTPBaseTestCase):
    def test_admin_login_requires_otp_for_superuser_even_customer_role(self):
        CustomUser.objects.create_superuser(
            username='admin_otp', email='admin_otp@example.com',
            password=PASSWORD, role='customer',
        )
        response = self.client.post('/admin/login/', {
            'username': 'admin_otp', 'password': PASSWORD,
            'next': reverse('admin:index'),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        self.assertNotIn(SESSION_KEY, self.client.session)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('admin:index'))
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(self.client.get('/admin/').status_code, 200)
        self.assertFalse(FailedLoginAttempt.objects.filter(
            scope='username', value='admin_otp').exists())

    def test_nonstaff_customer_cannot_start_admin_otp(self):
        self.make_user('not_staff', role='customer')
        response = self.client.post('/admin/login/', {
            'username': 'not_staff', 'password': PASSWORD,
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(len(self.sent), 0)

    def test_kitchen_staff_uses_email_otp_login(self):
        self.make_user('kitchen_otp', role='kitchen_staff')
        response = self.start_login('kitchen_otp')
        self.assertEqual(response.url, VERIFY_URL)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.url, reverse('kitchen:orders'))


def _session_request(client, user):
    request = RequestFactory().get('/')
    request.session = client.session
    return request


class SessionProofTests(EmailOTPBaseTestCase):
    def test_missing_proof_existing_session_rejected(self):
        user = self.make_user('proof_missing')
        self.client.force_login(user)
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertIn(LOGIN_URL, response.url)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_valid_proof_allows_authenticated_request(self):
        self.make_user('proof_valid')
        self.complete_login('proof_valid')
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 200)

    def test_bad_uid_proof_rejected(self):
        user = self.make_user('proof_uid')
        other = self.make_user('proof_uid_other')
        self.complete_login('proof_uid')
        session = self.client.session
        proof = dict(session['email_otp_proof'])
        proof['uid'] = other.pk
        session['email_otp_proof'] = proof
        session.save()
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_bad_auth_version_proof_rejected(self):
        user = self.make_user('proof_version')
        self.complete_login('proof_version')
        CustomUser.objects.filter(pk=user.pk).update(
            auth_version=user.auth_version + 1,
        )
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_malformed_and_expired_proofs_rejected(self):
        user = self.make_user('proof_malformed')
        self.complete_login('proof_malformed')
        session = self.client.session
        session['email_otp_proof'] = 'bad'
        session.save()
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 302)
        self.complete_login('proof_malformed')
        session = self.client.session
        proof = dict(session['email_otp_proof'])
        proof['at'] = 1
        session['email_otp_proof'] = proof
        session.save()
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 302)

    def test_polling_request_gets_json_401(self):
        self.make_user('poll_stale')
        self.client.force_login(CustomUser.objects.get(username='poll_stale'))
        response = self.client.get(
            reverse('dashboard:summary'),
            HTTP_X_KDM_POLL='1',
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Content-Type'].split(';')[0], 'application/json')
        self.assertEqual(response.json()['error'], 'auth_required')

    def test_idle_timeout_logs_out_email_otp_session(self):
        self.make_user('idle_user')
        self.complete_login('idle_user')
        session = self.client.session
        session['last_activity'] = 0
        session.save()
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertIn(LOGIN_URL, response.url)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_admin_stale_session_redirects_to_admin_login(self):
        user = CustomUser.objects.create_superuser(
            username='stale_admin', email='stale_admin@example.com',
            password=PASSWORD, role='admin',
        )
        self.client.force_login(user)
        response = self.client.get('/admin/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response.url)
        self.assertNotIn(SESSION_KEY, self.client.session)


class PasswordChangeAndResetTests(EmailOTPBaseTestCase):
    def test_password_change_keeps_current_session_invalidates_others(self):
        user = self.make_user('pw_change')
        self.complete_login('pw_change')
        other = Client()
        other.post(LOGIN_URL, {'username': 'pw_change', 'password': PASSWORD})
        other.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertIn(SESSION_KEY, other.session)
        # Create a pending challenge too.
        request = RequestFactory().post('/')
        request.session = other.session
        challenge = EmailOTPChallenge.objects.create(
            user=user, purpose='login',
            session_binding_hash='a' * 64, otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )
        response = self.client.post('/accounts/password/change/', {
            'current_password': PASSWORD,
            'new_password1': 'New-Otp-Pass!2026',
            'new_password2': 'New-Otp-Pass!2026',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 200)
        response = other.get('/accounts/profile/')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, other.session)
        user.refresh_from_db()
        self.assertEqual(user.auth_version, 2)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'password_change')

    def test_password_reset_invalidates_challenges_and_sessions(self):
        user = self.make_user('pw_reset_mail')
        self.complete_login('pw_reset_mail')
        other = Client()
        other.post(LOGIN_URL, {'username': 'pw_reset_mail', 'password': PASSWORD})
        other.post(VERIFY_URL, {'otp': self.last_otp()})
        pending = EmailOTPChallenge.objects.create(
            user=user, purpose='login',
            session_binding_hash='a' * 64, otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )
        response = self.client.post('/accounts/password/reset/', {
            'email': user.email,
        })
        self.assertEqual(response.status_code, 302)
        reset_body = self.sent[-1]['text']
        match = re.search(r'https?://[^\s]+/accounts/password/reset/[^\s]+/', reset_body)
        self.assertIsNotNone(match)
        reset_url = match.group(0)
        # Convert absolute URL to path for the test client.
        path = reset_url.split('testserver', 1)[1]
        response = self.client.post(path, {
            'new_password1': 'Reset-Otp-Pass!2026',
            'new_password2': 'Reset-Otp-Pass!2026',
        })
        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertEqual(user.auth_version, 2)
        self.assertTrue(user.check_password('Reset-Otp-Pass!2026'))
        pending.refresh_from_db()
        self.assertIsNotNone(pending.invalidated_at)
        self.assertEqual(pending.invalidation_reason, 'password_reset')
        # Both existing sessions are now rejected.
        self.assertEqual(other.get('/accounts/profile/').status_code, 302)
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 302)

    def _reset_path_for(self, user):
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        return reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        )

    def test_password_reset_rejects_invalid_and_expired_tokens(self):
        user = self.make_user('pw_reset_bad')
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        invalid_url = reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': 'not-a-valid-token'},
        )
        response = self.client.post(invalid_url, {
            'new_password1': 'Reset-Otp-Pass!2026',
            'new_password2': 'Reset-Otp-Pass!2026',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)

        expired_url = self._reset_path_for(user)
        with override_settings(PASSWORD_RESET_TIMEOUT=-1):
            response = self.client.post(expired_url, {
                'new_password1': 'Reset-Otp-Pass!2026',
                'new_password2': 'Reset-Otp-Pass!2026',
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)

    def test_password_reset_rejects_account_deactivated_before_confirmation(self):
        user = self.make_user('pw_reset_deactivated')
        url = self._reset_path_for(user)
        user.deactivate()
        response = self.client.post(url, {
            'new_password1': 'Reset-Otp-Pass!2026',
            'new_password2': 'Reset-Otp-Pass!2026',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(user.check_password(PASSWORD))

    def test_password_reset_locked_recheck_rejects_stale_token(self):
        user = self.make_user('pw_reset_stale')
        url = self._reset_path_for(user)
        with mock.patch.object(
            default_token_generator, 'check_token',
            side_effect=[True, False],
        ) as check_token:
            response = self.client.post(url, {
                'new_password1': 'Reset-Otp-Pass!2026',
                'new_password2': 'Reset-Otp-Pass!2026',
            })
        self.assertEqual(check_token.call_count, 2)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)

    def test_password_reset_locked_recheck_rejects_newly_deactivated_account(self):
        user = self.make_user('pw_reset_mid_deactivate')
        url = self._reset_path_for(user)

        def deactivate_on_precheck(user_arg, token_arg):
            CustomUser.objects.filter(pk=user.pk).update(is_active=False)
            return True

        with mock.patch.object(
            default_token_generator, 'check_token',
            side_effect=deactivate_on_precheck,
        ):
            response = self.client.post(url, {
                'new_password1': 'Reset-Otp-Pass!2026',
                'new_password2': 'Reset-Otp-Pass!2026',
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)

    def test_password_reset_handles_user_deleted_before_locked_lookup(self):
        user = self.make_user('pw_reset_deleted')
        pending = EmailOTPChallenge.objects.create(
            user=user, purpose='login',
            session_binding_hash='a' * 64, otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )
        url = self._reset_path_for(user)
        original_get = QuerySet.get

        def simulate_deleted(queryset, *args, **kwargs):
            if (
                queryset.model is CustomUser
                and getattr(queryset.query, 'select_for_update', False)
            ):
                raise CustomUser.DoesNotExist(
                    'simulated deletion before locked lookup'
                )
            return original_get(queryset, *args, **kwargs)

        with mock.patch.object(QuerySet, 'get', simulate_deleted):
            response = self.client.post(url, {
                'new_password1': 'Reset-Otp-Pass!2026',
                'new_password2': 'Reset-Otp-Pass!2026',
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertNotIn(email_otp.SESSION_PROOF, self.client.session)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)
        pending.refresh_from_db()
        self.assertIsNone(pending.invalidated_at)
        self.assertEqual(pending.invalidation_reason, '')
        self.assertEqual(
            AuditLog.objects.filter(action='account.password_reset').count(), 0,
        )

    def test_reset_email_uses_shared_transport(self):
        user = self.make_user('reset_transport')
        self.client.post('/accounts/password/reset/', {'email': user.email})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]['recipient'], user.email)
        self.assertTrue(self.sent[0]['idempotency_key'].startswith('kdm-password-reset-'))


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class PasswordResetRollbackTransactionTests(TransactionTestCase):
    """Rollback check runs outside TestCase's wrapping transaction."""

    def make_user(self, username='otp_user', role='customer', **kwargs):
        values = {
            'username': username,
            'email': f'{username}@example.com',
            'password': PASSWORD,
            'role': role,
        }
        values.update(kwargs)
        return CustomUser.objects.create_user(**values)

    def _reset_path_for(self, user):
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        return reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        )

    def test_password_reset_rolls_back_when_challenge_invalidation_fails(self):
        user = self.make_user('pw_reset_invalidation_fail')
        pending = EmailOTPChallenge.objects.create(
            user=user, purpose='login',
            session_binding_hash='a' * 64, otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )
        url = self._reset_path_for(user)

        def fail_invalidation(user_arg, reason, **kwargs):
            EmailOTPChallenge.objects.filter(pk=pending.pk).update(
                invalidated_at=timezone.now(),
                invalidation_reason='password_reset',
            )
            raise DatabaseError('simulated invalidation failure')

        with mock.patch.object(
            email_otp, 'invalidate_pending_challenges',
            side_effect=fail_invalidation,
        ):
            with self.assertRaises(DatabaseError):
                self.client.post(url, {
                    'new_password1': 'Reset-Otp-Pass!2026',
                    'new_password2': 'Reset-Otp-Pass!2026',
                })

        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))
        self.assertEqual(user.auth_version, 1)
        pending.refresh_from_db()
        self.assertIsNone(pending.invalidated_at)
        self.assertEqual(pending.invalidation_reason, '')
        self.assertEqual(
            AuditLog.objects.filter(action='account.password_reset').count(), 0,
        )



class EmailChangeFlowTests(EmailOTPBaseTestCase):
    def _begin_change(self, new_email='new.address@example.com'):
        self.complete_login('email_change_user')
        response = self.client.post('/accounts/email/change/', {
            'current_password': PASSWORD,
            'new_email': new_email,
        })
        return response

    def test_email_change_requires_current_password(self):
        self.make_user('email_change_user')
        self.complete_login('email_change_user')
        response = self.client.post('/accounts/email/change/', {
            'new_email': 'new@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.sent), 1)  # only login OTP
        response = self.client.post('/accounts/email/change/', {
            'current_password': 'wrong', 'new_email': 'new@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.sent), 1)

    def test_email_change_requires_fresh_otp_then_new_address_confirmation(self):
        user = self.make_user('email_change_user')
        response = self._begin_change('new.address@example.com')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        # Fresh OTP goes to the CURRENT email only.
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1]['recipient'], user.email)
        self.assertTrue(self.challenge().purpose == 'email_change')
        user.refresh_from_db()
        self.assertEqual(user.email, 'email_change_user@example.com')
        # Verify OTP: only now is the confirmation link sent to the NEW email.
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('accounts:email_change'))
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[-1]['recipient'], 'new.address@example.com')
        user.refresh_from_db()
        self.assertEqual(user.email, 'email_change_user@example.com')
        confirm_match = re.search(
            r'https?://[^\s]+/accounts/email/confirm/[^\s]+/', self.sent[-1]['text'],
        )
        self.assertIsNotNone(confirm_match)
        path = confirm_match.group(0).split('testserver', 1)[1]
        self.assertEqual(self.client.get(path).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(path)
        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertEqual(user.email, 'new.address@example.com')
        self.assertEqual(user.auth_version, 2)
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 200)
        # Old-address notification through shared transport.
        self.assertEqual(self.sent[-1]['recipient'], 'email_change_user@example.com')
        self.assertTrue(self.sent[-1]['idempotency_key'].startswith(
            'kdm-email-change-notify-'))

    def test_email_change_confirm_invalidates_other_sessions_and_challenges(self):
        user = self.make_user('email_change_user')
        other = Client()
        other.post(LOGIN_URL, {'username': 'email_change_user', 'password': PASSWORD})
        other.post(VERIFY_URL, {'otp': self.last_otp()})
        pending = EmailOTPChallenge.objects.create(
            user=user, purpose='login',
            session_binding_hash='a' * 64, otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )
        self._begin_change('another@example.com')
        self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        confirm_match = re.search(
            r'https?://[^\s]+/accounts/email/confirm/[^\s]+/', self.sent[-1]['text'],
        )
        path = confirm_match.group(0).split('testserver', 1)[1]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(path)
        user.refresh_from_db()
        pending.refresh_from_db()
        self.assertIsNotNone(pending.invalidated_at)
        self.assertEqual(pending.invalidation_reason, 'email_change')
        self.assertEqual(other.get('/accounts/profile/').status_code, 302)
        self.assertEqual(self.client.get('/accounts/profile/').status_code, 200)

    def test_taken_new_email_gets_no_confirmation_after_otp(self):
        self.make_user('email_change_user')
        self.make_user('taken_user', email='taken@example.com')
        self._begin_change('taken@example.com')
        self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(len(self.sent), 2)  # login OTP + current-email OTP only
        user = CustomUser.objects.get(username='email_change_user')
        self.assertEqual(user.email, 'email_change_user@example.com')

    def test_email_change_delivery_failure_does_not_change_email(self):
        from kape_de_manubag import email_transport
        self.make_user('email_change_user')
        self.complete_login('email_change_user')
        self.send_mock.side_effect = email_transport.EmailTransportError('provider_timeout')
        response = self.client.post('/accounts/email/change/', {
            'current_password': PASSWORD, 'new_email': 'new@example.com',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('accounts:email_change'))
        user = CustomUser.objects.get(username='email_change_user')
        self.assertEqual(user.email, 'email_change_user@example.com')
        self.assertNotIn('email_otp_pending', self.client.session)


class TOTPCompatibilityTests(EmailOTPBaseTestCase):
    def _enroll(self, user):
        secret = mfa.generate_secret()
        mfa.activate_device(user, secret)
        return secret

    def test_confirmed_totp_device_is_not_required_after_email_otp(self):
        user = self.make_user('totp_user', role='admin', is_staff=True)
        secret = self._enroll(user)
        response = self.send_mock
        self.start_login('totp_user')
        self.assertEqual(self.client.post(
            VERIFY_URL, {'otp': self.last_otp()}).status_code, 302)
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(self.client.get('/admin/').status_code, 200)
        # TOTP data remains intact.
        self.assertTrue(StaffMFADevice.objects.filter(user=user).exists())
        self.assertTrue(MFARecoveryCode.objects.filter(user=user).exists())
        self.assertEqual(
            mfa.decrypt_secret(StaffMFADevice.objects.get(user=user).secret_encrypted),
            secret,
        )

    @override_settings(MFA_REQUIRE_ADMIN_ENROLLMENT=True)
    def test_admin_enrollment_requirement_does_not_block_email_otp(self):
        user = CustomUser.objects.create_superuser(
            username='admin_no_totp', email='admin_no_totp@example.com',
            password=PASSWORD, role='admin',
        )
        self.client.post('/admin/login/', {
            'username': 'admin_no_totp', 'password': PASSWORD,
        })
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/admin/').status_code, 200)
        self.assertFalse(StaffMFADevice.objects.filter(user=user).exists())

    def test_legacy_mfa_pending_login_cannot_establish_session(self):
        user = self.make_user('legacy_totp', role='cashier')
        secret = self._enroll(user)
        request = RequestFactory().post('/')
        request.session = self.client.session
        mfa.start_pending(request, user, next_url='/dashboard/', mode='login')
        request.session.save()
        self.assertIn('mfa_pending', self.client.session)
        from django_otp.oath import TOTP
        import base64
        padded = secret + '=' * (-len(secret) % 8)
        code = str(TOTP(base64.b32decode(padded), step=30, digits=6).token())
        response = self.client.post(reverse('accounts:mfa_challenge'), {'code': code})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, LOGIN_URL)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_totp_management_still_works_for_email_authenticated_user(self):
        user = self.make_user('totp_manage', role='admin', is_staff=True)
        self._enroll(user)
        self.complete_login('totp_manage')
        self.assertEqual(self.client.get(reverse('accounts:mfa_manage')).status_code, 200)
        self.assertTrue(StaffMFADevice.objects.filter(user=user).exists())


class EmailTransportTests(TestCase):
    @override_settings(
        RESEND_API_KEY='re_test', RESEND_TIMEOUT_SECONDS=7,
        DEFAULT_FROM_EMAIL='Kape <noreply@kapedemanubag.com>',
        DEBUG=False,
    )
    def test_transport_uses_timeout_header_and_provider_id(self):
        from kape_de_manubag import email_transport
        response = mock.MagicMock()
        response.status_code = 200
        response.json.return_value = {'id': 're_123'}
        with mock.patch('kape_de_manubag.email_transport.requests.request',
                        return_value=response) as req:
            provider_id = email_transport.send_email(
                'to@example.com', 'Subject', 'Body',
                idempotency_key='kdm-test-key',
            )
        self.assertEqual(provider_id, 're_123')
        kwargs = req.call_args.kwargs
        self.assertEqual(kwargs['timeout'], 7)
        self.assertEqual(kwargs['headers']['Idempotency-Key'], 'kdm-test-key')
        self.assertIn('Bearer ', kwargs['headers']['Authorization'])

    @override_settings(
        RESEND_API_KEY='re_test', DEFAULT_FROM_EMAIL='Kape <noreply@kapedemanubag.com>',
        DEBUG=False,
    )
    def test_transport_error_mapping_and_missing_id(self):
        from kape_de_manubag import email_transport
        import requests
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=requests.exceptions.Timeout('x'),
        ):
            with self.assertRaises(email_transport.EmailTransportError) as ctx:
                email_transport.send_email('to@example.com', 'S', 'B')
            self.assertEqual(ctx.exception.code, 'provider_timeout')
        bad = mock.MagicMock()
        bad.status_code = 200
        bad.json.return_value = {}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request', return_value=bad,
        ):
            with self.assertRaises(email_transport.EmailTransportError):
                email_transport.send_email('to@example.com', 'S', 'B')
        for status, code in [
            (401, 'provider_auth_failed'), (409, 'idempotency_conflict'),
            (422, 'provider_rejected'), (429, 'provider_rate_limited'),
            (503, 'provider_unavailable'),
        ]:
            resp = mock.MagicMock()
            resp.status_code = status
            with mock.patch(
                'kape_de_manubag.email_transport.requests.request', return_value=resp,
            ):
                with self.assertRaises(email_transport.EmailTransportError) as ctx:
                    email_transport.send_email('to@example.com', 'S', 'B')
                self.assertEqual(ctx.exception.code, code)

    @override_settings(
        DEBUG=False, RESEND_API_KEY='', DEFAULT_FROM_EMAIL='Kape <noreply@example.com>',
    )
    def test_production_configuration_check_errors(self):
        from apps.accounts import checks
        errors = checks.resend_email_configuration_check(None)
        ids = {e.id for e in errors}
        self.assertIn('accounts.E003', ids)
        self.assertIn('accounts.E005', ids)

    @override_settings(
        DEBUG=False, RESEND_API_KEY='re_test',
        DEFAULT_FROM_EMAIL='Kape <noreply@kapedemanubag.com>',
    )
    def test_configured_sender_passes_check(self):
        from apps.accounts import checks
        self.assertEqual(checks.resend_email_configuration_check(None), [])


class EmailOTPVerifyPageUITests(EmailOTPBaseTestCase):
    """Focused presentation tests for the redesigned OTP verification page."""

    def test_verify_page_renders_branded_six_digit_ui_and_masked_email(self):
        self.make_user('ui_user', email='ui.user@gmail.com')
        login_response = self.start_login('ui_user')
        self.assertEqual(login_response.status_code, 302)
        page = self.client.get(VERIFY_URL)
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertContains(page, 'Verify your email')
        self.assertContains(page, 'Kape De Manubag')
        self.assertContains(page, 'Sent to')
        masked = email_otp.mask_email('ui.user@gmail.com')
        self.assertEqual(masked, 'u***@gmail.com')
        self.assertContains(page, masked)
        self.assertNotIn('ui.user@gmail.com', html)
        # Single real OTP input kept compatible with the existing backend.
        self.assertContains(page, 'id="email-otp-form"')
        self.assertContains(page, 'name="otp"')
        self.assertContains(page, 'id="id_otp"')
        self.assertContains(page, 'maxlength="6"')
        self.assertContains(page, 'pattern="[0-9]{6}"')
        self.assertContains(page, 'inputmode="numeric"')
        self.assertContains(page, 'autocomplete="one-time-code"')
        # Six visual boxes are present.
        self.assertEqual(html.count('class="otp-box"'), 6)
        # Primary and secondary actions keep their existing endpoints.
        self.assertContains(page, '✓ Verify Code')
        self.assertContains(page, '↶ Cancel and return to sign in')
        self.assertContains(page, reverse('accounts:email_otp_resend'))
        self.assertContains(page, reverse('accounts:email_otp_cancel'))
        self.assertContains(page, 'id="resend-button"')
        self.assertContains(page, 'id="resend-countdown"')
        self.assertContains(page, 'Code expires in')
        # CSRF token is present for the verify, resend, and cancel forms.
        self.assertEqual(html.count('csrfmiddlewaretoken'), 3)

    def test_verify_page_shows_resend_cooldown_from_server_state(self):
        self.make_user('cooldown_ui')
        self.start_login('cooldown_ui')
        page = self.client.get(VERIFY_URL)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="resend-button"')
        self.assertContains(page, 'disabled')
        self.assertContains(page, 'Resend code in')

        challenge = self.challenge()
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        page = self.client.get(VERIFY_URL)
        html = page.content.decode()
        self.assertNotIn('id="resend-countdown"', html)
        self.assertContains(page, 'Resend code')

    def test_invalid_otp_shows_backend_message_and_keeps_field_usable(self):
        self.make_user('invalid_ui')
        self.start_login('invalid_ui')
        real_otp = self.last_otp()
        wrong = '000001' if real_otp != '000001' else '000002'
        response = self.client.post(VERIFY_URL, {'otp': wrong})
        self.assertEqual(response.status_code, 400)
        html = response.content.decode()
        self.assertIn(email_otp._SAFE_MESSAGES['invalid_code'], html)
        self.assertIn('role="alert"', html)
        self.assertIn('id="id_otp"', html)
        self.assertNotIn('id="id_otp" disabled', html)
        self.assertNotIn(wrong, html)

    def test_successful_resend_displays_success_message(self):
        self.make_user('resend_ui')
        self.start_login('resend_ui')
        challenge = self.challenge()
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(seconds=61),
        )
        response = self.client.post(RESEND_URL, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A new verification code has been sent.')
        self.assertContains(response, 'alert-success')


