"""Focused lifecycle and password-change atomicity tests."""
from datetime import timedelta
from unittest import mock

from django.contrib import admin
from django.contrib.auth import SESSION_KEY
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts import email_otp
from apps.accounts.forms import StaffPasswordChangeForm
from apps.accounts.models import (
    CustomUser, EmailOTPChallenge, LAST_ADMIN_ERROR,
)
from apps.accounts.otp_test_support import (
    DEFAULT_PASSWORD, establish_otp_proof, make_user,
)
from apps.audit.models import AuditLog


PASSWORD = DEFAULT_PASSWORD
NEW_PASSWORD = 'New-Locked-Pass!2026'
PROFILE_URL = '/accounts/profile/'
PASSWORD_CHANGE_URL = '/accounts/password/change/'


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class AccountLifecycleAtomicityTests(TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user('lifecycle_user', password=PASSWORD)
        self.other = make_user('lifecycle_other', password=PASSWORD)

    def _challenge(self, user=None, purpose=EmailOTPChallenge.PURPOSE_LOGIN):
        user = user or self.user
        return EmailOTPChallenge.objects.create(
            user=user,
            purpose=purpose,
            session_binding_hash='a' * 64,
            otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )

    def test_email_change_with_update_fields_increments_once(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        self.user.email = '  Changed@Example.COM  '
        self.user.save(update_fields=['email'])

        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'Changed@Example.COM')
        self.assertEqual(self.user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'email_change')

    def test_deactivation_with_update_fields_increments_once(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deactivated_at)
        self.assertEqual(self.user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'deactivated')

    def test_combined_email_change_and_deactivation_increments_once(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        self.user.email = 'combined@example.com'
        self.user.is_active = False
        self.user.save(update_fields=['email', 'is_active'])

        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'combined@example.com')
        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deactivated_at)
        self.assertEqual(self.user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'email_change')

    def test_unrelated_save_does_not_increment_or_invalidate(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        self.user.first_name = 'Updated'
        self.user.save(update_fields=['first_name'])

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Updated')
        self.assertEqual(self.user.auth_version, old_version)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.invalidated_at)

    def test_update_fields_does_not_overwrite_other_stale_fields(self):
        loaded = CustomUser.objects.get(pk=self.user.pk)
        self.user.phone = '09170000000'
        self.user.save(update_fields=['phone'])
        loaded.first_name = 'Fresh'
        loaded.phone = 'stale-phone'
        loaded.save(update_fields=['first_name'])

        loaded.refresh_from_db()
        self.assertEqual(loaded.first_name, 'Fresh')
        self.assertEqual(loaded.phone, '09170000000')

    def test_challenge_invalidation_failure_rolls_back_email_change(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        old_email = self.user.email
        self.user.email = 'never-saved@example.com'
        with mock.patch(
            'apps.accounts.email_otp.invalidate_pending_challenges',
            side_effect=RuntimeError('forced invalidation failure'),
        ):
            with self.assertRaises(RuntimeError):
                self.user.save(update_fields=['email'])

        self.user.refresh_from_db()
        self.assertEqual(self.user.email, old_email)
        self.assertEqual(self.user.auth_version, old_version)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.invalidated_at)

    def test_challenge_invalidation_failure_rolls_back_deactivation(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        self.user.is_active = False
        with mock.patch(
            'apps.accounts.email_otp.invalidate_pending_challenges',
            side_effect=RuntimeError('forced invalidation failure'),
        ):
            with self.assertRaises(RuntimeError):
                self.user.deactivate()

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deactivated_at)
        self.assertEqual(self.user.auth_version, old_version)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.invalidated_at)

    def test_reactivation_does_not_restore_proof_or_challenge(self):
        challenge = self._challenge()
        establish_otp_proof(self.client, self.user)
        self.assertEqual(self.client.get(PROFILE_URL).status_code, 200)
        deactivated_version = self.user.auth_version
        self.user.deactivate()
        self.user.activate()

        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deactivated_at)
        self.assertEqual(self.user.auth_version, deactivated_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        response = self.client.get(PROFILE_URL)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_last_admin_guard_honours_update_fields(self):
        admin = CustomUser.objects.create_superuser(
            username='guard_admin', email='guard_admin@example.com',
            password=PASSWORD, role='admin',
        )
        admin.is_active = False
        admin.first_name = 'StillActive'
        admin.save(update_fields=['first_name'])
        admin.refresh_from_db()
        self.assertTrue(admin.is_active)
        self.assertEqual(admin.first_name, 'StillActive')

    def test_last_admin_guard_still_blocks_deactivation(self):
        admin_user = CustomUser.objects.create_superuser(
            username='only_admin', email='only_admin@example.com',
            password=PASSWORD, role='admin',
        )
        admin_user.is_active = False
        with self.assertRaisesMessage(ValidationError, LAST_ADMIN_ERROR):
            admin_user.save(update_fields=['is_active'])
        admin_user.refresh_from_db()
        self.assertTrue(admin_user.is_active)

    def test_stale_deactivated_at_is_replaced_when_stored_value_is_null(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        loaded = CustomUser.objects.get(pk=self.user.pk)
        loaded.deactivated_at = timezone.now() - timedelta(days=30)
        loaded.is_active = False
        before = timezone.now()
        loaded.save(update_fields=['is_active'])
        after = timezone.now()

        loaded.refresh_from_db()
        self.assertFalse(loaded.is_active)
        self.assertIsNotNone(loaded.deactivated_at)
        self.assertGreaterEqual(loaded.deactivated_at, before)
        self.assertLessEqual(loaded.deactivated_at, after)
        self.assertEqual(loaded.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'deactivated')

    def test_stored_deactivated_at_is_preserved_on_deactivation(self):
        stored_timestamp = timezone.now() - timedelta(days=10)
        CustomUser.objects.filter(pk=self.user.pk).update(
            deactivated_at=stored_timestamp,
        )
        challenge = self._challenge()
        old_version = self.user.auth_version
        loaded = CustomUser.objects.get(pk=self.user.pk)
        loaded.deactivated_at = timezone.now()
        loaded.is_active = False
        loaded.save(update_fields=['is_active'])

        loaded.refresh_from_db()
        self.assertFalse(loaded.is_active)
        self.assertEqual(loaded.deactivated_at, stored_timestamp)
        self.assertEqual(loaded.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'deactivated')

    def test_invalidation_failure_rolls_back_stale_deactivation_timestamp(self):
        challenge = self._challenge()
        old_version = self.user.auth_version
        loaded = CustomUser.objects.get(pk=self.user.pk)
        loaded.deactivated_at = timezone.now() - timedelta(days=30)
        loaded.is_active = False
        with mock.patch(
            'apps.accounts.email_otp.invalidate_pending_challenges',
            side_effect=RuntimeError('forced invalidation failure'),
        ):
            with self.assertRaises(RuntimeError):
                loaded.save(update_fields=['is_active'])

        loaded.refresh_from_db()
        self.assertTrue(loaded.is_active)
        self.assertIsNone(loaded.deactivated_at)
        self.assertEqual(loaded.auth_version, old_version)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.invalidated_at)


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class AdminBulkDeactivationAtomicityTests(TestCase):
    def setUp(self):
        super().setUp()
        self.admin_user = CustomUser.objects.create_superuser(
            username='bulk_su', email='bulk_su@example.com',
            password=PASSWORD, role='admin',
        )
        establish_otp_proof(self.client, self.admin_user)
        self.url = reverse('admin:accounts_customuser_changelist')

    def _challenge(self, user):
        return EmailOTPChallenge.objects.create(
            user=user,
            purpose=EmailOTPChallenge.PURPOSE_LOGIN,
            session_binding_hash='e' * 64,
            otp_hmac_hash='f' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )

    def _post_bulk(self, users, *, follow=False):
        return self.client.post(
            self.url,
            {
                'action': 'deactivate_users',
                '_selected_action': [str(user.pk) for user in users],
            },
            follow=follow,
        )

    def test_bulk_deactivation_commits_all_in_pk_order(self):
        first = make_user('bulk_first', password=PASSWORD)
        second = make_user('bulk_second', password=PASSWORD)
        third = make_user('bulk_third', password=PASSWORD)
        users = [first, second, third]
        challenges = [self._challenge(user) for user in users]
        old_versions = {user.pk: user.auth_version for user in users}
        calls = []
        original = CustomUser.deactivate

        def tracked_deactivate(user):
            calls.append(user.pk)
            return original(user)

        with mock.patch.object(CustomUser, 'deactivate', tracked_deactivate):
            response = self._post_bulk([third, first, second])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(calls, sorted(user.pk for user in users))
        for user, challenge in zip(users, challenges):
            user.refresh_from_db()
            self.assertFalse(user.is_active)
            self.assertIsNotNone(user.deactivated_at)
            self.assertEqual(user.auth_version, old_versions[user.pk] + 1)
            challenge.refresh_from_db()
            self.assertIsNotNone(challenge.invalidated_at)
            self.assertEqual(challenge.invalidation_reason, 'deactivated')

    def test_bulk_validation_failure_rolls_back_earlier_users(self):
        first = make_user('bulk_fail_first', password=PASSWORD)
        second = make_user('bulk_fail_second', password=PASSWORD)
        self.assertLess(first.pk, second.pk)
        challenges = [self._challenge(user) for user in (first, second)]
        old_versions = {user.pk: user.auth_version for user in (first, second)}
        calls = []
        original = CustomUser.deactivate

        def fail_on_second(user):
            calls.append(user.pk)
            if user.pk == second.pk:
                raise ValidationError('forced bulk validation failure')
            return original(user)

        with mock.patch.object(CustomUser, 'deactivate', fail_on_second):
            response = self._post_bulk([second, first], follow=True)
        self.assertEqual(calls, [first.pk, second.pk])
        self.assertContains(response, 'Forced bulk validation failure')
        self.assertNotContains(response, 'Selected users have been deactivated.')
        for user, challenge in zip((first, second), challenges):
            user.refresh_from_db()
            self.assertTrue(user.is_active)
            self.assertIsNone(user.deactivated_at)
            self.assertEqual(user.auth_version, old_versions[user.pk])
            challenge.refresh_from_db()
            self.assertIsNone(challenge.invalidated_at)

    def test_bulk_last_admin_guard_failure_rolls_back_all(self):
        first = make_user('bulk_guard_first', password=PASSWORD)
        target_admin = make_user(
            'bulk_guard_admin', password=PASSWORD, role='admin',
        )
        self.assertLess(first.pk, target_admin.pk)
        challenges = [self._challenge(user) for user in (first, target_admin)]
        old_versions = {
            user.pk: user.auth_version for user in (first, target_admin)
        }

        # Simulate a concurrent removal of the other active administrator
        # after the admin action's early check has passed.
        with mock.patch.object(
            CustomUser, 'other_active_admins_exist', return_value=False,
        ):
            response = self._post_bulk([target_admin, first], follow=True)
        self.assertContains(response, LAST_ADMIN_ERROR)
        self.assertNotContains(response, 'Selected users have been deactivated.')
        for user, challenge in zip((first, target_admin), challenges):
            user.refresh_from_db()
            self.assertTrue(user.is_active)
            self.assertIsNone(user.deactivated_at)
            self.assertEqual(user.auth_version, old_versions[user.pk])
            challenge.refresh_from_db()
            self.assertIsNone(challenge.invalidated_at)

    def test_delete_queryset_rolls_back_on_validation_failure(self):
        first = make_user('bulk_del_first', password=PASSWORD)
        second = make_user('bulk_del_second', password=PASSWORD)
        self.assertLess(first.pk, second.pk)
        challenges = [self._challenge(user) for user in (first, second)]
        old_versions = {user.pk: user.auth_version for user in (first, second)}
        model_admin = admin.site._registry[CustomUser]
        request = RequestFactory().post('/')
        calls = []
        original = CustomUser.deactivate

        def fail_on_second(user):
            calls.append(user.pk)
            if user.pk == second.pk:
                raise ValidationError('forced delete_queryset failure')
            return original(user)

        with mock.patch.object(model_admin, 'message_user') as message_user:
            with mock.patch.object(CustomUser, 'deactivate', fail_on_second):
                model_admin.delete_queryset(
                    request,
                    CustomUser.objects.filter(pk__in=[first.pk, second.pk]),
                )
        self.assertEqual(calls, [first.pk, second.pk])
        message_user.assert_called_once()
        self.assertIn('forced delete_queryset failure', message_user.call_args.args[1])
        for user, challenge in zip((first, second), challenges):
            user.refresh_from_db()
            self.assertTrue(user.is_active)
            self.assertIsNone(user.deactivated_at)
            self.assertEqual(user.auth_version, old_versions[user.pk])
            challenge.refresh_from_db()
            self.assertIsNone(challenge.invalidated_at)

    def test_delete_queryset_deactivates_selected_users(self):
        first = make_user('bulk_del_ok_first', password=PASSWORD)
        second = make_user('bulk_del_ok_second', password=PASSWORD)
        challenges = [self._challenge(user) for user in (first, second)]
        old_versions = {user.pk: user.auth_version for user in (first, second)}
        model_admin = admin.site._registry[CustomUser]
        request = RequestFactory().post('/')

        with mock.patch.object(model_admin, 'message_user') as message_user:
            model_admin.delete_queryset(
                request,
                CustomUser.objects.filter(pk__in=[first.pk, second.pk]),
            )
        message_user.assert_called_once()
        self.assertIn(
            'Selected users have been deactivated.',
            message_user.call_args.args[1],
        )
        for user, challenge in zip((first, second), challenges):
            user.refresh_from_db()
            self.assertFalse(user.is_active)
            self.assertIsNotNone(user.deactivated_at)
            self.assertEqual(user.auth_version, old_versions[user.pk] + 1)
            challenge.refresh_from_db()
            self.assertIsNotNone(challenge.invalidated_at)
            self.assertEqual(challenge.invalidation_reason, 'deactivated')


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class PasswordChangeAtomicityTests(TestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user('pw_atomic', password=PASSWORD)
        self.challenge = EmailOTPChallenge.objects.create(
            user=self.user,
            purpose=EmailOTPChallenge.PURPOSE_LOGIN,
            session_binding_hash='c' * 64,
            otp_hmac_hash='d' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(self.user.email),
            account_binding_hash=email_otp.account_binding_hash(self.user),
            auth_version=self.user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )

    def _change_payload(self, current=PASSWORD, new=NEW_PASSWORD):
        return {
            'current_password': current,
            'new_password1': new,
            'new_password2': new,
        }

    def test_success_updates_session_proof_and_invalidates_others(self):
        establish_otp_proof(self.client, self.user)
        other = self.client_class()
        establish_otp_proof(other, self.user)
        old_version = self.user.auth_version

        response = self.client.post(
            PASSWORD_CHANGE_URL, self._change_payload(),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get(PROFILE_URL).status_code, 200)

        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_PASSWORD))
        self.assertFalse(self.user.check_password(PASSWORD))
        self.assertEqual(self.user.auth_version, old_version + 1)
        proof = self.client.session[email_otp.SESSION_PROOF]
        self.assertEqual(proof['auth_version'], self.user.auth_version)
        self.assertEqual(
            self.client.session[email_otp.SESSION_PROOF]['method'],
            email_otp.PROOF_METHOD,
        )
        self.challenge.refresh_from_db()
        self.assertIsNotNone(self.challenge.invalidated_at)
        self.assertEqual(
            self.challenge.invalidation_reason, 'password_change',
        )
        other_response = other.get(PROFILE_URL)
        self.assertEqual(other_response.status_code, 302)
        self.assertNotIn(SESSION_KEY, other.session)

    def test_invalid_old_password_changes_nothing(self):
        establish_otp_proof(self.client, self.user)
        old_version = self.user.auth_version
        response = self.client.post(
            PASSWORD_CHANGE_URL,
            self._change_payload(current='wrong-current-password'),
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))
        self.assertEqual(self.user.auth_version, old_version)
        self.challenge.refresh_from_db()
        self.assertIsNone(self.challenge.invalidated_at)
        self.assertEqual(self.client.get(PROFILE_URL).status_code, 200)

    def test_deactivation_between_form_validation_and_transaction_is_rejected(self):
        establish_otp_proof(self.client, self.user)
        old_version = self.user.auth_version
        original_is_valid = StaffPasswordChangeForm.is_valid

        def validate_then_deactivate(form):
            valid = original_is_valid(form)
            if valid:
                CustomUser.objects.get(pk=self.user.pk).deactivate()
            return valid

        with mock.patch.object(
            StaffPasswordChangeForm, 'is_valid', validate_then_deactivate,
        ):
            response = self.client.post(
                PASSWORD_CHANGE_URL, self._change_payload(),
            )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.user.check_password(PASSWORD))
        self.assertEqual(self.user.auth_version, old_version + 1)
        self.assertFalse(
            AuditLog.objects.filter(action='account.password_change').exists()
        )
        self.assertEqual(self.client.get(PROFILE_URL).status_code, 302)

    def test_invalidation_failure_rolls_back_password_and_version(self):
        establish_otp_proof(self.client, self.user)
        old_version = self.user.auth_version
        with mock.patch(
            'apps.accounts.email_otp.invalidate_pending_challenges',
            side_effect=RuntimeError('forced invalidation failure'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    PASSWORD_CHANGE_URL, self._change_payload(),
                )

        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PASSWORD))
        self.assertFalse(self.user.check_password(NEW_PASSWORD))
        self.assertEqual(self.user.auth_version, old_version)
        self.challenge.refresh_from_db()
        self.assertIsNone(self.challenge.invalidated_at)
        self.assertEqual(self.client.get(PROFILE_URL).status_code, 200)


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class ThrottleIncrementRollbackTests(TestCase):
    def test_limit_check_happens_before_any_locked_row_is_saved(self):
        user = make_user('throttle_rollback', password=PASSWORD)
        now = timezone.now()
        first = email_otp.EmailOTPThrottle.objects.create(
            scope=email_otp.EmailOTPThrottle.SCOPE_VERIFY_USER,
            value=f'{user.pk}:first',
            attempt_count=0,
            window_start=now,
            last_attempt_at=now,
        )
        second = email_otp.EmailOTPThrottle.objects.create(
            scope=email_otp.EmailOTPThrottle.SCOPE_VERIFY_IP,
            value='198.51.100.20',
            attempt_count=2,
            window_start=now,
            last_attempt_at=now,
        )
        locked = [
            (first, 10, timedelta(seconds=900)),
            (second, 2, timedelta(seconds=900)),
        ]
        with self.assertRaises(email_otp.EmailOTPError):
            email_otp._increment_locked_throttles(
                locked, now, enforce_limit=True,
            )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.attempt_count, 0)
        self.assertEqual(second.attempt_count, 2)
