"""Verify throttle race-hardening tests."""
from django.test import Client, override_settings

from apps.accounts.models import EmailOTPChallenge, EmailOTPThrottle
from apps.accounts.otp_test_support import DEFAULT_PASSWORD, make_user
from apps.accounts.tests_email_otp import EmailOTPBaseTestCase, VERIFY_URL


@override_settings(EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=100)
class VerifyThrottleHardeningTests(EmailOTPBaseTestCase):
    @override_settings(EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=2)
    def test_verify_failures_across_challenges_respect_account_limit(self):
        user = make_user('verify_throttle', password=DEFAULT_PASSWORD)
        attempts = []
        for _ in range(3):
            client = Client()
            response = client.post('/accounts/login/', {
                'username': user.username,
                'password': DEFAULT_PASSWORD,
            })
            self.assertEqual(response.status_code, 302)
            otp = self.last_otp()
            wrong = '000000' if otp != '000000' else '000001'
            attempts.append((client, wrong))

        first = attempts[0][0].post(VERIFY_URL, {'otp': attempts[0][1]})
        second = attempts[1][0].post(VERIFY_URL, {'otp': attempts[1][1]})
        third = attempts[2][0].post(VERIFY_URL, {'otp': attempts[2][1]})
        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(third.status_code, 429)
        row = EmailOTPThrottle.objects.get(
            scope='verify_user', value=str(user.pk),
        )
        self.assertEqual(row.attempt_count, 2)
        for client, _wrong in attempts:
            self.assertNotIn('_auth_user_id', client.session)
        challenges = list(
            EmailOTPChallenge.objects.filter(user=user).order_by('pk')
        )
        self.assertEqual(challenges[0].attempt_count, 1)
        self.assertEqual(challenges[1].attempt_count, 1)
        # Rejected request did not increment challenge attempts or throttle.
        self.assertEqual(challenges[2].attempt_count, 0)

    @override_settings(EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=100)
    def test_correct_otp_still_succeeds_before_limit_and_resets_nothing(self):
        user = make_user('verify_ok', password=DEFAULT_PASSWORD)
        response = self.client.post('/accounts/login/', {
            'username': user.username,
            'password': DEFAULT_PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        response = self.client.post(VERIFY_URL, {'otp': self.last_otp()})
        self.assertEqual(response.status_code, 302)
        self.assertIn('_auth_user_id', self.client.session)
        row = EmailOTPThrottle.objects.filter(
            scope='verify_user', value=str(user.pk),
        ).first()
        self.assertTrue(row is None or row.attempt_count == 0)

    @override_settings(
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=2,
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=2,
        AUTH_IP_FALLBACK='disabled',
    )
    def test_ip_scope_is_skipped_when_trusted_ip_is_not_configured(self):
        make_user('verify_no_ip', password=DEFAULT_PASSWORD)
        for _ in range(3):
            client = Client()
            client.post('/accounts/login/', {
                'username': 'verify_no_ip',
                'password': DEFAULT_PASSWORD,
            })
            otp = self.last_otp()
            wrong = '000000' if otp != '000000' else '000001'
            response = client.post(VERIFY_URL, {'otp': wrong})
        self.assertFalse(
            EmailOTPThrottle.objects.filter(scope='verify_ip').exists(),
        )
        self.assertEqual(
            EmailOTPThrottle.objects.get(
                scope='verify_user',
                value=str(
                    EmailOTPChallenge.objects.filter(
                        purpose='login',
                    ).first().user_id,
                ),
            ).attempt_count,
            2,
        )

    @override_settings(
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=100,
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=2,
        AUTH_IP_FALLBACK='remote_addr',
    )
    def test_ip_limit_applies_when_remote_addr_fallback_is_configured(self):
        user = make_user('verify_ip_on', password=DEFAULT_PASSWORD)
        for _ in range(3):
            client = Client()
            client.post('/accounts/login/', {
                'username': user.username,
                'password': DEFAULT_PASSWORD,
            }, REMOTE_ADDR='198.51.100.55')
            otp = self.last_otp()
            wrong = '000000' if otp != '000000' else '000001'
            response = client.post(
                VERIFY_URL, {'otp': wrong}, REMOTE_ADDR='198.51.100.55',
            )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(
            EmailOTPThrottle.objects.get(
                scope='verify_ip', value='198.51.100.55',
            ).attempt_count,
            2,
        )
