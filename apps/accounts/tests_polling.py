"""Tests for marked polling requests (Stage 1 backend).

Two properties are critical and easy to regress:

* an expired session / failed MFA / wrong role must return **JSON** to a
  marked poll (a redirect would hand HTML to a fetch caller), while ordinary
  browser navigation keeps its existing redirect behaviour;
* polling traffic must never refresh the idle timer, but must still be
  subject to the idle expiry check.
"""

import time

from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import CustomUser, StaffMFADevice
from apps.accounts.polling import is_poll_request, POLLING_PATH_PREFIXES


BASELINE_URL = '/orders/api/live/baseline/'
POLL = {'HTTP_X_KDM_POLL': '1'}


class PollRequestDetectionTests(TestCase):

    def test_header_and_allowlisted_path_are_both_required(self):
        factory = RequestFactory()

        marked = factory.get(BASELINE_URL, HTTP_X_KDM_POLL='1')
        unmarked = factory.get(BASELINE_URL)
        ordinary_page = factory.get('/orders/manage/', HTTP_X_KDM_POLL='1')

        self.assertTrue(is_poll_request(marked))
        self.assertFalse(is_poll_request(unmarked))
        self.assertFalse(is_poll_request(ordinary_page))

    def test_allowlist_entries_are_directory_prefixes(self):
        # A bare prefix like '/orders/' would mark every navigation as a poll.
        for prefix in POLLING_PATH_PREFIXES:
            with self.subTest(prefix=prefix):
                self.assertTrue(prefix.endswith('/'))

    def test_chat_polling_paths_are_exact(self):
        factory = RequestFactory()
        approved = (
            '/customers/messages/api/',
            '/messages/manage/api/unread/',
            '/messages/manage/12/api/',
        )
        for path in approved:
            with self.subTest(path=path):
                self.assertTrue(is_poll_request(
                    factory.get(path, HTTP_X_KDM_POLL='1')
                ))
                self.assertFalse(is_poll_request(factory.get(path)))
        rejected = (
            '/customers/messages/api/extra/',
            '/messages/manage/api/unread/extra/',
            '/messages/manage/12/api/extra/',
        )
        for path in rejected:
            with self.subTest(path=path):
                self.assertFalse(is_poll_request(
                    factory.get(path, HTTP_X_KDM_POLL='1')
                ))


class PollAuthenticationJsonTests(TestCase):

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username='poll_http_admin', password='x', role='admin',
        )
        self.client.force_login(self.admin)

    def test_unauthenticated_marked_poll_returns_json_401(self):
        self.client.logout()

        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertIn('/accounts/login/', response.json()['redirect'])

    def test_unauthenticated_unmarked_request_keeps_redirect(self):
        self.client.logout()

        response = self.client.get(BASELINE_URL)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_marked_header_on_an_ordinary_page_keeps_html_behaviour(self):
        self.client.logout()

        response = self.client.get('/dashboard/', **POLL)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_customer_role_marked_poll_returns_json_403(self):
        customer = CustomUser.objects.create_user(
            username='poll_customer', password='x', role='customer',
        )
        self.client.force_login(customer)

        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'forbidden')

    def test_customer_role_unmarked_request_keeps_redirect(self):
        customer = CustomUser.objects.create_user(
            username='poll_customer_2', password='x', role='customer',
        )
        self.client.force_login(customer)

        response = self.client.get(BASELINE_URL)

        self.assertEqual(response.status_code, 302)


class PollIdleTimeoutTests(TestCase):

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username='poll_idle_admin', password='x', role='admin',
        )
        self.client.force_login(self.admin)

    def _backdate(self, minutes):
        session = self.client.session
        session['last_activity'] = time.time() - minutes * 60
        session.save()

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_marked_poll_does_not_refresh_the_idle_timer(self):
        self._backdate(minutes=2)
        stored = self.client.session['last_activity']

        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 200)
        self.assertAlmostEqual(
            self.client.session['last_activity'], stored, delta=1.0,
        )

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_unmarked_request_refreshes_the_idle_timer(self):
        self._backdate(minutes=2)

        response = self.client.get(BASELINE_URL)

        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(
            self.client.session['last_activity'], time.time() - 5,
        )

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=5)
    def test_expired_marked_poll_returns_json_401_and_logs_out(self):
        self._backdate(minutes=6)

        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=5)
    def test_expired_unmarked_request_keeps_redirect(self):
        self._backdate(minutes=6)

        response = self.client.get(BASELINE_URL)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)


class PollMFAJsonTests(TestCase):

    def setUp(self):
        self.admin = CustomUser.objects.create_user(
            username='poll_mfa_admin', password='x', role='admin',
        )
        StaffMFADevice.objects.create(
            user=self.admin,
            secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        self.client.force_login(self.admin)

    def test_unverified_marked_poll_returns_json_403(self):
        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'mfa_required')
        self.assertIn('/accounts/mfa/', response.json()['redirect'])

    def test_unverified_unmarked_request_keeps_redirect(self):
        response = self.client.get(BASELINE_URL)

        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/mfa/', response.url)

    def test_unverified_unmarked_request_keeps_the_exact_next_path(self):
        response = self.client.get('/orders/manage/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('next=/orders/manage/', response.url)

    def test_marked_poll_mfa_redirect_targets_the_originating_page(self):
        response = self.client.get(
            BASELINE_URL,
            HTTP_REFERER='http://testserver/orders/manage/',
            **POLL,
        )

        self.assertEqual(response.status_code, 403)
        redirect = response.json()['redirect']
        self.assertIn('/accounts/mfa/', redirect)
        self.assertIn('next=/orders/manage/', redirect)
        self.assertNotIn('api/live', redirect)

    def test_marked_poll_without_usable_referer_falls_back_to_root(self):
        response = self.client.get(BASELINE_URL, **POLL)

        self.assertEqual(response.status_code, 403)
        redirect = response.json()['redirect']
        self.assertIn('next=/', redirect)
        self.assertNotIn('api/live', redirect)
