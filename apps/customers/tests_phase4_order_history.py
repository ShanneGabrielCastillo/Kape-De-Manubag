"""Phase 4 tests: customer order history and checkout ownership.

Covers ownership assignment (customer, guest, staff, POS) and the read-only
customer order history pages.
"""
import json
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.menu.models import Category, Product
from apps.orders.models import Cart, CartItem, Order, OrderItem
from apps.orders.services import create_order_item

User = get_user_model()

PASSWORD = 'phase4-order-test-pass-1'


def _uid():
    return uuid.uuid4().hex[:8]


def _category():
    return Category.objects.create(name=f'P4Cat {_uid()}', slug=f'p4cat-{_uid()}')


def _product(name=None):
    return Product.objects.create(
        category=_category(),
        name=name or f'P4Prod {_uid()}',
        price=Decimal('50.00'),
        stock_quantity=20,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
        takeout_packaging_fee=Decimal('0.00'),
    )


def _customer(username=None, email=None):
    uid = _uid()
    username = username or f'p4cust_{uid}'
    email = email or f'{username}@example.com'
    return User.objects.create_user(
        username=username, password=PASSWORD, role='customer', email=email,
    )


def _admin(username=None):
    uid = _uid()
    username = username or f'p4admin_{uid}'
    return User.objects.create_superuser(
        username=username, password=PASSWORD, role='admin',
        email=f'{username}@example.com',
    )


def _cashier(username=None):
    uid = _uid()
    username = username or f'p4cashier_{uid}'
    return User.objects.create_user(
        username=username, password=PASSWORD, role='cashier',
        email=f'{username}@example.com',
    )


def _seed_cart(client, product, quantity=1):
    session = client.session
    session['_seed'] = 'x'
    session.save()
    cart, _ = Cart.objects.get_or_create(session_key=session.session_key)
    cart.cart_items.all().delete()
    CartItem.objects.create(
        cart=cart, product=product, size='none',
        quantity=quantity, unit_price=product.get_price_for_size('none'),
    )
    return cart


CHECKOUT_DATA = {
    'customer_name': 'Order Customer',
    'order_type': 'takeout',
    'payment_method': 'cash',
}


def _post_checkout(client, **overrides):
    data = {**CHECKOUT_DATA, **overrides}
    return client.post(reverse('orders:checkout'), data)


def _order(customer=None, *, number=None, **kwargs):
    defaults = {
        'customer_name': 'Snapshot Person',
        'order_type': 'takeout',
        'status': 'awaiting_payment',
        'payment_method': 'cash',
    }
    if number:
        defaults['order_number'] = number
    defaults.update(kwargs)
    return Order.objects.create(customer=customer, **defaults)


# ---------------------------------------------------------------------------
# Checkout ownership assignment
# ---------------------------------------------------------------------------

class CheckoutOwnershipTests(TestCase):
    def setUp(self):
        self.product = _product()

    def test_authenticated_customer_checkout_assigns_ownership(self):
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(self.client)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.customer_id, customer.pk)

    def test_guest_checkout_creates_unowned_order(self):
        _seed_cart(self.client, self.product)
        response = _post_checkout(self.client)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertIsNone(order.customer_id)

    def test_admin_checkout_creates_unowned_order(self):
        admin = _admin()
        establish_otp_proof(self.client, admin)
        _seed_cart(self.client, self.product)
        response = _post_checkout(self.client)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertIsNone(order.customer_id)

    def test_cashier_checkout_creates_unowned_order(self):
        cashier = _cashier()
        establish_otp_proof(self.client, cashier)
        _seed_cart(self.client, self.product)
        response = _post_checkout(self.client)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertIsNone(order.customer_id)

    def test_duplicate_request_token_replay_does_not_change_ownership(self):
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        token = 'phase4-duplicate-token-' + _uid()
        first = _post_checkout(self.client, request_token=token)
        self.assertEqual(first.status_code, 302)
        order = Order.objects.get()
        original_customer_id = order.customer_id
        self.assertEqual(original_customer_id, customer.pk)

        # Replay the same token as a different (guest) client.
        self.client.logout()
        _seed_cart(self.client, self.product)
        replay = _post_checkout(self.client, request_token=token)
        self.assertEqual(replay.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.customer_id, original_customer_id)

    def test_pos_order_remains_unowned(self):
        admin = _admin()
        establish_otp_proof(self.client, admin)
        response = self.client.post(
            reverse('orders:create_pos_order'),
            data=json.dumps({
                'items': [{
                    'product_id': self.product.pk,
                    'quantity': 1,
                    'size': 'none',
                }],
                'order_type': 'takeout',
                'payment_method': 'cash',
                'request_token': 'pos-p4-' + _uid(),
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json().get('success'))
        order = Order.objects.get()
        self.assertIsNone(order.customer_id)

    def test_existing_order_without_customer_stays_unowned(self):
        customer = _customer()
        order = Order.objects.create(
            customer_name=customer.get_full_name(),
            order_type='takeout',
        )
        self.assertIsNone(order.customer_id)
        # Even a matching name/phone must not grant history visibility.
        order.customer_name = 'Matching Name'
        order.customer_phone = '09171234567'
        order.save()
        establish_otp_proof(self.client, customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertNotContains(response, order.order_number)


# ---------------------------------------------------------------------------
# Customer order list
# ---------------------------------------------------------------------------

class CustomerOrderListTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.other = _customer()

    def test_customer_sees_only_own_orders(self):
        mine = _order(self.customer, number='P4-MINE-1')
        _order(self.other, number='P4-OTHER-1')
        _order(None, number='P4-GUEST-1')
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, mine.order_number)
        self.assertNotContains(response, 'P4-OTHER-1')
        self.assertNotContains(response, 'P4-GUEST-1')

    def test_guest_orders_never_appear_in_customer_history(self):
        order = _order(None, number='P4-GUEST-2')
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, order.order_number)
        self.assertContains(response, 'no orders yet')

    def test_cancelled_orders_are_shown(self):
        order = _order(self.customer, number='P4-CANCEL-1', status='cancelled')
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertContains(response, order.order_number)
        self.assertContains(response, 'Cancelled')

    def test_list_displays_required_fields(self):
        order = _order(
            self.customer, number='P4-FIELDS-1',
            order_type='delivery', payment_method='gcash',
            is_paid=True, total=Decimal('123.45'),
        )
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertContains(response, 'P4-FIELDS-1')
        self.assertContains(response, 'Paid')
        self.assertContains(response, 'Delivery')
        self.assertContains(response, 'GCash')
        self.assertContains(response, '123.45')
        self.assertContains(
            response, reverse('customers:order_detail', args=[order.pk])
        )

    def test_pagination_ten_per_page_and_final_page(self):
        now = timezone.now()
        for i in range(12):
            order = _order(self.customer, number=f'P4-PAGE-{i:02d}')
            Order.objects.filter(pk=order.pk).update(
                created_at=now - timedelta(minutes=i)
            )
        establish_otp_proof(self.client, self.customer)
        page1 = self.client.get(reverse('customers:order_list'))
        self.assertEqual(len(page1.context['orders']), 10)
        self.assertEqual(page1.context['page_obj'].number, 1)
        self.assertContains(page1, 'P4-PAGE-00')
        self.assertNotContains(page1, 'P4-PAGE-11')

        page2 = self.client.get(reverse('customers:order_list') + '?page=2')
        self.assertEqual(len(page2.context['orders']), 2)
        self.assertEqual(page2.context['page_obj'].number, 2)
        self.assertContains(page2, 'P4-PAGE-10')
        self.assertContains(page2, 'P4-PAGE-11')
        self.assertContains(page2, 'Page 2 of 2')

        # A page number past the end returns the final page.
        final = self.client.get(reverse('customers:order_list') + '?page=99')
        self.assertEqual(len(final.context['orders']), 2)
        self.assertEqual(final.context['page_obj'].number, 2)

    def test_empty_state(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'no orders yet')
        self.assertNotContains(response, 'Page 1 of')

    def test_newest_order_is_first(self):
        older = _order(self.customer, number='P4-OLD')
        newer = _order(self.customer, number='P4-NEW')
        now = timezone.now()
        Order.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=1))
        Order.objects.filter(pk=newer.pk).update(created_at=now)
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        orders = list(response.context['orders'])
        self.assertEqual(orders[0].pk, newer.pk)

    def test_my_orders_navigation_and_home_action(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:home'))
        self.assertContains(response, reverse('customers:order_list'))
        self.assertContains(response, 'My Orders')


# ---------------------------------------------------------------------------
# Customer order detail
# ---------------------------------------------------------------------------

class CustomerOrderDetailTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.other = _customer()
        self.product = _product(name='Snapshot Latte')
        self.order = _order(
            self.customer, number='P4-DETAIL-1', order_type='delivery',
            payment_method='cash', customer_name='Delivery Person',
            customer_phone='09171234567', delivery_address='9 Snapshot Road',
            barangay='Snapshot Barangay', landmark='Near the blue gate',
            status='completed', completed_at=timezone.now(),
            subtotal=Decimal('100.00'), discount=Decimal('5.00'),
            packaging_fee=Decimal('2.00'), delivery_fee=Decimal('15.00'),
            total=Decimal('112.00'), notes='Extra hot',
        )
        self.item = create_order_item(
            order=self.order, product=self.product, size='none', quantity=2,
        )

    def test_detail_shows_item_and_delivery_snapshots(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(
            reverse('customers:order_detail', args=[self.order.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'P4-DETAIL-1')
        self.assertContains(response, 'Snapshot Latte')
        self.assertContains(response, 'Regular')
        self.assertContains(response, '100.00')
        self.assertContains(response, 'Delivery Person')
        self.assertContains(response, '09171234567')
        self.assertContains(response, '9 Snapshot Road')
        self.assertContains(response, 'Snapshot Barangay')
        self.assertContains(response, 'Near the blue gate')
        self.assertContains(response, '112.00')
        self.assertContains(
            response,
            reverse('orders:order_tracker', args=[self.order.tracking_token]),
        )

    def test_customer_gets_404_for_another_customers_order(self):
        establish_otp_proof(self.client, self.other)
        response = self.client.get(
            reverse('customers:order_detail', args=[self.order.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_guest_order_detail_is_404_for_customer(self):
        guest = _order(None, number='P4-GUEST-DETAIL')
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(
            reverse('customers:order_detail', args=[guest.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_staff_only_information_is_not_exposed(self):
        admin = _admin(username='secret_admin_user')
        self.order.cashier = admin
        self.order.delivery_fee_adjusted_by = admin
        self.order.delivery_fee_adjustment_reason = 'INTERNAL REASON TEXT'
        self.order.gcash_verified_by = admin
        self.order.gcash_notes = 'INTERNAL GCASH NOTE'
        self.order.gcash_reference = 'REF-SECRET-123'
        self.order.stock_deducted = True
        self.order.save()
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(
            reverse('customers:order_detail', args=[self.order.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'secret_admin_user')
        self.assertNotContains(response, 'INTERNAL REASON TEXT')
        self.assertNotContains(response, 'INTERNAL GCASH NOTE')
        self.assertNotContains(response, 'REF-SECRET-123')

    def test_product_change_and_deletion_do_not_change_snapshots(self):
        # Product hard delete is blocked; products are deactivated instead.
        self.product.name = 'Renamed Latte'
        self.product.save()
        self.product.delete()
        self.item.refresh_from_db()
        self.assertEqual(self.item.product_name, 'Snapshot Latte')

        # Also cover a historical line whose product reference is gone.
        OrderItem.objects.filter(pk=self.item.pk).update(product=None)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.product_id)
        self.assertEqual(self.item.product_name, 'Snapshot Latte')

        establish_otp_proof(self.client, self.customer)
        response = self.client.get(
            reverse('customers:order_detail', args=[self.order.pk])
        )
        self.assertContains(response, 'Snapshot Latte')
        self.assertNotContains(response, 'Renamed Latte')


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

class CustomerOrderHistoryAccessTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.order = _order(self.customer, number='P4-ACCESS-1')

    def test_anonymous_is_redirected_from_list_and_detail(self):
        for url in (
            reverse('customers:order_list'),
            reverse('customers:order_detail', args=[self.order.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith('/accounts/login/'))

    def test_staff_and_admin_cannot_access_history(self):
        for user in (_admin(), _cashier()):
            establish_otp_proof(self.client, user)
            for url in (
                reverse('customers:order_list'),
                reverse('customers:order_detail', args=[self.order.pk]),
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('menu:index'))

    def test_deactivated_customer_cannot_access_history(self):
        self.customer.deactivate()
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(reverse('customers:order_list'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.url.startswith('/accounts/login/')
            or response.url == reverse('menu:index')
        )
        detail = self.client.get(
            reverse('customers:order_detail', args=[self.order.pk])
        )
        self.assertEqual(detail.status_code, 302)
        self.assertTrue(
            detail.url.startswith('/accounts/login/')
            or detail.url == reverse('menu:index')
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.customer_id, self.customer.pk)


# ---------------------------------------------------------------------------
# Deletion policy
# ---------------------------------------------------------------------------

class CustomerOwnershipDeletionTests(TestCase):
    def test_customer_fk_is_nullable_set_null(self):
        # Hard delete is blocked for CustomUser, so verify the FK contract:
        # nullable and SET_NULL, which keeps historical orders valid.
        field = Order._meta.get_field('customer')
        self.assertTrue(field.null)
        self.assertTrue(field.blank)
        self.assertEqual(field.remote_field.on_delete.__name__, 'SET_NULL')
        self.assertEqual(field.remote_field.related_name, 'orders')
