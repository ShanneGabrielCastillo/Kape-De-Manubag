"""Phase 7 Step 4 — customer session-expiry warning backend tests."""

import time
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.sessions.backends.db import SessionStore
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.middleware import LAST_ACTIVITY_KEY
from apps.accounts.models import CustomUser, StaffMFADevice
from apps.accounts.otp_test_support import establish_otp_proof
from apps.accounts.session_status import get_session_expiry_status
from apps.menu.models import Category, Product
from apps.orders.models import Cart, CartItem, Order

PASSWORD = 'kdm-session-warning-pass-1'
JSON_HEADERS = {
    'HTTP_ACCEPT': 'application/json',
    'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest',
}
POLL_HEADERS = {**JSON_HEADERS, 'HTTP_X_KDM_POLL': '1'}


def _uid():
    return uuid.uuid4().hex[:8]


def _user(role='customer', **extra):
    username = f'sw_{role}_{_uid()}'
    return CustomUser.objects.create_user(
        username=username,
        password=PASSWORD,
        role=role,
        email=f'{username}@example.com',
        **extra,
    )


def _seed_cart(client):
    category = Category.objects.create(
        name=f'SWCat {_uid()}', slug=f'swcat-{_uid()}',
    )
    product = Product.objects.create(
        category=category,
        name=f'SWProd {_uid()}',
        price=Decimal('50.00'),
        stock_quantity=20,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
        takeout_packaging_fee=Decimal('0.00'),
    )
    session = client.session
    session['_seed'] = 'x'
    session.save()
    cart, _ = Cart.objects.get_or_create(session_key=session.session_key)
    CartItem.objects.create(
        cart=cart,
        product=product,
        size='none',
        quantity=1,
        unit_price=product.get_price_for_size('none'),
    )
    return cart


def _session_store(**values):
    session = SessionStore()
    for key, value in values.items():
        session[key] = value
    session.save()
    return session


def _context(response):
    merged = {}
    for layer in response.context:
        if hasattr(layer, 'flatten'):
            merged.update(layer.flatten())
        else:
            try:
                merged.update(layer)
            except (TypeError, ValueError):
                pass
    return merged


class SessionDeadlineHelperTests(TestCase):
    NOW = 1700000000.0

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=30,
        SESSION_COOKIE_AGE=86400,
        SESSION_WARNING_SECONDS=120,
    )
    def test_idle_deadline_is_calculated_from_last_activity(self):
        session = _session_store(**{LAST_ACTIVITY_KEY: self.NOW - 600})
        data = get_session_expiry_status(None, session=session, now=self.NOW)
        self.assertEqual(data, {
            'server_time': int(round(self.NOW * 1000)),
            'expires_at': int(round((self.NOW - 600 + 1800) * 1000)),
            'warning_seconds': 120,
        })

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=30,
        SESSION_COOKIE_AGE=60,
        SESSION_WARNING_SECONDS=120,
    )
    def test_earlier_session_backend_expiry_is_selected(self):
        session = _session_store(**{LAST_ACTIVITY_KEY: self.NOW - 600})
        data = get_session_expiry_status(None, session=session, now=self.NOW)
        self.assertEqual(
            data['expires_at'], int(round((self.NOW + 60) * 1000)),
        )

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=30,
        SESSION_COOKIE_AGE=86400,
        SESSION_WARNING_SECONDS=120,
    )
    def test_earlier_idle_deadline_is_selected(self):
        session = _session_store(**{LAST_ACTIVITY_KEY: self.NOW - 600})
        data = get_session_expiry_status(None, session=session, now=self.NOW)
        self.assertEqual(
            data['expires_at'], int(round((self.NOW + 1200) * 1000)),
        )

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=0,
        SESSION_COOKIE_AGE=3600,
        SESSION_WARNING_SECONDS=120,
    )
    def test_disabled_idle_timeout_uses_session_backend_expiry(self):
        session = _session_store(**{LAST_ACTIVITY_KEY: self.NOW - 999999})
        data = get_session_expiry_status(None, session=session, now=self.NOW)
        self.assertEqual(
            data['expires_at'], int(round((self.NOW + 3600) * 1000)),
        )

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=30,
        SESSION_COOKIE_AGE=600,
        SESSION_WARNING_SECONDS=120,
    )
    def test_missing_or_invalid_last_activity_falls_back_safely(self):
        for value in (None, 'not-a-number', {'bad': 1}, True, float('nan')):
            with self.subTest(value=value):
                session = SessionStore()
                if value is not None:
                    session[LAST_ACTIVITY_KEY] = value
                session.save()
                data = get_session_expiry_status(
                    None, session=session, now=self.NOW,
                )
                self.assertEqual(
                    data['expires_at'], int(round((self.NOW + 600) * 1000)),
                )

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=0)
    def test_no_reliable_deadline_returns_none(self):
        session = SessionStore()
        session.set_expiry(0)  # expires at browser close; no absolute deadline
        session.save()
        self.assertIsNone(
            get_session_expiry_status(None, session=session, now=self.NOW),
        )

    @override_settings(
        SESSION_IDLE_TIMEOUT_MINUTES=30,
        SESSION_COOKIE_AGE=86400,
        SESSION_WARNING_SECONDS=120,
    )
    def test_helper_does_not_modify_or_save_the_session(self):
        session = _session_store(**{LAST_ACTIVITY_KEY: self.NOW - 600})
        before = dict(session)
        before_modified = session.modified
        with mock.patch.object(session, 'save') as save_mock:
            data = get_session_expiry_status(
                None, session=session, now=self.NOW,
            )
        self.assertIsNotNone(data)
        save_mock.assert_not_called()
        self.assertEqual(dict(session), before)
        self.assertEqual(session.modified, before_modified)
        self.assertNotIn('session_key', data)
        self.assertNotIn('csrf', str(data).lower())


class CustomerSessionWarningTemplateTests(TestCase):
    def setUp(self):
        self.customer = _user('customer')
        self.admin = _user('admin', is_staff=True, is_superuser=True)

    def test_authenticated_customer_receives_warning_data(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-session-warning')
        self.assertContains(response, reverse('customers:session_status'))
        self.assertContains(response, reverse('customers:session_continue'))
        context = _context(response)
        data = context['customer_session_status']
        self.assertEqual(
            set(data.keys()), {'server_time', 'expires_at', 'warning_seconds'},
        )
        self.assertEqual(data['warning_seconds'], 120)

    def test_customer_cart_and_checkout_pages_receive_warning(self):
        establish_otp_proof(self.client, self.customer)
        _seed_cart(self.client)
        for url in (reverse('orders:cart'), reverse('orders:checkout')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-session-warning')

    def test_staff_receives_staff_warning_not_customer_data(self):
        establish_otp_proof(self.client, self.admin)
        for url in (reverse('dashboard:index'), reverse('menu:index')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-session-warning')
                self.assertContains(
                    response, reverse('accounts:staff_session_status'),
                )
                self.assertContains(
                    response, reverse('accounts:staff_session_continue'),
                )
                context = _context(response)
                self.assertIn('staff_session_status', context)
                self.assertNotIn('customer_session_status', context)

    def test_anonymous_menu_has_no_warning_data(self):
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-session-warning')
        self.assertNotIn(
            'customer_session_status', _context(response),
        )

    def test_guest_checkout_has_no_warning_data(self):
        _seed_cart(self.client)
        response = self.client.get(reverse('orders:checkout'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-session-warning')
        self.assertNotIn(
            'customer_session_status', _context(response),
        )

    def test_token_pages_do_not_receive_or_display_warning_data(self):
        order = Order.objects.create(
            customer=self.customer,
            customer_name='Token Customer',
            order_type='takeout',
            status='awaiting_payment',
            payment_method='cash',
        )
        establish_otp_proof(self.client, self.customer)
        urls = (
            reverse('orders:payment_waiting', args=[order.tracking_token]),
            reverse('orders:order_tracker', args=[order.tracking_token]),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'data-session-warning')
                self.assertNotIn(
                    'customer_session_status', _context(response),
                )


class CustomerSessionStatusEndpointTests(TestCase):
    def setUp(self):
        self.customer = _user('customer')
        self.admin = _user('admin', is_staff=True, is_superuser=True)
        self.url = reverse('customers:session_status')

    def _backdate(self, seconds):
        session = self.client.session
        stored = time.time() - seconds
        session[LAST_ACTIVITY_KEY] = stored
        session.save()
        return stored

    def test_customer_get_returns_safe_deadline_and_no_store(self):
        establish_otp_proof(self.client, self.customer)
        old_activity = self._backdate(300)
        response = self.client.get(self.url, **POLL_HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()
        self.assertEqual(
            set(data.keys()), {'server_time', 'expires_at', 'warning_seconds'},
        )
        self.assertEqual(data['warning_seconds'], 120)
        self.assertLessEqual(
            data['expires_at'] - data['server_time'], 1800 * 1000,
        )
        session_key = self.client.session.session_key
        self.assertNotIn(session_key, response.content.decode())
        self.assertEqual(
            self.client.session[LAST_ACTIVITY_KEY], old_activity,
        )

    def test_status_get_does_not_slide_idle_timeout_even_unmarked(self):
        establish_otp_proof(self.client, self.customer)
        old_activity = self._backdate(300)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.session[LAST_ACTIVITY_KEY], old_activity,
        )

    def test_post_is_rejected(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 405)

    def test_anonymous_access_returns_json_401(self):
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_staff_access_is_rejected(self):
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'forbidden')

    def test_expired_session_returns_json_401_and_stays_logged_out(self):
        establish_otp_proof(self.client, self.customer)
        self._backdate(31 * 60)
        response = self.client.get(self.url, **POLL_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_expired_status_check_does_not_revive_session(self):
        establish_otp_proof(self.client, self.customer)
        self._backdate(31 * 60)
        self.client.get(self.url, **POLL_HEADERS)
        response = self.client.get(self.url, **POLL_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertNotIn('_auth_user_id', self.client.session)


class CustomerSessionContinueEndpointTests(TestCase):
    def setUp(self):
        self.customer = _user('customer')
        self.admin = _user('admin', is_staff=True, is_superuser=True)
        self.url = reverse('customers:session_continue')

    def _backdate(self, seconds):
        session = self.client.session
        stored = time.time() - seconds
        session[LAST_ACTIVITY_KEY] = stored
        session.save()
        return stored

    def test_valid_customer_post_updates_activity_and_returns_new_expiry(self):
        establish_otp_proof(self.client, self.customer)
        old_activity = self._backdate(600)
        before = time.time()
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()
        self.assertEqual(
            set(data.keys()), {'server_time', 'expires_at', 'warning_seconds'},
        )
        stored = self.client.session[LAST_ACTIVITY_KEY]
        self.assertGreater(stored, old_activity)
        self.assertGreaterEqual(stored, before - 1)
        expected_expiry = data['server_time'] + 1800 * 1000
        self.assertLess(abs(data['expires_at'] - expected_expiry), 5000)
        session_key = self.client.session.session_key
        raw = response.content.decode()
        self.assertNotIn(session_key, raw)
        self.assertNotIn('csrftoken', raw)

    def test_successful_continuation_renews_database_session_expiry(self):
        from django.contrib.sessions.models import Session

        establish_otp_proof(self.client, self.customer)
        self._backdate(600)
        self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        session = Session.objects.get(
            session_key=self.client.session.session_key,
        )
        self.assertGreater(
            session.expire_date,
            timezone.now() + timedelta(hours=23),
        )

    def test_csrf_is_enforced(self):
        strict = Client(enforce_csrf_checks=True)
        establish_otp_proof(strict, self.customer)
        rejected = strict.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(rejected.status_code, 403)

        page = strict.get(reverse('accounts:profile'))
        self.assertEqual(page.status_code, 200)
        token = strict.cookies['csrftoken'].value
        accepted = strict.post(
            self.url, data='{}', content_type='application/json',
            HTTP_X_CSRFTOKEN=token, **JSON_HEADERS,
        )
        self.assertEqual(accepted.status_code, 200)

    def test_get_is_rejected(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 405)

    def test_anonymous_access_is_rejected(self):
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')

    def test_staff_access_is_rejected(self):
        establish_otp_proof(self.client, self.admin)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'forbidden')

    def test_expired_session_cannot_be_revived(self):
        establish_otp_proof(self.client, self.customer)
        self._backdate(31 * 60)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_duplicate_requests_have_no_unexpected_side_effects(self):
        establish_otp_proof(self.client, self.customer)
        self._backdate(600)
        first = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        second = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertIn('_auth_user_id', self.client.session)
        self.assertGreaterEqual(
            self.client.session[LAST_ACTIVITY_KEY],
            first.json()['server_time'] / 1000 - 1,
        )
        keys = set(self.client.session.keys())
        self.assertTrue({
            '_auth_user_id', '_auth_user_backend', '_auth_user_hash',
            LAST_ACTIVITY_KEY,
        }.issubset(keys))


class SessionWarningRegressionTests(TestCase):
    def setUp(self):
        self.customer = _user('customer')
        self.admin = _user('admin', is_staff=True, is_superuser=True)

    def _backdate(self, client, seconds):
        session = client.session
        session[LAST_ACTIVITY_KEY] = time.time() - seconds
        session.save()

    def test_existing_idle_timeout_redirect_is_unchanged_for_staff(self):
        establish_otp_proof(self.client, self.admin)
        self._backdate(self.client, 31 * 60)
        response = self.client.get(reverse('dashboard:index'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('accounts:login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_existing_idle_timeout_redirect_is_unchanged_for_customer(self):
        establish_otp_proof(self.client, self.customer)
        self._backdate(self.client, 31 * 60)
        response = self.client.get(reverse('customers:home'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('accounts:login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_customer_authorization_is_unchanged(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('dashboard:index'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('menu:index'))

        establish_otp_proof(self.client, self.admin)
        response = self.client.get(reverse('customers:home'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('menu:index'))

    def test_email_otp_proof_satisfies_mfa_gate_for_staff(self):
        StaffMFADevice.objects.create(
            user=self.admin,
            secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(reverse('dashboard:index'))
        self.assertEqual(response.status_code, 200)

    def test_guest_checkout_remains_functional(self):
        _seed_cart(self.client)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Guest Warning Test',
            'order_type': 'takeout',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.customer_name, 'Guest Warning Test')
        self.assertIsNone(order.customer_id)


class StaffSessionWarningContextTests(TestCase):
    def setUp(self):
        self.cashier = _user('cashier')
        self.admin = _user('admin', is_staff=True, is_superuser=True)
        self.owner = _user('customer', is_staff=True, is_superuser=True)
        self.kitchen = _user('kitchen_staff')
        self.customer = _user('customer')

    def test_cashier_admin_and_owner_receive_staff_warning_context(self):
        for user in (self.cashier, self.admin, self.owner):
            with self.subTest(role=user.role, is_superuser=user.is_superuser):
                establish_otp_proof(self.client, user)
                response = self.client.get(reverse('dashboard:index'))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-session-warning')
                self.assertContains(
                    response, reverse('accounts:staff_session_status'),
                )
                context = _context(response)
                staff = context['staff_session_status']
                self.assertEqual(
                    set(staff.keys()),
                    {'server_time', 'expires_at', 'warning_seconds'},
                )
                self.assertEqual(staff['warning_seconds'], 120)
                self.assertNotIn('customer_session_status', context)

    def test_staff_pages_show_staff_warning(self):
        establish_otp_proof(self.client, self.admin)
        urls = (
            reverse('dashboard:index'),
            reverse('orders:order_list'),
            reverse('orders:pos'),
            reverse('inventory:ingredient_list'),
            reverse('finance:index'),
            reverse('reports:index'),
            reverse('messaging:inbox'),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-session-warning')
                self.assertContains(
                    response, reverse('accounts:staff_session_status'),
                )
                self.assertIn('staff_session_status', _context(response))

    def test_kitchen_staff_does_not_receive_staff_warning_context(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(reverse('kitchen:orders'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-session-warning')
        context = _context(response)
        self.assertNotIn('staff_session_status', context)
        self.assertNotIn('customer_session_status', context)

    def test_customer_does_not_receive_staff_warning_context(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-session-warning')
        self.assertContains(
            response, reverse('customers:session_status'),
        )
        self.assertNotContains(
            response, reverse('accounts:staff_session_status'),
        )
        context = _context(response)
        self.assertIn('customer_session_status', context)
        self.assertNotIn('staff_session_status', context)

    def test_guest_receives_no_warning_context(self):
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-session-warning')
        context = _context(response)
        self.assertNotIn('customer_session_status', context)
        self.assertNotIn('staff_session_status', context)


class StaffSessionStatusEndpointTests(TestCase):
    def setUp(self):
        self.cashier = _user('cashier')
        self.admin = _user('admin', is_staff=True, is_superuser=True)
        self.owner = _user('customer', is_staff=True, is_superuser=True)
        self.kitchen = _user('kitchen_staff')
        self.customer = _user('customer')
        self.url = reverse('accounts:staff_session_status')

    def _backdate(self, seconds):
        session = self.client.session
        stored = time.time() - seconds
        session[LAST_ACTIVITY_KEY] = stored
        session.save()
        return stored

    def test_authorized_staff_get_safe_deadline_and_no_store(self):
        for user in (self.cashier, self.admin, self.owner):
            with self.subTest(role=user.role, is_superuser=user.is_superuser):
                establish_otp_proof(self.client, user)
                self._backdate(300)
                response = self.client.get(self.url, **POLL_HEADERS)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Cache-Control'], 'no-store')
                data = response.json()
                self.assertEqual(
                    set(data.keys()),
                    {'server_time', 'expires_at', 'warning_seconds'},
                )
                self.assertEqual(data['warning_seconds'], 120)
                session_key = self.client.session.session_key
                self.assertNotIn(
                    session_key, response.content.decode(),
                )

    def test_status_get_does_not_slide_idle_timeout_even_unmarked(self):
        establish_otp_proof(self.client, self.cashier)
        old_activity = self._backdate(300)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.session[LAST_ACTIVITY_KEY], old_activity,
        )

    def test_post_is_rejected(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 405)

    def test_anonymous_access_returns_json_401(self):
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_kitchen_customer_and_deactivated_staff_are_rejected(self):
        for user in (self.kitchen, self.customer):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
                response = self.client.get(self.url, **JSON_HEADERS)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()['error'], 'forbidden')

        inactive = _user('cashier', is_active=False)
        establish_otp_proof(self.client, inactive)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_expired_session_returns_json_401_and_stays_logged_out(self):
        establish_otp_proof(self.client, self.cashier)
        self._backdate(31 * 60)
        response = self.client.get(self.url, **POLL_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_expired_status_check_does_not_revive_session(self):
        establish_otp_proof(self.client, self.cashier)
        self._backdate(31 * 60)
        self.client.get(self.url, **POLL_HEADERS)
        response = self.client.get(self.url, **POLL_HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_non_json_unauthorized_requests_do_not_update_session(self):
        # Guest: redirect to login, no authenticated session or activity key.
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn(LAST_ACTIVITY_KEY, self.client.session)

        # Customers and kitchen staff: redirect to menu without changing the
        # stored activity timestamp (the status path never slides the timer).
        for user in (self.customer, self.kitchen):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
                old_activity = self._backdate(300)
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('menu:index'))
                self.assertEqual(
                    self.client.session[LAST_ACTIVITY_KEY], old_activity,
                )


class StaffSessionContinueEndpointTests(TestCase):
    def setUp(self):
        self.cashier = _user('cashier')
        self.admin = _user('admin', is_staff=True, is_superuser=True)
        self.owner = _user('customer', is_staff=True, is_superuser=True)
        self.kitchen = _user('kitchen_staff')
        self.customer = _user('customer')
        self.url = reverse('accounts:staff_session_continue')

    def _backdate(self, seconds):
        session = self.client.session
        stored = time.time() - seconds
        session[LAST_ACTIVITY_KEY] = stored
        session.save()
        return stored

    def test_authorized_staff_post_updates_activity_and_returns_new_expiry(self):
        for user in (self.cashier, self.admin, self.owner):
            with self.subTest(role=user.role, is_superuser=user.is_superuser):
                establish_otp_proof(self.client, user)
                old_activity = self._backdate(600)
                before = time.time()
                response = self.client.post(
                    self.url, data='{}', content_type='application/json',
                    **JSON_HEADERS,
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Cache-Control'], 'no-store')
                data = response.json()
                self.assertEqual(
                    set(data.keys()),
                    {'server_time', 'expires_at', 'warning_seconds'},
                )
                stored = self.client.session[LAST_ACTIVITY_KEY]
                self.assertGreater(stored, old_activity)
                self.assertGreaterEqual(stored, before - 1)
                self.assertLess(
                    abs(data['expires_at'] - (
                        data['server_time'] + 1800 * 1000
                    )),
                    5000,
                )
                raw = response.content.decode()
                session_key = self.client.session.session_key
                self.assertNotIn(session_key, raw)
                self.assertNotIn('csrftoken', raw)

    def test_successful_continuation_renews_database_session_expiry(self):
        from django.contrib.sessions.models import Session

        establish_otp_proof(self.client, self.cashier)
        self._backdate(600)
        self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        session = Session.objects.get(
            session_key=self.client.session.session_key,
        )
        self.assertGreater(
            session.expire_date,
            timezone.now() + timedelta(hours=23),
        )

    def test_csrf_is_enforced(self):
        strict = Client(enforce_csrf_checks=True)
        establish_otp_proof(strict, self.cashier)
        rejected = strict.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(rejected.status_code, 403)

        page = strict.get(reverse('accounts:profile'))
        self.assertEqual(page.status_code, 200)
        token = strict.cookies['csrftoken'].value
        accepted = strict.post(
            self.url, data='{}', content_type='application/json',
            HTTP_X_CSRFTOKEN=token, **JSON_HEADERS,
        )
        self.assertEqual(accepted.status_code, 200)

    def test_get_is_rejected(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(self.url, **JSON_HEADERS)
        self.assertEqual(response.status_code, 405)

    def test_anonymous_access_is_rejected(self):
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')

    def test_kitchen_and_customer_are_rejected(self):
        for user in (self.kitchen, self.customer):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
                response = self.client.post(
                    self.url, data='{}', content_type='application/json',
                    **JSON_HEADERS,
                )
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()['error'], 'forbidden')

    def test_deactivated_staff_cannot_continue_session(self):
        inactive = _user('cashier', is_active=False)
        establish_otp_proof(self.client, inactive)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_expired_session_cannot_be_revived(self):
        establish_otp_proof(self.client, self.cashier)
        self._backdate(31 * 60)
        response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_email_otp_proof_satisfies_mfa_for_staff_session_endpoints(self):
        StaffMFADevice.objects.create(
            user=self.cashier,
            secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.cashier)
        status_response = self.client.get(
            reverse('accounts:staff_session_status'), **JSON_HEADERS,
        )
        self.assertEqual(status_response.status_code, 200)
        self.assertNotIn('mfa_required', status_response.json())
        continue_response = self.client.post(
            self.url, data='{}', content_type='application/json',
            **JSON_HEADERS,
        )
        self.assertEqual(continue_response.status_code, 200)
        self.assertNotIn('mfa_required', continue_response.json())

    def test_customer_authorization_remains_unchanged(self):
        establish_otp_proof(self.client, self.customer)
        self.assertEqual(
            self.client.get(reverse('dashboard:index')).status_code, 302,
        )
        establish_otp_proof(self.client, self.cashier)
        self.assertEqual(
            self.client.get(reverse('customers:home')).status_code, 302,
        )

    def test_non_json_unauthorized_requests_do_not_update_session(self):
        # Guest: redirect to login, no authenticated session or activity key.
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response.url)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn(LAST_ACTIVITY_KEY, self.client.session)

        # Customers and kitchen staff: redirect to menu.  The activity value is
        # recent (inside the 60-second step), so the idle middleware does not
        # slide it; the continuation view must not update it either.
        for user in (self.customer, self.kitchen):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
                old_activity = self._backdate(5)
                response = self.client.post(self.url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('menu:index'))
                self.assertEqual(
                    self.client.session[LAST_ACTIVITY_KEY], old_activity,
                )
