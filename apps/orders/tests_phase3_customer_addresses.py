"""Phase 3 tests: saved delivery address integration in checkout.

Covers:
- Saved-address functionality (single address, multiple, default selection).
- Security (cross-customer, invalid/deleted IDs, staff, anonymous).
- Regression (guest delivery, dine-in/takeout, cash/GCash, snapshot integrity,
  cart preservation, duplicate-order protection).
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof
from apps.customers.models import CustomerAddress
from apps.menu.models import Category, Product
from apps.orders.models import Cart, CartItem, Order

User = get_user_model()

PASSWORD = 'phase3-test-pass-1'

MANUAL_DELIVERY = {
    'customer_name': 'Manual Customer',
    'customer_phone': '09171234567',
    'order_type': 'delivery',
    'payment_method': 'cash',
    'delivery_address': '1 Manual Street, QC',
    'barangay': 'Manual Barangay',
    'landmark': 'Near the manual store',
}


def _uid():
    return uuid.uuid4().hex[:8]


def _category():
    slug = f'p3cat-{_uid()}'
    return Category.objects.create(name=f'P3Cat {_uid()}', slug=slug)


def _product():
    return Product.objects.create(
        category=_category(),
        name=f'P3Prod {_uid()}',
        price=Decimal('50.00'),
        stock_quantity=20,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
        takeout_packaging_fee=Decimal('0.00'),
    )


def _customer(username=None, email=None):
    uid = _uid()
    username = username or f'cust_{uid}'
    email = email or f'{username}@example.com'
    return User.objects.create_user(
        username=username, password=PASSWORD,
        role='customer', email=email,
    )


def _staff(username=None):
    uid = _uid()
    username = username or f'staff_{uid}'
    return User.objects.create_superuser(
        username=username, password=PASSWORD,
        role='admin', email=f'{username}@example.com',
    )


def _address(user, *, label='home', is_default=False, recipient='Recipient A',
             mobile='09171234567', address='1 Address St', barangay='Barangay One',
             landmark=''):
    return CustomerAddress.objects.create(
        user=user, label=label, is_default=is_default,
        recipient_name=recipient, mobile_number=mobile,
        delivery_address=address, barangay=barangay, landmark=landmark,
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


def _post_checkout(client, **kwargs):
    return client.post(reverse('orders:checkout'), kwargs)


# ---------------------------------------------------------------------------
# Template / context tests
# ---------------------------------------------------------------------------

class SavedAddressContextTests(TestCase):
    """Verify that the saved_addresses context variable is passed correctly."""

    def setUp(self):
        self.product = _product()

    def test_customer_with_one_saved_address_receives_it_in_context(self):
        customer = _customer()
        addr = _address(customer, is_default=True)
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = self.client.get(reverse('orders:checkout'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('saved_addresses', response.context)
        self.assertEqual(list(response.context['saved_addresses']), [addr])

    def test_customer_with_multiple_addresses_receives_all_in_context(self):
        customer = _customer()
        a1 = _address(customer, label='home', is_default=True, recipient='Home A')
        a2 = _address(customer, label='work', is_default=False, recipient='Work B')
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = self.client.get(reverse('orders:checkout'))
        addrs = response.context['saved_addresses']
        self.assertEqual(len(addrs), 2)
        # Default comes first.
        self.assertEqual(addrs[0], a1)
        self.assertIn(a2, addrs)

    def test_customer_with_no_saved_addresses_gets_empty_list(self):
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = self.client.get(reverse('orders:checkout'))
        self.assertEqual(list(response.context['saved_addresses']), [])

    def test_guest_gets_empty_saved_addresses(self):
        _seed_cart(self.client, self.product)
        response = self.client.get(reverse('orders:checkout'))
        self.assertEqual(list(response.context['saved_addresses']), [])

    def test_staff_gets_empty_saved_addresses(self):
        staff = _staff()
        establish_otp_proof(self.client, staff)
        _seed_cart(self.client, self.product)
        response = self.client.get(reverse('orders:checkout'))
        self.assertEqual(list(response.context['saved_addresses']), [])

    def test_saved_addresses_in_context_after_validation_error(self):
        """Context must include saved_addresses even when the form is invalid,
        so the selector is not lost on a re-render."""
        customer = _customer()
        addr = _address(customer, is_default=True)
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        # Submit with a missing required field.
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': '',          # required — will fail
            'order_type': 'delivery',
            'payment_method': 'cash',
            'delivery_address': '1 St',
            'barangay': 'Brgy',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('saved_addresses', response.context)
        self.assertEqual(list(response.context['saved_addresses']), [addr])


# ---------------------------------------------------------------------------
# Saved-address selection — happy paths
# ---------------------------------------------------------------------------

class SavedAddressOrderCreationTests(TestCase):
    """Order creation using a saved address."""

    def setUp(self):
        self.customer = _customer()
        self.product = _product()
        establish_otp_proof(self.client, self.customer)

    def test_selecting_saved_address_copies_database_values_into_order(self):
        addr = _address(
            self.customer, is_default=True,
            recipient='DB Recipient', mobile='09180000001',
            address='42 DB Street', barangay='DB Barangay', landmark='DB Corner',
        )
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Customer Name',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            # JS pre-fills these from the address data attributes; the server
            # validates them here but then overwrites with DB values on save.
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
            landmark=addr.landmark,
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.customer_phone, '09180000001')
        self.assertEqual(order.delivery_address, '42 DB Street')
        self.assertEqual(order.barangay, 'DB Barangay')
        self.assertEqual(order.landmark, 'DB Corner')

    def test_customer_name_comes_from_form_not_saved_address(self):
        """customer_name is always the form-submitted value, never recipient_name."""
        addr = _address(self.customer, is_default=True, recipient='Address Recipient')
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Form Name',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
        )
        order = Order.objects.get()
        self.assertEqual(order.customer_name, 'Form Name')
        self.assertNotEqual(order.customer_name, 'Address Recipient')

    def test_manual_entry_uses_form_values(self):
        """Submitting without saved_address_id uses the manual form fields."""
        _address(self.customer, is_default=True,
                 address='SAVED ADDRESS', barangay='SAVED BRGY')
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Manual Person',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='1 Manual Ave',
            barangay='Manual Brgy',
            landmark='Manual Corner',
            # No saved_address_id
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.delivery_address, '1 Manual Ave')
        self.assertEqual(order.barangay, 'Manual Brgy')

    def test_customer_with_no_saved_addresses_manual_entry_works(self):
        """Customers without addresses must still be able to place delivery orders."""
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='No Address Customer',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='5 Nowhere Lane',
            barangay='No Address Brgy',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)

    def test_selecting_one_of_multiple_addresses(self):
        addr1 = _address(self.customer, label='home', is_default=True,
                         address='Home St', barangay='Home Brgy')
        addr2 = _address(self.customer, label='work', is_default=False,
                         address='Work St', barangay='Work Brgy')
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Customer',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr2.pk),
            customer_phone=addr2.mobile_number,
            delivery_address=addr2.delivery_address,
            barangay=addr2.barangay,
        )
        order = Order.objects.get()
        self.assertEqual(order.delivery_address, 'Work St')
        self.assertEqual(order.barangay, 'Work Brgy')


# ---------------------------------------------------------------------------
# Security tests
# ---------------------------------------------------------------------------

class SavedAddressSecurityTests(TestCase):

    def setUp(self):
        self.product = _product()

    def test_customer_cannot_use_another_customers_address(self):
        """Submitting another customer's address PK must not use that address."""
        owner = _customer()
        attacker = _customer()
        victim_addr = _address(
            owner, is_default=True,
            address='Victim St', barangay='Victim Brgy', mobile='09181111111',
        )
        establish_otp_proof(self.client, attacker)
        _seed_cart(self.client, self.product)
        # Attacker submits victim's address PK but also provides valid manual fields.
        response = _post_checkout(
            self.client,
            customer_name='Attacker',
            customer_phone='09170000000',
            order_type='delivery',
            payment_method='cash',
            delivery_address='Attacker St',
            barangay='Attacker Brgy',
            saved_address_id=str(victim_addr.pk),
        )
        # The view must reject the invalid address selection with a safe error.
        # No order should be created using the victim's data.
        # Acceptable outcomes: a redirect to cart (error message) or a form
        # re-render with an error.
        created_orders = Order.objects.all()
        for order in created_orders:
            self.assertNotEqual(order.customer_phone, '09181111111')
            self.assertNotEqual(order.delivery_address, 'Victim St')

    def test_invalid_address_id_raises_safe_error(self):
        """A nonexistent address PK must not create an order silently."""
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Customer',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='1 Fallback St',
            barangay='Fallback Brgy',
            saved_address_id='999999',
        )
        # Must not silently create an order with incomplete data.
        # Either a redirect with an error message, or a form re-render.
        self.assertEqual(Order.objects.count(), 0)
        # Must not be a 500.
        self.assertIn(response.status_code, [200, 302])

    def test_deleted_address_between_get_and_post_raises_safe_error(self):
        customer = _customer()
        addr = _address(customer, is_default=True,
                        address='Temp St', barangay='Temp Brgy')
        addr_pk = addr.pk
        addr.delete()  # simulate deletion after GET, before POST
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Customer',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='Fallback',
            barangay='Fallback Brgy',
            saved_address_id=str(addr_pk),
        )
        self.assertEqual(Order.objects.count(), 0)
        self.assertIn(response.status_code, [200, 302])

    def test_staff_cannot_use_saved_address_via_checkout(self):
        """A staff user submitting a saved_address_id must not get address data."""
        owner = _customer()
        addr = _address(owner, is_default=True,
                        address='Owner St', barangay='Owner Brgy', mobile='09182222222')
        staff = _staff()
        establish_otp_proof(self.client, staff)
        _seed_cart(self.client, self.product)
        # Staff checking out manually — the saved_address_id must be ignored.
        response = _post_checkout(
            self.client,
            customer_name='Staff User',
            customer_phone='09170000001',
            order_type='delivery',
            payment_method='cash',
            delivery_address='Staff St',
            barangay='Staff Brgy',
            saved_address_id=str(addr.pk),
        )
        if response.status_code == 302:
            order = Order.objects.get()
            self.assertNotEqual(order.customer_phone, '09182222222')
            self.assertNotEqual(order.delivery_address, 'Owner St')

    def test_anonymous_user_cannot_use_saved_address(self):
        """An anonymous POST with a saved_address_id must use manual fields."""
        owner = _customer()
        addr = _address(owner, is_default=True,
                        address='Owner St', barangay='Owner Brgy', mobile='09183333333')
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Guest',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='Guest St',
            barangay='Guest Brgy',
            saved_address_id=str(addr.pk),
        )
        if response.status_code == 302:
            order = Order.objects.get()
            self.assertNotEqual(order.customer_phone, '09183333333')
            self.assertNotEqual(order.delivery_address, 'Owner St')
            self.assertEqual(order.delivery_address, 'Guest St')

    def test_client_submitted_delivery_values_cannot_override_saved_address(self):
        """When saved_address_id is valid, the Order must use DB values, not
        the client-supplied text fields — even though the form passes those
        client values through validation."""
        customer = _customer()
        addr = _address(
            customer, is_default=True,
            address='Real DB Street', barangay='Real DB Brgy', mobile='09184444444',
        )
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        # The client submits valid delivery fields (as JS would pre-fill them),
        # but also includes a saved_address_id.  The server must use DB values.
        _post_checkout(
            self.client,
            customer_name='Customer',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            # Form validation passes because these fields are present and valid.
            customer_phone='09999999999',
            delivery_address='INJECTED ADDRESS',
            barangay='INJECTED BRGY',
            landmark='INJECTED LANDMARK',
        )
        order = Order.objects.get()
        # Server must use the database address, not the submitted text.
        self.assertEqual(order.delivery_address, 'Real DB Street')
        self.assertEqual(order.barangay, 'Real DB Brgy')
        self.assertEqual(order.customer_phone, '09184444444')

    def test_guest_with_fabricated_address_id_and_empty_fields_cannot_create_order(self):
        """A guest submitting a fabricated saved_address_id with empty delivery
        fields must be rejected by form validation — not allowed to skip it."""
        owner = _customer()
        addr = _address(owner, is_default=True)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Evil Guest',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            # Delivery fields intentionally absent/blank.
            customer_phone='',
            delivery_address='',
            barangay='',
        )
        # Form validation must catch the empty required fields.
        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors
        self.assertIn('customer_phone', errors)
        self.assertIn('delivery_address', errors)
        self.assertIn('barangay', errors)
        self.assertEqual(Order.objects.count(), 0)

    def test_staff_with_fabricated_address_id_and_empty_fields_cannot_create_order(self):
        """A staff user submitting a fabricated saved_address_id with empty
        delivery fields must be rejected by form validation."""
        owner = _customer()
        addr = _address(owner, is_default=True)
        staff = _staff()
        establish_otp_proof(self.client, staff)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Staff Bypass',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            customer_phone='',
            delivery_address='',
            barangay='',
        )
        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors
        self.assertIn('customer_phone', errors)
        self.assertIn('delivery_address', errors)
        self.assertIn('barangay', errors)
        self.assertEqual(Order.objects.count(), 0)


# ---------------------------------------------------------------------------
# Regression tests
# ---------------------------------------------------------------------------

class Phase3RegressionTests(TestCase):
    """Existing behaviors must be fully preserved after Phase 3."""

    def setUp(self):
        self.product = _product()

    def test_guest_delivery_checkout_unchanged(self):
        _seed_cart(self.client, self.product, quantity=2)
        response = _post_checkout(
            self.client,
            customer_name='Guest User',
            customer_phone='09171234567',
            order_type='delivery',
            payment_method='cash',
            delivery_address='123 Guest Street',
            barangay='Guest Barangay',
            landmark='Near the guest store',
        )
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'delivery')
        self.assertEqual(order.customer_phone, '09171234567')
        self.assertEqual(order.delivery_address, '123 Guest Street')
        self.assertEqual(order.barangay, 'Guest Barangay')
        self.assertEqual(order.landmark, 'Near the guest store')

    def test_guest_dine_in_unchanged(self):
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Guest Dine-In',
            order_type='dine_in',
            payment_method='cash',
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'dine_in')
        self.assertEqual(order.delivery_address, '')
        self.assertEqual(order.customer_phone, '')

    def test_guest_takeout_unchanged(self):
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Guest Takeout',
            order_type='takeout',
            payment_method='cash',
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'takeout')

    def test_authenticated_customer_manual_delivery_unchanged(self):
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Logged Customer',
            customer_phone='09171234568',
            order_type='delivery',
            payment_method='cash',
            delivery_address='100 Customer St',
            barangay='Customer Brgy',
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.delivery_address, '100 Customer St')

    def test_cash_payment_method_stored_correctly(self):
        customer = _customer()
        addr = _address(customer, is_default=True)
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Cash Customer',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
        )
        order = Order.objects.get()
        self.assertEqual(order.payment_method, 'cash')

    def test_gcash_payment_method_stored_correctly(self):
        customer = _customer()
        addr = _address(customer, is_default=True)
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='GCash Customer',
            order_type='delivery',
            payment_method='gcash',
            saved_address_id=str(addr.pk),
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.payment_method, 'gcash')

    def test_dine_in_ignores_saved_address_id(self):
        customer = _customer()
        addr = _address(customer, is_default=True,
                        address='Delivery St', barangay='Delivery Brgy')
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Dine-In Customer',
            order_type='dine_in',
            payment_method='cash',
            saved_address_id=str(addr.pk),
        )
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'dine_in')
        # Delivery fields must be blank for non-delivery orders.
        self.assertEqual(order.delivery_address, '')
        self.assertEqual(order.barangay, '')
        self.assertEqual(order.customer_phone, '')

    def test_takeout_ignores_saved_address_id(self):
        customer = _customer()
        addr = _address(customer, is_default=True,
                        address='Delivery St', barangay='Delivery Brgy')
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Takeout Customer',
            order_type='takeout',
            payment_method='cash',
            saved_address_id=str(addr.pk),
        )
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'takeout')
        self.assertEqual(order.delivery_address, '')

    def test_order_snapshot_unchanged_after_saved_address_edit(self):
        customer = _customer()
        addr = _address(
            customer, is_default=True,
            address='Original Street', barangay='Original Brgy', mobile='09171111111',
        )
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Snapshot Customer',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
        )
        order = Order.objects.get()
        original_address = order.delivery_address
        original_barangay = order.barangay

        # Edit the saved address after ordering.
        addr.delivery_address = 'Changed Street'
        addr.barangay = 'Changed Brgy'
        addr.save(update_fields=['delivery_address', 'barangay', 'updated_at'])

        order.refresh_from_db()
        self.assertEqual(order.delivery_address, original_address)
        self.assertEqual(order.barangay, original_barangay)

    def test_order_snapshot_unchanged_after_saved_address_deletion(self):
        customer = _customer()
        addr = _address(
            customer, is_default=True,
            address='Deletable Street', barangay='Deletable Brgy',
        )
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        _post_checkout(
            self.client,
            customer_name='Deletion Customer',
            order_type='delivery',
            payment_method='cash',
            saved_address_id=str(addr.pk),
            customer_phone=addr.mobile_number,
            delivery_address=addr.delivery_address,
            barangay=addr.barangay,
        )
        order = Order.objects.get()
        saved_delivery = order.delivery_address

        addr.delete()

        order.refresh_from_db()
        self.assertEqual(order.delivery_address, saved_delivery)

    def test_duplicate_order_protection_still_works(self):
        """Submitting the same request_token twice must not create two orders."""
        customer = _customer()
        addr = _address(customer, is_default=True)
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        # First checkout — establish token.
        self.client.get(reverse('orders:checkout'))
        token = self.client.session.get('checkout_request_token')
        self.assertIsNotNone(token)
        payload = {
            'customer_name': 'Duplicate Customer',
            'order_type': 'delivery',
            'payment_method': 'cash',
            'saved_address_id': str(addr.pk),
            'customer_phone': addr.mobile_number,
            'delivery_address': addr.delivery_address,
            'barangay': addr.barangay,
            'request_token': token,
        }
        self.client.post(reverse('orders:checkout'), payload)
        # Cart is now empty; second POST with same token.
        self.client.post(reverse('orders:checkout'), payload)
        self.assertEqual(Order.objects.count(), 1)

    def test_delivery_field_validation_still_runs_for_manual_entry(self):
        """Submitting a delivery order without manual fields (and no saved
        address) must still produce a validation error."""
        customer = _customer()
        establish_otp_proof(self.client, customer)
        _seed_cart(self.client, self.product)
        response = _post_checkout(
            self.client,
            customer_name='Missing Fields',
            order_type='delivery',
            payment_method='cash',
            # No delivery_address, no barangay, no saved_address_id.
        )
        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors
        self.assertIn('delivery_address', errors)
        self.assertIn('barangay', errors)
        self.assertEqual(Order.objects.count(), 0)
