"""Phase 1 customer-account tests: registration, auth, reset, and separation."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock, skipUnless

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection
from django.test import (
    RequestFactory, TestCase, TransactionTestCase, override_settings,
)
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.accounts import registration_throttle
from apps.accounts.forms import (
    CustomerRegistrationForm, REGISTRATION_DUPLICATE_MESSAGE,
)
from apps.accounts.models import CustomUser, RegistrationAttempt
from apps.accounts.otp_test_support import (
    CapturedEmailTransport, establish_otp_proof, login_with_email_otp,
    make_user,
)

PASSWORD = 'kdm-customer-pass-123'
VERIFY_URL = '/accounts/email-otp/verify/'
REGISTER_URL = '/accounts/register/'
CUSTOMER_HOME_URL = '/customers/'

VALID_REGISTRATION = {
    'username': 'newcustomer',
    'first_name': 'New',
    'last_name': 'Customer',
    'email': 'new.customer@example.com',
    'password1': PASSWORD,
    'password2': PASSWORD,
}


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class CustomerRegistrationTests(TestCase):
    def setUp(self):
        super().setUp()
        self.capture = CapturedEmailTransport()
        patcher = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            side_effect=self.capture,
        )
        self.send_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _register_then_verify(self, data, url=REGISTER_URL):
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, VERIFY_URL)
        self.assertNotIn(SESSION_KEY, self.client.session)
        response = self.client.post(
            VERIFY_URL, {'otp': self.capture.last_otp},
        )
        return response

    def test_anonymous_customer_can_register_then_verify_and_logs_in(self):
        response = self._register_then_verify(VALID_REGISTRATION)
        self.assertRedirects(response, reverse('menu:index'))
        user = CustomUser.objects.get(username='newcustomer')
        self.assertEqual(user.role, 'customer')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.is_active)
        self.assertEqual(user.email, 'new.customer@example.com')
        self.assertEqual(self.client.session.get(SESSION_KEY), str(user.pk))
        self.assertTrue(self.client.session.get('_auth_user_id'))

    def test_posted_role_and_permission_fields_are_ignored(self):
        data = {
            **VALID_REGISTRATION,
            'username': 'escalator',
            'email': 'escalator@example.com',
            'role': 'admin',
            'is_staff': 'on',
            'is_superuser': 'on',
            'is_active': '',
            'mfa_enabled': 'on',
        }
        response = self._register_then_verify(data)
        self.assertRedirects(response, reverse('menu:index'))
        user = CustomUser.objects.get(username='escalator')
        self.assertEqual(user.role, 'customer')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.is_active)

    def test_password_is_hashed_and_valid(self):
        response = self.client.post(REGISTER_URL, VALID_REGISTRATION)
        self.assertEqual(response.status_code, 302)
        user = CustomUser.objects.get(username='newcustomer')
        self.assertNotEqual(user.password, PASSWORD)
        self.assertTrue(user.password.startswith('pbkdf2_sha256$'))
        self.assertTrue(user.check_password(PASSWORD))

    def test_duplicate_username_is_rejected(self):
        make_user('newcustomer', password=PASSWORD)
        response = self.client.post(REGISTER_URL, VALID_REGISTRATION)
        self.assertEqual(response.status_code, 200)
        self.assertIn('username', response.context['form'].errors)
        self.assertEqual(
            response.context['form'].errors['username'][0],
            REGISTRATION_DUPLICATE_MESSAGE,
        )
        self.assertEqual(CustomUser.objects.filter(username='newcustomer').count(), 1)

    def test_duplicate_email_is_rejected_case_insensitively(self):
        CustomUser.objects.create_user(
            username='existing', email='taken@example.com', password=PASSWORD,
        )
        data = {
            **VALID_REGISTRATION,
            'username': 'second',
            'email': 'TAKEN@EXAMPLE.COM',
        }
        response = self.client.post(REGISTER_URL, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('email', response.context['form'].errors)
        self.assertEqual(
            response.context['form'].errors['email'][0],
            REGISTRATION_DUPLICATE_MESSAGE,
        )
        self.assertFalse(CustomUser.objects.filter(username='second').exists())

    def test_duplicate_staff_email_uses_generic_message(self):
        CustomUser.objects.create_user(
            username='staff_owner', email='owner@example.com',
            password=PASSWORD, role='admin', is_staff=True,
        )
        data = {
            **VALID_REGISTRATION,
            'username': 'wouldbe_customer',
            'email': 'OWNER@EXAMPLE.COM',
        }
        response = self.client.post(REGISTER_URL, data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['form'].errors['email'][0],
            REGISTRATION_DUPLICATE_MESSAGE,
        )
        self.assertNotIn('staff', response.context['form'].errors['email'][0].lower())
        self.assertFalse(
            CustomUser.objects.filter(username='wouldbe_customer').exists(),
        )

    def test_save_integrity_conflict_returns_generic_error_without_account(self):
        with mock.patch.object(
            CustomerRegistrationForm, 'save',
            side_effect=IntegrityError('duplicate key value violates unique constraint'),
        ):
            response = self.client.post(REGISTER_URL, VALID_REGISTRATION)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, REGISTRATION_DUPLICATE_MESSAGE)
        self.assertFalse(CustomUser.objects.filter(username='newcustomer').exists())

    def test_save_validation_conflict_returns_generic_error_without_account(self):
        with mock.patch.object(
            CustomerRegistrationForm, 'save',
            side_effect=ValidationError({'email': ['duplicate']}),
        ):
            response = self.client.post(REGISTER_URL, VALID_REGISTRATION)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, REGISTRATION_DUPLICATE_MESSAGE)
        self.assertFalse(CustomUser.objects.filter(username='newcustomer').exists())

    def test_throttle_database_error_fails_closed(self):
        with mock.patch.object(
            registration_throttle, 'claim_registration_attempt',
            side_effect=DatabaseError('throttle store unavailable'),
        ):
            response = self.client.post(REGISTER_URL, VALID_REGISTRATION)
        self.assertEqual(response.status_code, 503)
        self.assertContains(
            response, 'Registration is temporarily unavailable', status_code=503,
        )
        self.assertFalse(CustomUser.objects.filter(username='newcustomer').exists())

    def test_weak_password_is_rejected(self):
        data = {
            **VALID_REGISTRATION,
            'username': 'weakpass',
            'email': 'weak@example.com',
            'password1': '12345678',
            'password2': '12345678',
        }
        response = self.client.post(REGISTER_URL, data)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        self.assertFalse(CustomUser.objects.filter(username='weakpass').exists())

    def test_registration_page_is_public_and_uses_csrf(self):
        response = self.client.get(REGISTER_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'csrfmiddlewaretoken')
        self.assertContains(response, 'Create Account')

    def test_authenticated_user_is_redirected_away_from_registration(self):
        customer = make_user('already', password=PASSWORD, role='customer')
        establish_otp_proof(self.client, customer)
        response = self.client.get(REGISTER_URL)
        self.assertRedirects(response, reverse('menu:index'))

    def test_unsafe_next_is_not_followed_after_registration(self):
        data = {
            **VALID_REGISTRATION,
            'username': 'safe_next',
            'email': 'safe.next@example.com',
        }
        response = self._register_then_verify(
            data, REGISTER_URL + '?next=https://evil.example.com/phish',
        )
        self.assertRedirects(response, reverse('menu:index'))


class RegistrationThrottleTests(TestCase):
    def _invalid_post(self, email, ip='203.0.113.20'):
        data = {
            **VALID_REGISTRATION,
            'username': 'throttleuser',
            'email': email,
            'password1': 'short',
            'password2': 'different',
        }
        return self.client.post(REGISTER_URL, data, REMOTE_ADDR=ip)

    @override_settings(
        REGISTRATION_MAX_PER_EMAIL=2, REGISTRATION_MAX_PER_IP=50,
        REGISTRATION_IP_FALLBACK='disabled',
    )
    def test_per_email_limit_blocks_repeated_attempts(self):
        first = self._invalid_post('repeat@example.com')
        second = self._invalid_post('repeat@example.com')
        third = self._invalid_post('repeat@example.com')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(third.status_code, 429)
        self.assertContains(third, 'Too many registration attempts', status_code=429)
        row = RegistrationAttempt.objects.get(scope='email')
        self.assertEqual(row.attempts, 2)  # blocked request was not counted

    @override_settings(
        REGISTRATION_MAX_PER_EMAIL=50, REGISTRATION_MAX_PER_IP=2,
        REGISTRATION_IP_FALLBACK='remote_addr',
    )
    def test_per_ip_limit_blocks_repeated_attempts(self):
        first = self._invalid_post('one@example.com')
        second = self._invalid_post('two@example.com')
        third = self._invalid_post('three@example.com')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(third.status_code, 429)

    @override_settings(
        REGISTRATION_MAX_PER_EMAIL=50, REGISTRATION_MAX_PER_IP=2,
        TRUSTED_CLIENT_IP_HEADER='', REGISTRATION_IP_FALLBACK='disabled',
    )
    def test_default_disabled_ip_fallback_does_not_block_distinct_emails(self):
        for email in ('one@example.com', 'two@example.com', 'three@example.com'):
            self.assertEqual(self._invalid_post(email).status_code, 200)
        self.assertFalse(RegistrationAttempt.objects.filter(scope='ip').exists())
        self.assertEqual(RegistrationAttempt.objects.filter(scope='email').count(), 3)

    @override_settings(REGISTRATION_MAX_PER_EMAIL=2, REGISTRATION_MAX_PER_IP=50)
    def test_throttle_expires_and_counters_are_persistent(self):
        self._invalid_post('expire@example.com')
        self._invalid_post('expire@example.com')
        self.assertEqual(
            RegistrationAttempt.objects.filter(scope='email').count(), 1,
        )
        RegistrationAttempt.objects.update(
            last_attempt_at=timezone.now() - timedelta(minutes=20),
        )
        response = self._invalid_post('expire@example.com')
        self.assertEqual(response.status_code, 200)

    @override_settings(
        TRUSTED_CLIENT_IP_HEADER='', REGISTRATION_IP_FALLBACK='disabled',
    )
    def test_default_fallback_ignores_x_forwarded_for_and_remote_addr(self):
        request = RequestFactory().get('/')
        request.META['REMOTE_ADDR'] = '198.51.100.10'
        request.META['HTTP_X_FORWARDED_FOR'] = '203.0.113.99'
        self.assertEqual(registration_throttle.client_ip(request), '')

    @override_settings(
        TRUSTED_CLIENT_IP_HEADER='', REGISTRATION_IP_FALLBACK='remote_addr',
    )
    def test_explicit_remote_fallback_ignores_x_forwarded_for(self):
        request = RequestFactory().get('/')
        request.META['REMOTE_ADDR'] = '198.51.100.10'
        request.META['HTTP_X_FORWARDED_FOR'] = '203.0.113.99'
        self.assertEqual(registration_throttle.client_ip(request), '198.51.100.10')

    @override_settings(
        TRUSTED_CLIENT_IP_HEADER='CF-Connecting-IP',
        REGISTRATION_IP_FALLBACK='disabled',
    )
    def test_explicit_trusted_header_is_used_when_valid(self):
        request = RequestFactory().get('/')
        request.META['REMOTE_ADDR'] = '10.0.0.5'
        request.META['HTTP_CF_CONNECTING_IP'] = '203.0.113.77'
        self.assertEqual(registration_throttle.client_ip(request), '203.0.113.77')

        request.META['HTTP_CF_CONNECTING_IP'] = 'not-an-ip'
        self.assertEqual(registration_throttle.client_ip(request), '')

        request.META['HTTP_CF_CONNECTING_IP'] = '203.0.113.77, 10.0.0.5'
        self.assertEqual(registration_throttle.client_ip(request), '')

    def test_unsafe_trusted_headers_are_rejected(self):
        request = RequestFactory().get('/')
        for header in ('X-Forwarded-For', 'Forwarded', 'X-Real-IP', 'CF-Ray'):
            with self.subTest(header=header):
                with override_settings(TRUSTED_CLIENT_IP_HEADER=header):
                    with self.assertRaises(ImproperlyConfigured):
                        registration_throttle.client_ip(request)

    def test_invalid_ip_fallback_is_rejected(self):
        request = RequestFactory().get('/')
        with override_settings(REGISTRATION_IP_FALLBACK='make_it_up'):
            with self.assertRaises(ImproperlyConfigured):
                registration_throttle.client_ip(request)


class RegistrationThrottleCleanupTests(TestCase):
    @override_settings(REGISTRATION_THROTTLE_MINUTES=15)
    def test_cleanup_command_removes_only_expired_records_in_batches(self):
        now = timezone.now()
        active = RegistrationAttempt.objects.create(
            scope='email', value='a' * 64, attempts=2,
            last_attempt_at=now - timedelta(minutes=5),
        )
        for index in range(2):
            RegistrationAttempt.objects.create(
                scope='ip', value=f'203.0.113.{index}', attempts=1,
                last_attempt_at=now - timedelta(minutes=20),
            )

        call_command('cleanup_registration_attempts', batch_size=1)

        self.assertTrue(RegistrationAttempt.objects.filter(pk=active.pk).exists())
        self.assertEqual(RegistrationAttempt.objects.count(), 1)

    def test_cleanup_rejects_non_positive_batch_size(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('cleanup_registration_attempts', batch_size=0)


@skipUnless(
    connection.vendor == 'postgresql',
    'PostgreSQL row locking is required; SQLite ignores select_for_update().',
)
class PostgresRegistrationThrottleConcurrencyTests(TransactionTestCase):
    """Real concurrent claims, run only against PostgreSQL.

    SQLite's table locking and no-op select_for_update() do not exercise the
    PostgreSQL row-lock path, so these tests are skipped on SQLite.
    """

    def _run_parallel_claims(self, emails, ips):
        barrier = threading.Barrier(2)
        results = []
        results_lock = threading.Lock()

        def worker(email, ip):
            from django.db import connections
            request = RequestFactory().post('/')
            request.META['REMOTE_ADDR'] = ip
            barrier.wait()
            try:
                value = registration_throttle.claim_registration_attempt(
                    request, email,
                )
            except Exception as exc:  # surfaced by the assertion below
                value = exc
            finally:
                connections.close_all()
            with results_lock:
                results.append(value)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(worker, email, ip)
                for email, ip in zip(emails, ips)
            ]
            for future in futures:
                future.result()
        return results

    @override_settings(
        REGISTRATION_MAX_PER_EMAIL=1, REGISTRATION_MAX_PER_IP=50,
        REGISTRATION_IP_FALLBACK='remote_addr',
    )
    def test_parallel_claims_do_not_exceed_email_limit(self):
        results = self._run_parallel_claims(
            ('race@example.com', 'race@example.com'),
            ('203.0.113.10', '203.0.113.11'),
        )
        self.assertEqual(results.count(None), 1, results)
        self.assertEqual(
            sum(value is not None for value in results), 1, results,
        )
        email_row = RegistrationAttempt.objects.get(
            scope='email',
            value=registration_throttle.keyed_email_identifier('race@example.com'),
        )
        self.assertEqual(email_row.attempts, 1)

    @override_settings(
        REGISTRATION_MAX_PER_EMAIL=50, REGISTRATION_MAX_PER_IP=1,
        REGISTRATION_IP_FALLBACK='remote_addr',
    )
    def test_parallel_claims_do_not_exceed_ip_limit(self):
        results = self._run_parallel_claims(
            ('race-one@example.com', 'race-two@example.com'),
            ('203.0.113.10', '203.0.113.10'),
        )
        self.assertEqual(results.count(None), 1, results)
        self.assertEqual(
            sum(value is not None for value in results), 1, results,
        )
        self.assertEqual(
            RegistrationAttempt.objects.get(
                scope='ip', value='203.0.113.10',
            ).attempts,
            1,
        )


@override_settings(
    RESEND_API_KEY='re_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
)
class CustomerLoginLogoutTests(TestCase):
    def setUp(self):
        self.customer = make_user('customer_login', password=PASSWORD, role='customer')

    def test_customer_login_redirects_to_menu(self):
        response = login_with_email_otp(
            self.client, self.customer, password=PASSWORD,
        )
        self.assertRedirects(response, reverse('menu:index'))

    def test_customer_unsafe_next_falls_back_to_menu(self):
        response = login_with_email_otp(
            self.client, self.customer, password=PASSWORD,
            login_url=reverse('accounts:login') + '?next=https://evil.example.com/',
        )
        self.assertRedirects(response, reverse('menu:index'))

    def test_customer_logout_clears_session(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('accounts:logout'))
        self.assertRedirects(response, reverse('accounts:login'))
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_customer_can_open_customer_home(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(CUSTOMER_HOME_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Customer Account')


class CustomerPasswordResetTests(TestCase):
    URL = '/accounts/password/reset/'

    def setUp(self):
        patcher = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_test_1',
        )
        self.send_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, email, ip='192.0.2.40'):
        return self.client.post(self.URL, {'email': email}, REMOTE_ADDR=ip)

    def test_active_customer_can_request_reset_with_generic_response(self):
        customer = CustomUser.objects.create_user(
            username='reset_customer', password=PASSWORD, role='customer',
            email='reset.customer@example.com',
        )
        customer_response = self._post(customer.email)
        unknown_response = self._post('nobody@example.com')
        self.assertEqual(customer_response.status_code, 302)
        self.assertEqual(unknown_response.status_code, 302)
        self.assertEqual(customer_response.url, unknown_response.url)
        self.assertEqual(self.send_mock.call_count, 1)
        self.assertEqual(self.send_mock.call_args.args[0], customer.email)

    def test_active_staff_can_still_request_reset(self):
        staff = CustomUser.objects.create_user(
            username='reset_staff', password=PASSWORD, role='cashier',
            email='reset.staff@example.com',
        )
        response = self._post(staff.email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.send_mock.call_count, 1)

    def test_inactive_customer_is_not_eligible(self):
        CustomUser.objects.create_user(
            username='inactive_customer', password=PASSWORD, role='customer',
            email='inactive.customer@example.com', is_active=False,
        )
        response = self._post('inactive.customer@example.com')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.send_mock.call_count, 0)

    def test_inactive_customer_cannot_use_a_previously_issued_token(self):
        customer = CustomUser.objects.create_user(
            username='deactivated_customer', password=PASSWORD, role='customer',
            email='deactivated.customer@example.com',
        )
        uid = urlsafe_base64_encode(force_bytes(customer.pk))
        token = default_token_generator.make_token(customer)
        customer.is_active = False
        customer.save(update_fields=['is_active'])
        response = self.client.get(reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'invalid')
        customer.refresh_from_db()
        self.assertTrue(customer.check_password(PASSWORD))


class CustomerStaffSeparationTests(TestCase):
    def setUp(self):
        self.customer = make_user('sep_customer', password=PASSWORD, role='customer')
        self.admin = make_user(
            'sep_admin', password=PASSWORD, role='admin',
            is_staff=True, is_superuser=True,
        )
        self.cashier = make_user('sep_cashier', password=PASSWORD, role='cashier')
        self.kitchen = make_user(
            'sep_kitchen', password=PASSWORD, role='kitchen_staff',
        )

    def test_anonymous_cannot_access_customer_home(self):
        response = self.client.get(CUSTOMER_HOME_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)

    def test_staff_cannot_access_customer_home(self):
        for user in (self.admin, self.cashier, self.kitchen):
            establish_otp_proof(self.client, user)
            response = self.client.get(CUSTOMER_HOME_URL)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, reverse('menu:index'))

    def test_customer_cannot_access_staff_areas_or_admin(self):
        establish_otp_proof(self.client, self.customer)
        protected_paths = [
            '/dashboard/',
            '/orders/pos/',
            '/orders/manage/',
            '/kitchen/',
            '/inventory/',
            '/finance/',
            '/reports/',
            '/audit/',
            '/accounts/staff/',
            '/admin/',
        ]
        for path in protected_paths:
            response = self.client.get(path)
            self.assertIn(response.status_code, (302, 403),
                          msg=f'{path} unexpectedly allowed customer access')

    def test_customer_cannot_enroll_in_staff_mfa(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('accounts:mfa_setup'))
        self.assertEqual(response.status_code, 403)

    def test_customer_profile_hides_mfa_controls(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, reverse('accounts:mfa_setup'))
        self.assertNotContains(response, reverse('accounts:mfa_manage'))
        self.assertNotContains(response, 'Two-Factor Authentication')

    def test_staff_profile_keeps_mfa_controls(self):
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Two-Factor Authentication')

    def test_menu_navigation_matches_role(self):
        guest = self.client.get(reverse('menu:index'))
        self.assertContains(guest, reverse('accounts:login'))
        self.assertContains(guest, reverse('accounts:register'))
        self.assertNotContains(guest, 'Staff Login')

        establish_otp_proof(self.client, self.customer)
        customer = self.client.get(reverse('menu:index'))
        self.assertContains(customer, reverse('customers:home'))
        self.assertContains(customer, reverse('accounts:logout'))
        self.assertNotContains(customer, 'href="/dashboard/"')
        self.assertNotContains(customer, 'Staff Login')

        establish_otp_proof(self.client, self.admin)
        admin = self.client.get(reverse('menu:index'))
        self.assertContains(admin, 'href="/dashboard/"')
        self.assertNotContains(admin, 'My Account')

        establish_otp_proof(self.client, self.kitchen)
        kitchen = self.client.get(reverse('menu:index'))
        self.assertContains(kitchen, reverse('kitchen:orders'))
        self.assertNotContains(kitchen, 'href="/dashboard/"')

    def test_login_page_is_role_neutral_and_links_to_registration(self):
        response = self.client.get(reverse('accounts:login'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create an account')
        self.assertContains(response, reverse('accounts:register'))
        self.assertNotContains(response, 'Staff Management Portal')

    def test_conflicting_staff_flag_cannot_access_customer_home(self):
        conflicting = make_user(
            'conflict_staff_customer', password=PASSWORD,
            role='customer', is_staff=True,
        )
        establish_otp_proof(self.client, conflicting)
        response = self.client.get(CUSTOMER_HOME_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('menu:index'))
        menu = self.client.get(reverse('menu:index'))
        self.assertNotContains(menu, reverse('customers:home'))

    def test_superuser_with_customer_role_cannot_access_customer_home(self):
        conflicting = make_user(
            'conflict_super_customer', password=PASSWORD,
            role='customer', is_staff=True, is_superuser=True,
        )
        establish_otp_proof(self.client, conflicting)
        response = self.client.get(CUSTOMER_HOME_URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('menu:index'))
        menu = self.client.get(reverse('menu:index'))
        self.assertContains(menu, reverse('dashboard:index'))
        self.assertNotContains(menu, reverse('customers:home'))

    def test_inactive_customer_cannot_access_customer_home(self):
        inactive = make_user(
            'inactive_home_customer', password=PASSWORD,
            role='customer', is_active=False,
        )
        establish_otp_proof(self.client, inactive)
        response = self.client.get(CUSTOMER_HOME_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)
