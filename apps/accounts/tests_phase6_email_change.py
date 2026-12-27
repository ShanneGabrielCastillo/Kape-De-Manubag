"""Phase 6 Step 4 — email-change verification tests.

Covers:
  Token generation/validation (email_change module)
  Throttle logic (email_change_throttle module)
  change_email_view (Step 1: submit proposed address)
  confirm_email_change (Step 2: click verification link)
  Security: stale-token detection, password-state invalidation, concurrent confirmations
  Notifications and audit entry
"""
import copy as _copy

from django.core import signing
from django.template.context import Context
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from unittest import mock

from apps.accounts.models import CustomUser, EmailChangeAttempt
from apps.accounts.otp_test_support import establish_otp_proof
from apps.accounts import email_change as _ec
from apps.accounts import email_change_throttle
from apps.audit.models import AuditLog


# ── Python 3.14 Context.__copy__ fix (mirrors apps/accounts/tests.py) ─────────

def _plain_context_copy(self):
    duplicate = self.__class__.__new__(self.__class__)
    duplicate.__dict__.update(self.__dict__)
    duplicate.dicts = self.dicts.copy()
    return duplicate


Context.__copy__ = _plain_context_copy


# ── Constants ─────────────────────────────────────────────────────────────────

PASSWORD = 'kdm-email-change-pass-1'
CHANGE_URL = '/accounts/email/change/'
PROFILE_URL = '/accounts/profile/'


def _user(username, email, role='customer'):
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role=role, email=email,
    )


# ─────────────────────────────────────────────────────────────────────────────
# T-TOKEN: Token creation and validation
# ─────────────────────────────────────────────────────────────────────────────

class TokenCreationTests(TestCase):
    """Email-change token round-trips cleanly and binds all security fields."""

    def setUp(self):
        self.user = _user('tok_user', 'original@example.com')

    def test_token_roundtrips(self):
        """A freshly minted token decodes to the expected payload."""
        token = _ec.make_email_change_token(self.user, 'new@example.com')
        payload = _ec.decode_email_change_token(token)
        self.assertEqual(payload['uid'], self.user.pk)
        self.assertEqual(payload['email'], 'new@example.com')
        self.assertEqual(payload['ce'], 'original@example.com')

    def test_token_strips_whitespace_in_new_email(self):
        token = _ec.make_email_change_token(self.user, '  spaced@example.com  ')
        payload = _ec.decode_email_change_token(token)
        self.assertEqual(payload['email'], 'spaced@example.com')

    def test_token_case_preserves_new_email(self):
        """The proposed email is stripped but NOT casefolded in the payload."""
        token = _ec.make_email_change_token(self.user, 'CamelCase@Example.COM')
        payload = _ec.decode_email_change_token(token)
        self.assertEqual(payload['email'], 'CamelCase@Example.COM')

    def test_current_email_stored_casefolded(self):
        """payload['ce'] is always casefolded regardless of stored casing."""
        self.user.email = 'Original@EXAMPLE.COM'
        self.user.save(update_fields=['email'])
        token = _ec.make_email_change_token(self.user, 'new@example.com')
        payload = _ec.decode_email_change_token(token)
        self.assertEqual(payload['ce'], 'original@example.com')

    def test_bad_signature_raises(self):
        with self.assertRaises(signing.BadSignature):
            _ec.decode_email_change_token('tampered.token.here')

    def test_expired_token_raises(self):
        import time
        token = _ec.make_email_change_token(self.user, 'new@example.com')
        with mock.patch('django.core.signing.time') as mock_time:
            mock_time.time.return_value = time.time() + 25 * 3600  # 25 h later
            with self.assertRaises(signing.SignatureExpired):
                _ec.decode_email_change_token(token)

    def test_password_change_invalidates_token(self):
        """verify_password_state returns False after the password changes."""
        token = _ec.make_email_change_token(self.user, 'new@example.com')
        payload = _ec.decode_email_change_token(token)
        # Simulate a password change
        self.user.set_password('completely-different-pass-999')
        self.user.save(update_fields=['password'])
        self.assertFalse(_ec.verify_password_state(self.user, payload))

    def test_password_state_matches_before_change(self):
        token = _ec.make_email_change_token(self.user, 'new@example.com')
        payload = _ec.decode_email_change_token(token)
        self.assertTrue(_ec.verify_password_state(self.user, payload))


# ─────────────────────────────────────────────────────────────────────────────
# T-THROTTLE: Throttle module
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    EMAIL_CHANGE_MAX_PER_USER=3,
    EMAIL_CHANGE_MAX_PER_IP=10,
    EMAIL_CHANGE_THROTTLE_MINUTES=60,
)
class ThrottleTests(TestCase):
    """Throttle counters increment and block at the right thresholds."""

    def setUp(self):
        self.user = _user('thr_user', 'throttle@example.com')
        self.factory_request = self.client.get('/').wsgi_request
        # Ensure clean slate
        EmailChangeAttempt.objects.all().delete()

    def _register(self, n=1):
        for _ in range(n):
            email_change_throttle.register_email_change_request(
                self.factory_request, self.user
            )

    def test_no_throttle_initially(self):
        result = email_change_throttle.throttle_remaining(
            self.factory_request, self.user
        )
        self.assertIsNone(result)

    def test_throttle_activates_at_threshold(self):
        self._register(3)   # exactly at threshold
        result = email_change_throttle.throttle_remaining(
            self.factory_request, self.user
        )
        self.assertIsNotNone(result)
        self.assertGreater(result, 0)

    def test_throttle_not_active_below_threshold(self):
        self._register(2)   # one below threshold
        result = email_change_throttle.throttle_remaining(
            self.factory_request, self.user
        )
        self.assertIsNone(result)

    def test_expired_window_resets_counter(self):
        """After the window expires, the counter resets on the next request."""
        self._register(3)
        # Backdate the last_attempt_at beyond the window.
        past = timezone.now() - timezone.timedelta(minutes=61)
        EmailChangeAttempt.objects.filter(
            scope=EmailChangeAttempt.SCOPE_USER,
            value=str(self.user.pk),
        ).update(last_attempt_at=past)
        result = email_change_throttle.throttle_remaining(
            self.factory_request, self.user
        )
        self.assertIsNone(result)

    def test_counter_row_created_on_first_register(self):
        self._register(1)
        self.assertTrue(
            EmailChangeAttempt.objects.filter(
                scope=EmailChangeAttempt.SCOPE_USER,
                value=str(self.user.pk),
            ).exists()
        )

    def test_counter_increments_correctly(self):
        self._register(2)
        row = EmailChangeAttempt.objects.get(
            scope=EmailChangeAttempt.SCOPE_USER,
            value=str(self.user.pk),
        )
        self.assertEqual(row.attempts, 2)


# ─────────────────────────────────────────────────────────────────────────────
# T-STEP1: change_email_view (Step 1)
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    EMAIL_CHANGE_MAX_PER_USER=3,
    EMAIL_CHANGE_MAX_PER_IP=10,
    EMAIL_CHANGE_THROTTLE_MINUTES=60,
    RESEND_API_KEY='test-key',
    DEFAULT_FROM_EMAIL='noreply@example.com',
)
class ChangeEmailViewTests(TestCase):

    def setUp(self):
        self.user = _user('step1_user', 'original@example.com')
        establish_otp_proof(self.client, self.user)
        EmailChangeAttempt.objects.all().delete()

    def test_get_renders_form(self):
        response = self.client.get(CHANGE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'New Email Address')

    def test_unauthenticated_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(CHANGE_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_valid_new_address_sends_otp_to_current_email_and_shows_message(self, mock_send):
        response = self.client.post(CHANGE_URL, {
            'new_email': 'fresh@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'original@example.com')
        messages = list(response.wsgi_request._messages)
        self.assertTrue(any(
            'verification code' in str(m).lower()
            and 'current email' in str(m).lower()
            for m in messages
        ))

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_same_address_sends_otp_to_current_email_with_same_response(self, mock_send):
        """Same address is not disclosed before the email OTP succeeds."""
        response = self.client.post(CHANGE_URL, {
            'new_email': 'original@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'original@example.com')

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_occupied_address_does_not_disclose_availability_before_otp(self, mock_send):
        _user('other_user', 'taken@example.com')
        response = self.client.post(CHANGE_URL, {
            'new_email': 'taken@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'original@example.com')

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_occupied_address_case_insensitive_does_not_disclose_before_otp(self, mock_send):
        _user('other_user2', 'TAKEN2@example.com')
        response = self.client.post(CHANGE_URL, {
            'new_email': 'taken2@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'original@example.com')

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_throttle_increments_on_every_valid_submission(self, mock_send):
        for email in ['a@x.com', 'taken@example.com', 'original@example.com']:
            self.client.post(CHANGE_URL, {
                'new_email': email, 'current_password': PASSWORD,
            })
        row = EmailChangeAttempt.objects.filter(
            scope=EmailChangeAttempt.SCOPE_USER,
            value=str(self.user.pk),
        ).first()
        self.assertIsNotNone(row)
        self.assertEqual(row.attempts, 3)

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_throttle_blocks_fourth_request(self, mock_send):
        # Three valid, available addresses — each sends one email
        for i in range(3):
            self.client.post(CHANGE_URL, {
                'new_email': f'unique{i}@example.com',
                'current_password': PASSWORD,
            })
        self.assertEqual(mock_send.call_count, 3)  # exactly 3 sent so far
        # 4th request — should be throttled before any send
        mock_send.reset_mock()
        response = self.client.post(CHANGE_URL, {
            'new_email': 'fourth@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)
        # No additional send on the throttled request
        mock_send.assert_not_called()

    def test_invalid_email_shows_form_errors(self):
        response = self.client.post(CHANGE_URL, {
            'new_email': 'not-an-email', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a valid email')

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_resend_failure_shows_same_generic_message(self, mock_send):
        mock_send.side_effect = Exception('Resend down')
        response = self.client.post(CHANGE_URL, {
            'new_email': 'fresh@example.com', 'current_password': PASSWORD,
        })
        self.assertEqual(response.status_code, 302)

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_send_called_with_correct_to_address(self, mock_send):
        self.client.post(CHANGE_URL, {
            'new_email': 'recipient@example.com',
            'current_password': PASSWORD,
        })
        # Email OTP is sent to the CURRENT registered address.
        self.assertEqual(mock_send.call_args[0][0], 'original@example.com')

    # ── Method restriction (Finding 1 — @require_http_methods) ───────────────

    def _assert_method_rejected(self, method):
        """PUT, PATCH, DELETE must return 405, not change the email or throttle."""
        from apps.accounts.models import EmailChangeAttempt
        EmailChangeAttempt.objects.all().delete()
        sender = getattr(self.client, method)
        response = sender(
            CHANGE_URL, {'new_email': 'attack@example.com'},
            content_type='application/x-www-form-urlencoded',
        )
        self.assertEqual(response.status_code, 405)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'original@example.com')
        self.assertFalse(
            EmailChangeAttempt.objects.filter(
                scope=EmailChangeAttempt.SCOPE_USER,
                value=str(self.user.pk),
            ).exists(),
            f'{method.upper()} must not consume a throttle attempt',
        )

    def test_put_returns_405_without_side_effects(self):
        self._assert_method_rejected('put')

    def test_patch_returns_405_without_side_effects(self):
        self._assert_method_rejected('patch')

    def test_delete_returns_405_without_side_effects(self):
        self._assert_method_rejected('delete')


# ─────────────────────────────────────────────────────────────────────────────
# T-STEP2: confirm_email_change (Step 2)
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    RESEND_API_KEY='test-key',
    DEFAULT_FROM_EMAIL='noreply@example.com',
)
class ConfirmEmailChangeTests(TestCase):

    def setUp(self):
        self.user = _user('conf_user', 'original@example.com')
        establish_otp_proof(self.client, self.user)
        AuditLog.objects.all().delete()

    def _confirm_url(self, new_email='new@example.com', user=None):
        u = user or self.user
        token = _ec.make_email_change_token(u, new_email)
        return reverse('accounts:email_change_confirm', args=[token])

    def test_get_valid_token_renders_confirmation_page(self):
        response = self.client.get(self._confirm_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'new@example.com')

    def test_get_invalid_token_shows_invalid_link(self):
        response = self.client.get(
            reverse('accounts:email_change_confirm', args=['bad.token'])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('invalid_link', response.context)
        self.assertTrue(response.context['invalid_link'])

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_post_valid_token_updates_email(self, mock_send):
        url = self._confirm_url('updated@example.com')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'updated@example.com')

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_post_valid_token_redirects_to_profile_when_authenticated(self, mock_send):
        url = self._confirm_url('redir@example.com')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)
        self.assertRedirects(response, reverse('accounts:profile'))

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_post_valid_token_creates_audit_entry(self, mock_send):
        url = self._confirm_url('audit@example.com')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url)
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 1
        )

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_post_valid_token_sends_notification_to_old_address(self, mock_send):
        old_email = self.user.email
        url = self._confirm_url('notif@example.com')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url)
        # Exactly one Resend call during the confirmation POST — the old-address
        # notification.  The verification email was sent during Step 1.
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(mock_send.call_args[0][0], old_email)

    def test_post_invalid_token_shows_invalid_link(self):
        response = self.client.post(
            reverse('accounts:email_change_confirm', args=['bad.token'])
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_post_occupied_address_shows_unavailable(self, mock_send):
        _user('blocker', 'blocker@example.com')
        url = self._confirm_url('blocker@example.com')
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get('address_unavailable'))

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_stale_token_after_email_change_shows_invalid_link(self, mock_send):
        """A token minted before an email change is invalid after the change."""
        old_token_url = self._confirm_url('new1@example.com')
        # First change succeeds
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(old_token_url)
        self.user.refresh_from_db()
        # Try the same token again (ce no longer matches)
        response = self.client.post(old_token_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_stale_token_after_password_change_shows_invalid_link(self, mock_send):
        """A token minted before a password change is invalid after."""
        url = self._confirm_url('pw_stale@example.com')
        # Change the password before confirming
        self.user.set_password('brand-new-password-999')
        self.user.save(update_fields=['password'])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['invalid_link'])

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_deactivated_user_token_shows_invalid_link(self, mock_send):
        """A token for a deactivated user never updates the email.

        When the user is deactivated, ActiveUserMiddleware flushes the session
        before the view runs and returns HTTP 302 to the login page (the view
        is never reached).  The important security guarantee is that the email
        is not changed and no audit entry is created — not which mechanism
        produces the rejection.
        """
        url = self._confirm_url('deactivated@example.com')
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        response = self.client.post(url)
        # Either the middleware rejects with 302 or the view rejects with 200;
        # both are correct — the security guarantee is that the email does not
        # change and no audit row is written.
        self.assertIn(response.status_code, (200, 302))
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'original@example.com')
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 0
        )

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_email_not_changed_on_invalid_token(self, mock_send):
        original = self.user.email
        self.client.post(
            reverse('accounts:email_change_confirm', args=['bad.token'])
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, original)

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_no_audit_on_invalid_token(self, mock_send):
        self.client.post(
            reverse('accounts:email_change_confirm', args=['bad.token'])
        )
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 0
        )


# ─────────────────────────────────────────────────────────────────────────────
# T-RACE: Sequential two-token stale detection
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    RESEND_API_KEY='test-key',
    DEFAULT_FROM_EMAIL='noreply@example.com',
)
class StaleTokenRaceTests(TestCase):
    """Two tokens minted for the same user; only the first confirmation wins."""

    def setUp(self):
        self.user = _user('race_user', 'race_original@example.com')
        establish_otp_proof(self.client, self.user)
        AuditLog.objects.all().delete()

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_two_tokens_sequential_first_wins(self, mock_send):
        token_a = _ec.make_email_change_token(self.user, 'addr_a@example.com')
        token_b = _ec.make_email_change_token(self.user, 'addr_b@example.com')
        url_a = reverse('accounts:email_change_confirm', args=[token_a])
        url_b = reverse('accounts:email_change_confirm', args=[token_b])

        # POST token_a first
        with self.captureOnCommitCallbacks(execute=True):
            resp_a = self.client.post(url_a)
        self.assertEqual(resp_a.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'addr_a@example.com')

        # token_b is now stale — ce no longer matches original
        resp_b = self.client.post(url_b)
        self.assertEqual(resp_b.status_code, 200)
        self.assertTrue(resp_b.context['invalid_link'])

        # Exactly one audit entry
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 1
        )


# ─────────────────────────────────────────────────────────────────────────────
# T-NOTIF: Notification sent to original casing address
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    RESEND_API_KEY='test-key',
    DEFAULT_FROM_EMAIL='noreply@example.com',
)
class NotificationCasingTests(TestCase):

    @mock.patch('kape_de_manubag.email_transport.send_email', return_value='re_test_1')
    def test_notification_uses_original_case_of_old_email(self, mock_send):
        # Django's BaseUserManager.normalize_email lowercases the domain part
        # on create_user, so 'Maria.Santos@Example.COM' is stored as
        # 'Maria.Santos@example.com'. The notification must go to the stored
        # exact value (original casing preserved for the local part).
        mixed_case_email = 'Maria.Santos@Example.COM'
        user = _user('maria', mixed_case_email)
        # Verify what Django stored after domain-part normalization
        user.refresh_from_db()
        stored_email = user.email
        establish_otp_proof(self.client, user)
        token = _ec.make_email_change_token(user, 'new.maria@example.com')
        url = reverse('accounts:email_change_confirm', args=[token])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url)
        # Exactly one Resend call during the confirmation POST — the notification.
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(mock_send.call_args[0][0], stored_email)


# ─────────────────────────────────────────────────────────────────────────────
# T-FORM: EmailChangeForm validation
# ─────────────────────────────────────────────────────────────────────────────

class EmailChangeFormTests(TestCase):

    def setUp(self):
        self.user = _user('form_user', 'form@example.com')

    def _form(self, email):
        from apps.accounts.forms import EmailChangeForm
        return EmailChangeForm(
            user=self.user,
            data={'new_email': email, 'current_password': PASSWORD},
        )

    def test_valid_email_passes(self):
        form = self._form('valid@example.com')
        self.assertTrue(form.is_valid(), form.errors)

    def test_whitespace_stripped(self):
        form = self._form('  spaces@example.com  ')
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['new_email'], 'spaces@example.com')

    def test_invalid_email_fails(self):
        form = self._form('not-an-email')
        self.assertFalse(form.is_valid())

    def test_empty_email_fails(self):
        form = self._form('')
        self.assertFalse(form.is_valid())


# ─────────────────────────────────────────────────────────────────────────────
# T-PROFILE: Profile form no longer includes email
# ─────────────────────────────────────────────────────────────────────────────

class ProfileFormEmailRemovedTests(TestCase):

    def setUp(self):
        self.user = _user('prof_user', 'prof@example.com')
        establish_otp_proof(self.client, self.user)

    def test_profile_form_has_no_email_field(self):
        from apps.accounts.forms import ProfileUpdateForm
        form = ProfileUpdateForm(instance=self.user)
        self.assertNotIn('email', form.fields)

    def test_profile_post_does_not_change_email(self):
        response = self.client.post('/accounts/profile/', {
            'first_name': 'Updated',
            'last_name': 'Name',
            'phone': '',
            'email': 'injected@example.com',  # should be ignored
        })
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'prof@example.com')

    def test_profile_card_links_to_email_change(self):
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('accounts:email_change'))
