"""Guest cart must survive customer registration and login (Phase 1)."""
from unittest import mock

from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import (
    CapturedEmailTransport, login_with_email_otp, make_user,
)
from apps.menu.models import Category, Product
from apps.orders.cart import (
    GUEST_CART_RECOVERY_KEY, preserve_guest_cart_after_login,
)
from apps.orders.models import Cart, CartItem, Order

PASSWORD = 'kdm-cart-pass-123'


class GuestCartPreservationTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Drinks', slug='drinks')
        self.product = Product.objects.create(
            category=self.category,
            name='Iced Coffee',
            price='60.00',
            stock_quantity=10,
            inventory_tracking_mode='legacy',
        )

    def _guest_cart(self, quantity=2):
        session = self.client.session
        session['_seed'] = 'x'  # force the session to exist and save
        cart = Cart.objects.create(session_key=session.session_key)
        CartItem.objects.create(
            cart=cart,
            product=self.product,
            size='none',
            quantity=quantity,
            unit_price=60,
        )
        return session.session_key, cart

    def _assert_cart_for_current_session(self, old_key, expected_quantity=2):
        new_key = self.client.session.session_key
        self.assertNotEqual(new_key, old_key)
        self.assertFalse(Cart.objects.filter(session_key=old_key).exists())
        cart = Cart.objects.get(session_key=new_key)
        items = list(cart.cart_items.all())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].product, self.product)
        self.assertEqual(items[0].size, 'none')
        self.assertEqual(items[0].quantity, expected_quantity)
        return cart

    def _register_with_otp(self, username, email, *, preserve_patch=None):
        data = {
            'username': username,
            'first_name': 'Cart',
            'last_name': 'Customer',
            'email': email,
            'password1': PASSWORD,
            'password2': PASSWORD,
        }
        capture = CapturedEmailTransport()
        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            side_effect=capture,
        ):
            response = self.client.post('/accounts/register/', data)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, '/accounts/email-otp/verify/')
            self.assertNotIn(SESSION_KEY, self.client.session)
            if preserve_patch is not None:
                with preserve_patch:
                    response = self.client.post(
                        '/accounts/email-otp/verify/',
                        {'otp': capture.last_otp},
                    )
            else:
                response = self.client.post(
                    '/accounts/email-otp/verify/',
                    {'otp': capture.last_otp},
                )
        return response

    def test_guest_cart_survives_customer_registration(self):
        old_key, _ = self._guest_cart(quantity=2)
        response = self._register_with_otp(
            'cart_customer', 'cart.customer@example.com',
        )
        self.assertRedirects(response, reverse('menu:index'))
        self.assertIn(SESSION_KEY, self.client.session)
        self._assert_cart_for_current_session(old_key, expected_quantity=2)

    def test_guest_cart_survives_existing_customer_login(self):
        customer = make_user('cart_login', password=PASSWORD)
        old_key, _ = self._guest_cart(quantity=2)
        response = login_with_email_otp(
            self.client, customer, password=PASSWORD,
        )
        self.assertRedirects(response, reverse('menu:index'))
        self._assert_cart_for_current_session(old_key, expected_quantity=2)

    def test_preserved_cart_is_usable_for_checkout(self):
        customer = make_user('cart_checkout', password=PASSWORD)
        old_key, _ = self._guest_cart(quantity=2)
        login_with_email_otp(self.client, customer, password=PASSWORD)
        cart = self._assert_cart_for_current_session(old_key, expected_quantity=2)
        self.assertEqual(cart.item_count, 2)

        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Cart Customer',
            'order_type': 'dine_in',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(CartItem.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)

    def test_merge_existing_cart_does_not_duplicate_items(self):
        factory = RequestFactory()
        request = factory.get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.create()
        old_key = request.session.session_key
        old_cart = Cart.objects.create(session_key=old_key)
        CartItem.objects.create(
            cart=old_cart, product=self.product, size='none',
            quantity=2, unit_price=60,
        )

        request.session.cycle_key()
        new_key = request.session.session_key
        self.assertNotEqual(new_key, old_key)
        new_cart = Cart.objects.create(session_key=new_key)
        CartItem.objects.create(
            cart=new_cart, product=self.product, size='none',
            quantity=1, unit_price=60,
        )

        preserve_guest_cart_after_login(request, old_key)

        self.assertFalse(Cart.objects.filter(session_key=old_key).exists())
        self.assertEqual(Cart.objects.filter(session_key=new_key).count(), 1)
        items = list(CartItem.objects.filter(cart=new_cart))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].quantity, 3)

    def test_merge_keeps_different_sizes_as_separate_items(self):
        factory = RequestFactory()
        request = factory.get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.create()
        old_key = request.session.session_key
        old_cart = Cart.objects.create(session_key=old_key)
        CartItem.objects.create(
            cart=old_cart, product=self.product, size='small',
            quantity=1, unit_price=50,
        )

        request.session.cycle_key()
        new_key = request.session.session_key
        new_cart = Cart.objects.create(session_key=new_key)
        CartItem.objects.create(
            cart=new_cart, product=self.product, size='none',
            quantity=2, unit_price=60,
        )

        preserve_guest_cart_after_login(request, old_key)

        self.assertEqual(
            CartItem.objects.filter(cart=new_cart).count(), 2,
        )
        self.assertEqual(
            CartItem.objects.get(cart=new_cart, size='none').quantity, 2,
        )
        self.assertEqual(
            CartItem.objects.get(cart=new_cart, size='small').quantity, 1,
        )

    def test_merge_rollback_keeps_original_and_target_carts_unchanged(self):
        factory = RequestFactory()
        request = factory.get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request.session.create()
        old_key = request.session.session_key
        old_cart = Cart.objects.create(session_key=old_key)
        CartItem.objects.create(
            cart=old_cart, product=self.product, size='none',
            quantity=2, unit_price=60,
        )

        request.session.cycle_key()
        new_key = request.session.session_key
        new_cart = Cart.objects.create(session_key=new_key)
        CartItem.objects.create(
            cart=new_cart, product=self.product, size='none',
            quantity=1, unit_price=60,
        )

        with mock.patch.object(Cart, 'delete', side_effect=RuntimeError('merge failed')):
            with self.assertRaises(RuntimeError):
                preserve_guest_cart_after_login(request, old_key)

        old_cart.refresh_from_db()
        self.assertEqual(old_cart.session_key, old_key)
        self.assertEqual(old_cart.cart_items.get().quantity, 2)
        self.assertEqual(new_cart.cart_items.get().quantity, 1)

    def test_login_survives_cart_recovery_failure_and_retries(self):
        customer = make_user('cart_recover_login', password=PASSWORD)
        old_key, old_cart = self._guest_cart(quantity=2)

        capture = CapturedEmailTransport()
        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            side_effect=capture,
        ):
            response = self.client.post(reverse('accounts:login'), {
                'username': customer.username,
                'password': PASSWORD,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/accounts/email-otp/verify/')
        self.assertNotIn(SESSION_KEY, self.client.session)

        with mock.patch(
            'apps.accounts.views.preserve_guest_cart_after_login',
            side_effect=RuntimeError('merge failed'),
        ):
            response = self.client.post(
                '/accounts/email-otp/verify/', {'otp': capture.last_otp},
            )

        self.assertRedirects(
            response, reverse('menu:index'), fetch_redirect_response=False,
        )
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(
            self.client.session[GUEST_CART_RECOVERY_KEY], old_key,
        )
        self.assertTrue(Cart.objects.filter(pk=old_cart.pk, session_key=old_key).exists())

        # Visiting the menu triggers the queued recovery through the cart
        # context processor; the original cart must move to the new session.
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self._assert_cart_for_current_session(old_key, expected_quantity=2)
        self.assertNotIn(GUEST_CART_RECOVERY_KEY, self.client.session)

    def test_registration_survives_cart_recovery_failure_without_duplicate_user(self):
        old_key, old_cart = self._guest_cart(quantity=2)
        data = {
            'username': 'cart_recover_register',
            'first_name': 'Cart',
            'last_name': 'Customer',
            'email': 'cart.recover.register@example.com',
            'password1': PASSWORD,
            'password2': PASSWORD,
        }
        preserve_patch = mock.patch(
            'apps.accounts.views.preserve_guest_cart_after_login',
            side_effect=RuntimeError('merge failed'),
        )
        response = self._register_with_otp(
            'cart_recover_register',
            'cart.recover.register@example.com',
            preserve_patch=preserve_patch,
        )

        self.assertRedirects(
            response, reverse('menu:index'), fetch_redirect_response=False,
        )
        self.assertEqual(
            CustomUser.objects.filter(username='cart_recover_register').count(), 1,
        )
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(
            self.client.session[GUEST_CART_RECOVERY_KEY], old_key,
        )
        self.assertTrue(Cart.objects.filter(pk=old_cart.pk, session_key=old_key).exists())

        # A retry cannot duplicate the account because the session is now
        # authenticated; opening the cart restores the original guest cart.
        retry = self.client.post('/accounts/register/', data)
        self.assertEqual(retry.status_code, 302)
        self.assertEqual(
            CustomUser.objects.filter(username='cart_recover_register').count(), 1,
        )
        response = self.client.get(reverse('orders:cart'))
        self.assertEqual(response.status_code, 200)
        self._assert_cart_for_current_session(old_key, expected_quantity=2)
        self.assertNotIn(GUEST_CART_RECOVERY_KEY, self.client.session)
