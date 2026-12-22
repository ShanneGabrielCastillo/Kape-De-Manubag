"""Customer-address tests for Kape De Manubag.

Sections
--------
CustomerProfileTests          — profile page layout and editing.
CustomerAddressTests          — CRUD, default-address invariant, field validation.
CustomerAddressAuthorizationTests — ownership enforcement.
GuestCheckoutCompatibilityTests   — checkout works without a saved address.
ConcurrencyTests              — PostgreSQL-only races; skipped on SQLite.
AdditionalCoverageTests       — label constraint, max-length, promote-on-edit.
"""
import threading
import uuid
from decimal import Decimal

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.menu.models import Category, Product
from apps.orders.models import Cart, CartItem, Order

from .models import CustomerAddress
from . import services

PASSWORD = 'kdm-phase2-test-pass-1'

ADDRESS_DATA = {
    'label': 'home',
    'recipient_name': 'Juan Dela Cruz',
    'mobile_number': '+63 917 123 4567',
    'delivery_address': '123 Mabini Street, Quezon City',
    'barangay': 'Barangay Malinis',
    'landmark': 'Blue gate beside the sari-sari store',
}


def _uid():
    return uuid.uuid4().hex[:8]


def _customer(username='customer_a', email='customer.a@example.com'):
    return CustomUser.objects.create_user(
        username=username,
        password=PASSWORD,
        role='customer',
        first_name='Juan',
        last_name='Dela Cruz',
        email=email,
    )


def _address(user, *, label='home', is_default=False, recipient='Recipient',
             mobile='09171234567', address='123 Street', barangay='Barangay One',
             landmark=''):
    return CustomerAddress.objects.create(
        user=user,
        label=label,
        recipient_name=recipient,
        mobile_number=mobile,
        delivery_address=address,
        barangay=barangay,
        landmark=landmark,
        is_default=is_default,
    )


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

class CustomerProfileTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.admin = CustomUser.objects.create_superuser(
            username='phase2_admin', password=PASSWORD, role='admin',
            email='phase2.admin@example.com',
        )

    def test_customer_profile_uses_customer_navigation_without_staff_sidebar(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'My Profile')
        self.assertContains(response, 'Saved Addresses')
        self.assertContains(response, reverse('customers:address_list'))
        self.assertNotContains(response, 'Staff Accounts')
        self.assertNotContains(response, 'Order Management')
        self.assertNotContains(response, 'Two-Factor Authentication')

    def test_customer_can_edit_profile(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse('accounts:profile'), {
            'first_name': 'Updated',
            'last_name': 'Name',
            'email': 'updated.customer@example.com',
            'phone': '09170000000',
        })
        self.assertEqual(response.status_code, 302)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.first_name, 'Updated')
        self.assertEqual(self.customer.last_name, 'Name')
        self.assertEqual(self.customer.email, 'updated.customer@example.com')
        self.assertEqual(self.customer.phone, '09170000000')

    def test_customer_cannot_modify_protected_account_fields(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse('accounts:profile'), {
            'first_name': 'Juan',
            'last_name': 'Dela Cruz',
            'email': self.customer.email,
            'username': 'hacked_username',
            'role': 'admin',
            'is_staff': 'on',
            'is_superuser': 'on',
            'is_active': '',
        })
        self.assertEqual(response.status_code, 302)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.username, 'customer_a')
        self.assertEqual(self.customer.role, 'customer')
        self.assertFalse(self.customer.is_staff)
        self.assertFalse(self.customer.is_superuser)
        self.assertTrue(self.customer.is_active)
        self.assertFalse(self.customer.is_admin_user)

    def test_profile_email_change_rejects_duplicate_case_insensitively(self):
        _customer(username='other_customer', email='Other.Customer@Example.com')
        self.client.force_login(self.customer)
        response = self.client.post(reverse('accounts:profile'), {
            'first_name': 'Juan',
            'last_name': 'Dela Cruz',
            'email': 'other.customer@example.com',
            'phone': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('email', response.context['form'].errors)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.email, 'customer.a@example.com')

    def test_staff_profile_keeps_staff_layout_and_works(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Staff Accounts')
        self.assertNotContains(response, 'Saved Addresses')
        update = self.client.post(reverse('accounts:profile'), {
            'first_name': 'Admin',
            'last_name': 'User',
            'email': 'phase2.admin@example.com',
            'phone': '',
        })
        self.assertEqual(update.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.first_name, 'Admin')


# ---------------------------------------------------------------------------
# Address CRUD
# ---------------------------------------------------------------------------

class CustomerAddressTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.client.force_login(self.customer)

    def test_address_list_empty_state(self):
        response = self.client.get(reverse('customers:address_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Add Your First Address')
        self.assertContains(response, reverse('customers:address_add'))

    def test_add_form_prefills_recipient_name_from_account_name(self):
        """GET to address_add must pre-populate recipient_name with the
        customer's first_name + last_name from their account."""
        response = self.client.get(reverse('customers:address_add'))
        self.assertEqual(response.status_code, 200)
        # The _customer() helper creates a user with first_name='Juan',
        # last_name='Dela Cruz', so the initial should be 'Juan Dela Cruz'.
        form = response.context['form']
        self.assertEqual(form.fields['recipient_name'].initial, 'Juan Dela Cruz')

    def test_add_form_prefill_skipped_when_account_name_is_blank(self):
        """If the account has no first or last name, no initial is set."""
        blank_name_customer = CustomUser.objects.create_user(
            username='blank_name', password=PASSWORD, role='customer',
            first_name='', last_name='', email='blank@example.com',
        )
        self.client.force_login(blank_name_customer)
        response = self.client.get(reverse('customers:address_add'))
        form = response.context['form']
        self.assertFalse(form.fields['recipient_name'].initial)

    def test_add_form_does_not_overwrite_submitted_recipient_on_error(self):
        """When the form has validation errors, the user's typed recipient
        name is preserved — the account prefill must not replace it."""
        response = self.client.post(reverse('customers:address_add'), {
            'label': 'home',
            'recipient_name': 'Different Person',
            'mobile_number': 'bad',       # triggers validation error
            'delivery_address': '1 St',
            'barangay': 'Brgy',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('mobile_number', response.context['form'].errors)
        # The widget must render the user's typed value, not the account name.
        self.assertContains(response, 'Different Person')

    def test_edit_form_does_not_prefill_recipient_from_account_name(self):
        """The edit form pre-populates from the existing address instance,
        not from the account holder's name."""
        address = _address(self.customer, is_default=True, recipient='Someone Else')
        response = self.client.get(
            reverse('customers:address_edit', args=[address.pk])
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        # Initial comes from the model instance, not the user's name.
        rendered_value = form['recipient_name'].value()
        self.assertEqual(rendered_value, 'Someone Else')

    def test_first_address_becomes_default_and_phone_is_normalized(self):
        response = self.client.post(reverse('customers:address_add'), ADDRESS_DATA)
        self.assertRedirects(response, reverse('customers:address_list'))
        address = CustomerAddress.objects.get(user=self.customer)
        self.assertEqual(address.mobile_number, '09171234567')
        self.assertEqual(address.recipient_name, 'Juan Dela Cruz')
        self.assertEqual(address.label, 'home')
        self.assertTrue(address.is_default)

    def test_second_address_not_default_unless_requested(self):
        first = _address(self.customer, is_default=True)
        self.client.post(reverse('customers:address_add'), {
            **ADDRESS_DATA,
            'label': 'work',
            'recipient_name': 'Office',
        })
        second = CustomerAddress.objects.get(label='work')
        self.assertFalse(second.is_default)
        first.refresh_from_db()
        self.assertTrue(first.is_default)

        self.client.post(reverse('customers:address_add'), {
            **ADDRESS_DATA,
            'label': 'school',
            'recipient_name': 'School',
            'is_default': 'on',
        })
        third = CustomerAddress.objects.get(label='school')
        self.assertTrue(third.is_default)
        first.refresh_from_db()
        self.assertFalse(first.is_default)
        self.assertEqual(CustomerAddress.objects.filter(
            user=self.customer, is_default=True).count(), 1)

    def test_invalid_mobile_is_rejected(self):
        response = self.client.post(reverse('customers:address_add'), {
            **ADDRESS_DATA,
            'mobile_number': '12345',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('mobile_number', response.context['form'].errors)
        self.assertFalse(CustomerAddress.objects.exists())

    def test_required_fields_reject_blank_values(self):
        response = self.client.post(reverse('customers:address_add'), {
            'label': 'home',
            'recipient_name': '   ',
            'mobile_number': '09171234567',
            'delivery_address': '   ',
            'barangay': '   ',
            'landmark': '   ',
        })
        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors
        self.assertIn('recipient_name', errors)
        self.assertIn('delivery_address', errors)
        self.assertIn('barangay', errors)
        self.assertFalse(CustomerAddress.objects.exists())

    def test_customer_can_edit_own_address(self):
        address = _address(self.customer, is_default=True)
        response = self.client.post(
            reverse('customers:address_edit', args=[address.pk]),
            {
                **ADDRESS_DATA,
                'label': 'work',
                'recipient_name': 'New Recipient',
                'is_default': 'on',
            },
        )
        self.assertRedirects(response, reverse('customers:address_list'))
        address.refresh_from_db()
        self.assertEqual(address.label, 'work')
        self.assertEqual(address.recipient_name, 'New Recipient')
        self.assertEqual(address.mobile_number, '09171234567')
        self.assertEqual(address.user, self.customer)
        self.assertTrue(address.is_default)

    def test_editing_default_without_checkbox_keeps_it_default(self):
        address = _address(self.customer, is_default=True)
        response = self.client.post(
            reverse('customers:address_edit', args=[address.pk]),
            {
                'label': 'home',
                'recipient_name': 'Juan',
                'mobile_number': '09171234567',
                'delivery_address': 'New Street',
                'barangay': 'Barangay Two',
                'landmark': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        address.refresh_from_db()
        self.assertTrue(address.is_default)
        self.assertEqual(address.delivery_address, 'New Street')

    def test_editing_non_default_with_checkbox_promotes_it(self):
        default_addr = _address(self.customer, label='home', is_default=True)
        other_addr = _address(self.customer, label='work', is_default=False)
        response = self.client.post(
            reverse('customers:address_edit', args=[other_addr.pk]),
            {
                **ADDRESS_DATA,
                'label': 'work',
                'recipient_name': 'Office Guy',
                'is_default': 'on',
            },
        )
        self.assertRedirects(response, reverse('customers:address_list'))
        other_addr.refresh_from_db()
        default_addr.refresh_from_db()
        self.assertTrue(other_addr.is_default)
        self.assertFalse(default_addr.is_default)
        self.assertEqual(
            CustomerAddress.objects.filter(
                user=self.customer, is_default=True).count(), 1)

    def test_set_default_requires_post_and_switches_default(self):
        first = _address(self.customer, label='home', is_default=True)
        second = _address(self.customer, label='work')

        get_response = self.client.get(
            reverse('customers:address_set_default', args=[second.pk]))
        self.assertEqual(get_response.status_code, 405)
        second.refresh_from_db()
        self.assertFalse(second.is_default)

        response = self.client.post(
            reverse('customers:address_set_default', args=[second.pk]))
        self.assertRedirects(response, reverse('customers:address_list'))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.is_default)
        self.assertTrue(second.is_default)

    def test_set_default_on_already_default_is_idempotent(self):
        """The view must not raise or mis-message when the address is already
        the default.  After this request exactly one default exists."""
        addr = _address(self.customer, label='home', is_default=True)
        response = self.client.post(
            reverse('customers:address_set_default', args=[addr.pk]))
        self.assertRedirects(response, reverse('customers:address_list'))
        self.assertEqual(
            CustomerAddress.objects.filter(
                user=self.customer, is_default=True).count(), 1)
        addr.refresh_from_db()
        self.assertTrue(addr.is_default)

    def test_delete_requires_post_and_promotes_replacement_for_default(self):
        first = _address(self.customer, label='home', is_default=True)
        second = _address(self.customer, label='work')

        get_response = self.client.get(
            reverse('customers:address_delete', args=[first.pk]))
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, 'Delete Address')
        self.assertTrue(CustomerAddress.objects.filter(pk=first.pk).exists())

        response = self.client.post(
            reverse('customers:address_delete', args=[first.pk]))
        self.assertRedirects(response, reverse('customers:address_list'))
        self.assertFalse(CustomerAddress.objects.filter(pk=first.pk).exists())
        second.refresh_from_db()
        self.assertTrue(second.is_default)

    def test_deleting_non_default_preserves_current_default(self):
        first = _address(self.customer, label='home', is_default=True)
        second = _address(self.customer, label='work')
        response = self.client.post(
            reverse('customers:address_delete', args=[second.pk]))
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        self.assertTrue(first.is_default)
        self.assertEqual(CustomerAddress.objects.filter(
            user=self.customer, is_default=True).count(), 1)

    def test_deleting_last_address_leaves_no_default(self):
        address = _address(self.customer, is_default=True)
        response = self.client.post(
            reverse('customers:address_delete', args=[address.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(CustomerAddress.objects.filter(user=self.customer).exists())

    def test_posted_ownership_values_are_ignored(self):
        other = _customer(username='customer_b', email='customer.b@example.com')
        response = self.client.post(reverse('customers:address_add'), {
            **ADDRESS_DATA,
            'user': other.pk,
            'user_id': other.pk,
            'id': 99999,
        })
        self.assertEqual(response.status_code, 302)
        created = CustomerAddress.objects.get()
        self.assertEqual(created.user, self.customer)
        self.assertFalse(CustomerAddress.objects.filter(user=other).exists())


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

class CustomerAddressAuthorizationTests(TestCase):
    def setUp(self):
        self.customer_a = _customer()
        self.customer_b = _customer(
            username='customer_b', email='customer.b@example.com',
        )
        self.staff = CustomUser.objects.create_superuser(
            username='phase2_staff', password=PASSWORD, role='admin',
            email='phase2.staff@example.com',
        )
        self.address_b = _address(
            self.customer_b, label='home', is_default=True, recipient='B Only',
        )

    def test_anonymous_is_redirected_from_all_address_pages(self):
        urls = [
            reverse('customers:address_list'),
            reverse('customers:address_add'),
            reverse('customers:address_edit', args=[self.address_b.pk]),
            reverse('customers:address_delete', args=[self.address_b.pk]),
            reverse('customers:address_set_default', args=[self.address_b.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('accounts:login'), response.url)

    def test_customer_cannot_access_another_customers_address(self):
        self.client.force_login(self.customer_a)
        list_response = self.client.get(reverse('customers:address_list'))
        self.assertNotContains(list_response, 'B Only')

        edit_url = reverse('customers:address_edit', args=[self.address_b.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(self.client.post(edit_url, {
            **ADDRESS_DATA, 'recipient_name': 'Hijacked',
        }).status_code, 404)

        delete_url = reverse('customers:address_delete', args=[self.address_b.pk])
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)

        default_url = reverse(
            'customers:address_set_default', args=[self.address_b.pk])
        self.assertEqual(self.client.post(default_url).status_code, 404)

        self.address_b.refresh_from_db()
        self.assertEqual(self.address_b.recipient_name, 'B Only')
        self.assertTrue(self.address_b.is_default)
        self.assertEqual(
            CustomerAddress.objects.filter(user=self.customer_b).count(), 1)

    def test_staff_cannot_use_customer_address_management(self):
        self.client.force_login(self.staff)
        urls = [
            reverse('customers:address_list'),
            reverse('customers:address_add'),
            reverse('customers:address_edit', args=[self.address_b.pk]),
            reverse('customers:address_delete', args=[self.address_b.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('menu:index'))
        post_response = self.client.post(
            reverse('customers:address_set_default', args=[self.address_b.pk]))
        self.assertEqual(post_response.status_code, 302)
        self.assertEqual(post_response.url, reverse('menu:index'))
        self.assertEqual(
            self.client.get(reverse('accounts:profile')).status_code, 200)


# ---------------------------------------------------------------------------
# Guest checkout compatibility
# ---------------------------------------------------------------------------

class GuestCheckoutCompatibilityTests(TestCase):
    """Phase 2 adds no checkout requirement and does not change orders."""

    def setUp(self):
        category = Category.objects.create(
            name=f'P2Cat_{_uid()}', slug=f'p2cat-{_uid()}',
        )
        self.product = Product.objects.create(
            category=category,
            name=f'P2Product_{_uid()}',
            price=Decimal('60.00'),
            stock_quantity=20,
            inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
            takeout_packaging_fee=Decimal('0.00'),
        )

    def _cart_with_item(self, client):
        session = client.session
        session['_seed'] = 'x'
        session.save()
        cart, _ = Cart.objects.get_or_create(session_key=session.session_key)
        cart.cart_items.all().delete()
        CartItem.objects.create(
            cart=cart,
            product=self.product,
            size='none',
            quantity=2,
            unit_price=self.product.get_price_for_size('none'),
        )

    def test_guest_delivery_checkout_still_works_without_account(self):
        self._cart_with_item(self.client)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Guest Delivery',
            'customer_phone': '+63 917 123 4567',
            'order_type': 'delivery',
            'payment_method': 'cash',
            'delivery_address': '123 Street',
            'barangay': 'Barangay One',
            'landmark': 'Near store',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.customer_name, 'Guest Delivery')
        self.assertEqual(order.customer_phone, '09171234567')
        self.assertEqual(order.delivery_address, '123 Street')
        self.assertEqual(order.barangay, 'Barangay One')
        self.assertFalse(CustomerAddress.objects.exists())

    def test_guest_dine_in_and_takeout_checkout_still_works(self):
        for order_type in ('dine_in', 'takeout'):
            with self.subTest(order_type=order_type):
                self._cart_with_item(self.client)
                response = self.client.post(reverse('orders:checkout'), {
                    'customer_name': 'Guest Walk-in',
                    'order_type': order_type,
                    'payment_method': 'cash',
                })
                self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.count(), 2)
        self.assertFalse(CustomerAddress.objects.exists())

    def test_customer_checkout_needs_no_saved_address(self):
        customer = _customer()
        self.client.force_login(customer)
        self._cart_with_item(self.client)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Customer Without Address',
            'order_type': 'dine_in',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        self.assertFalse(CustomerAddress.objects.exists())

    def test_order_snapshot_is_unchanged_after_address_edit_and_delete(self):
        customer = _customer()
        self.client.force_login(customer)
        self._cart_with_item(self.client)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Snapshot Customer',
            'customer_phone': '09171234567',
            'order_type': 'delivery',
            'payment_method': 'cash',
            'delivery_address': 'Old Address 123',
            'barangay': 'Old Barangay',
            'landmark': 'Old Landmark',
            'notes': 'Leave at gate',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()

        address = _address(
            customer,
            recipient='Snapshot Customer',
            address='New Address 999',
            barangay='New Barangay',
            landmark='New Landmark',
            is_default=True,
        )
        self.client.post(
            reverse('customers:address_edit', args=[address.pk]),
            {
                'label': 'work',
                'recipient_name': 'Changed',
                'mobile_number': '09179999999',
                'delivery_address': 'Changed Address',
                'barangay': 'Changed Barangay',
                'landmark': 'Changed Landmark',
                'is_default': 'on',
            },
        )
        self.client.post(
            reverse('customers:address_delete', args=[address.pk]))

        order.refresh_from_db()
        self.assertEqual(order.customer_name, 'Snapshot Customer')
        self.assertEqual(order.customer_phone, '09171234567')
        self.assertEqual(order.delivery_address, 'Old Address 123')
        self.assertEqual(order.barangay, 'Old Barangay')
        self.assertEqual(order.landmark, 'Old Landmark')
        self.assertEqual(order.notes, 'Leave at gate')


# ---------------------------------------------------------------------------
# Additional coverage (label constraint, max-length, promote-on-edit)
# ---------------------------------------------------------------------------

class AdditionalCoverageTests(TestCase):
    """Non-concurrency tests added for Phase 2 audit items."""

    def setUp(self):
        self.customer = _customer()
        self.client.force_login(self.customer)

    # --- label constraint enforced by the database -------------------------

    def test_invalid_label_rejected_by_database_constraint(self):
        """An invalid label must be rejected.

        Django's model CharField(choices=...) enforces choices at the form
        layer.  The database CHECK constraint adds a second line of defence.
        Testing the database constraint directly (bypassing forms) confirms
        it was migrated correctly.
        """
        from django.db import IntegrityError
        with self.assertRaises((IntegrityError, Exception)):
            # bypass the form; write to the DB directly
            CustomerAddress.objects.create(
                user=self.customer,
                label='invalid_label',  # not in LABEL_CHOICES
                recipient_name='Test',
                mobile_number='09171234567',
                delivery_address='123 Street',
                barangay='Barangay',
                is_default=False,
            )

    def test_invalid_label_rejected_by_form(self):
        """The form itself must also reject labels outside LABEL_CHOICES."""
        response = self.client.post(reverse('customers:address_add'), {
            **ADDRESS_DATA,
            'label': 'rooftop',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('label', response.context['form'].errors)
        self.assertFalse(CustomerAddress.objects.exists())

    # --- second-default rejected by the unique partial index ---------------

    def test_second_default_address_rejected_by_database_constraint(self):
        """Inserting a second default for the same customer must fail at the
        database level (the UniqueConstraint partial index)."""
        from django.db import IntegrityError
        _address(self.customer, is_default=True)
        with self.assertRaises(IntegrityError):
            CustomerAddress.objects.create(
                user=self.customer,
                label='work',
                recipient_name='Another',
                mobile_number='09171234567',
                delivery_address='456 Street',
                barangay='Barangay Two',
                is_default=True,
            )

    # --- max-length boundaries --------------------------------------------

    def test_recipient_name_at_max_length_is_accepted(self):
        data = {**ADDRESS_DATA, 'recipient_name': 'A' * 200}
        response = self.client.post(reverse('customers:address_add'), data)
        self.assertRedirects(response, reverse('customers:address_list'))
        self.assertEqual(CustomerAddress.objects.get().recipient_name, 'A' * 200)

    def test_recipient_name_over_max_length_is_rejected(self):
        data = {**ADDRESS_DATA, 'recipient_name': 'A' * 201}
        response = self.client.post(reverse('customers:address_add'), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('recipient_name', response.context['form'].errors)
        self.assertFalse(CustomerAddress.objects.exists())

    def test_delivery_address_at_max_length_is_accepted(self):
        data = {**ADDRESS_DATA, 'delivery_address': 'B' * 255}
        response = self.client.post(reverse('customers:address_add'), data)
        self.assertRedirects(response, reverse('customers:address_list'))

    def test_barangay_at_max_length_is_accepted(self):
        data = {**ADDRESS_DATA, 'barangay': 'C' * 120}
        response = self.client.post(reverse('customers:address_add'), data)
        self.assertRedirects(response, reverse('customers:address_list'))

    def test_landmark_at_max_length_is_accepted(self):
        data = {**ADDRESS_DATA, 'landmark': 'D' * 200}
        response = self.client.post(reverse('customers:address_add'), data)
        self.assertRedirects(response, reverse('customers:address_list'))


# ---------------------------------------------------------------------------
# PostgreSQL concurrency regression tests
#
# These tests use TransactionTestCase with real independent DB connections
# and Python threads.  They are skipped on SQLite because SQLite does not
# support SELECT FOR UPDATE row-level locking and serialises all writes at
# the file level, which makes the race conditions untestable.
# ---------------------------------------------------------------------------

def _create_customer_for_concurrency(suffix):
    """Create a customer in a fresh sub-transaction (used by worker threads)."""
    username = f'concuser_{suffix}_{_uid()}'
    return CustomUser.objects.create_user(
        username=username,
        password=PASSWORD,
        role='customer',
        email=f'{username}@example.com',
    )


def _join_workers(test_case, *workers):
    """Join every worker thread, assert it terminated, then re-raise the first
    captured exception.

    ``test_case`` is the ``TransactionTestCase`` instance so that
    ``assertFalse`` failures appear as proper test errors rather than raw
    exceptions.  Liveness is checked for every worker before any exception is
    re-raised so that a stuck thread is never silently ignored.
    """
    for w in workers:
        w.join(timeout=15)
        test_case.assertFalse(w.is_alive(), f'Worker thread {w.name!r} timed out')
    for w in workers:
        if w.exc is not None:
            raise w.exc


class _WorkerThread(threading.Thread):
    """A thread that captures its own exception so the main thread can
    re-raise it after all workers have finished."""

    def __init__(self, target, *args, **kwargs):
        super().__init__(daemon=True)
        self._target = target
        self._args = args
        self._kwargs = kwargs
        self.exc = None

    def run(self):
        try:
            self._target(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001
            self.exc = exc
        finally:
            # Each worker thread opens its own DB connection; close it here
            # so the connection pool does not grow unboundedly.
            connections.close_all()


@skipUnlessDBFeature('has_select_for_update')
class ConcurrencyTests(TransactionTestCase):
    """PostgreSQL-only concurrency regression tests.

    Each test spins up two threads, each using an independent database
    connection. A pair of Barrier objects is used to synchronise the threads
    at the critical point so the race scenario is not timing-dependent.
    """

    # TransactionTestCase truncates tables between tests; we still need
    # fixtures / setup.

    def _make_customer(self, suffix=''):
        return CustomUser.objects.create_user(
            username=f'conc_{suffix}_{_uid()}',
            password=PASSWORD,
            role='customer',
            email=f'conc_{suffix}_{_uid()}@example.com',
        )

    def _make_address(self, user, **kwargs):
        return _address(user, **kwargs)

    # 1. Concurrent first-address creation
    # Both workers race to insert an address for a user who has none. After
    # both finish, exactly one address must be default.
    def test_concurrent_first_address_creation_exactly_one_default(self):
        from .forms import CustomerAddressForm
        customer = self._make_customer('first_create')
        customer_pk = customer.pk
        barrier = threading.Barrier(2, timeout=10)

        def create_worker(label):
            # Each thread gets its own connection (TransactionTestCase
            # serialises the test body on the main connection; workers use
            # Django's thread-local pool).
            from apps.accounts.models import CustomUser as CU
            u = CU.objects.get(pk=customer_pk)
            barrier.wait()  # both workers reach create at the same time
            form_data = {
                'label': label,
                'recipient_name': 'Race Worker',
                'mobile_number': '09171234567',
                'delivery_address': '1 Race St',
                'barangay': 'Race Brgy',
                'landmark': '',
                'is_default': '',
            }
            form = CustomerAddressForm(form_data)
            assert form.is_valid(), form.errors
            services.create_address(u, form)

        w1 = _WorkerThread(create_worker, 'home')
        w2 = _WorkerThread(create_worker, 'work')
        w1.start(); w2.start()
        _join_workers(self, w1, w2)

        defaults = CustomerAddress.objects.filter(
            user_id=customer_pk, is_default=True).count()
        total = CustomerAddress.objects.filter(user_id=customer_pk).count()
        self.assertEqual(defaults, 1,
            f'Expected exactly 1 default; found {defaults} out of {total} addresses.')

    # 2. Concurrent set-default requests
    # Two workers each try to promote a different address as default.
    # Exactly one default must remain.
    def test_concurrent_set_default_exactly_one_default(self):
        customer = self._make_customer('set_def')
        a1 = self._make_address(customer, label='home', is_default=True)
        a2 = self._make_address(customer, label='work', is_default=False)
        a1_pk, a2_pk = a1.pk, a2.pk
        barrier = threading.Barrier(2, timeout=10)

        def set_default_worker(addr_pk):
            barrier.wait()
            addr = CustomerAddress.objects.get(pk=addr_pk)
            services.set_default_address(addr)

        w1 = _WorkerThread(set_default_worker, a1_pk)
        w2 = _WorkerThread(set_default_worker, a2_pk)
        w1.start(); w2.start()
        _join_workers(self, w1, w2)

        defaults = CustomerAddress.objects.filter(
            user=customer, is_default=True).count()
        self.assertEqual(defaults, 1,
            f'Expected exactly 1 default after concurrent set-default; got {defaults}.')

    # 3. Set-default vs deletion of the same address
    # One worker tries to promote address A; another deletes A concurrently.
    # A deleted address must never be recreated; remaining addresses must
    # have exactly one default (or zero if A was the only address).
    def test_set_default_versus_deletion_no_resurrection(self):
        customer = self._make_customer('set_vs_del')
        target = self._make_address(customer, label='home', is_default=True)
        spare = self._make_address(customer, label='work', is_default=False)
        target_pk = target.pk
        barrier = threading.Barrier(2, timeout=10)

        def set_default_worker():
            addr = CustomerAddress.objects.get(pk=target_pk)
            barrier.wait()
            try:
                services.set_default_address(addr)
            except services.AddressMissing:
                pass  # expected if delete won the race

        def delete_worker():
            addr = CustomerAddress.objects.get(pk=target_pk)
            barrier.wait()
            services.delete_address(addr)

        w1 = _WorkerThread(set_default_worker)
        w2 = _WorkerThread(delete_worker)
        w1.start(); w2.start()
        _join_workers(self, w1, w2)

        # target must not exist
        self.assertFalse(CustomerAddress.objects.filter(pk=target_pk).exists(),
            'Deleted address was resurrected.')
        # remaining addresses must have at most one default
        defaults = CustomerAddress.objects.filter(
            user=customer, is_default=True).count()
        remaining = CustomerAddress.objects.filter(user=customer).count()
        self.assertLessEqual(defaults, 1,
            f'More than one default after set-default vs delete: {defaults}.')
        if remaining > 0:
            self.assertEqual(defaults, 1,
                'Remaining addresses have no default after set-default vs delete.')

    # 4. Update vs deletion of the same address
    # One worker edits the address; another deletes it.
    # The deleted address must not come back.
    def test_update_versus_deletion_no_resurrection(self):
        from .forms import CustomerAddressForm

        # These are the exact values the update worker will write.
        UPDATED_LABEL = 'work'
        UPDATED_RECIPIENT = 'Updated Worker'
        UPDATED_MOBILE = '09171234567'
        UPDATED_DELIVERY = '1 Updated St'
        UPDATED_BARANGAY = 'Updated Brgy'
        UPDATED_LANDMARK = ''

        customer = self._make_customer('upd_vs_del')
        target = self._make_address(customer, label='home', is_default=True)
        target_pk = target.pk
        barrier = threading.Barrier(2, timeout=10)

        def update_worker():
            addr = CustomerAddress.objects.get(pk=target_pk)
            form_data = {
                'label': UPDATED_LABEL,
                'recipient_name': UPDATED_RECIPIENT,
                'mobile_number': UPDATED_MOBILE,
                'delivery_address': UPDATED_DELIVERY,
                'barangay': UPDATED_BARANGAY,
                'landmark': UPDATED_LANDMARK,
                'is_default': 'on',
            }
            form = CustomerAddressForm(form_data, instance=addr)
            assert form.is_valid(), form.errors
            barrier.wait()
            try:
                services.update_address(addr, form)
            except services.AddressMissing:
                pass  # expected if delete won the race

        def delete_worker():
            addr = CustomerAddress.objects.get(pk=target_pk)
            barrier.wait()
            services.delete_address(addr)

        w1 = _WorkerThread(update_worker)
        w2 = _WorkerThread(delete_worker)
        w1.start(); w2.start()
        _join_workers(self, w1, w2)

        # Two valid outcomes after the race:
        #   A) Delete won: the row is gone.
        #   B) Update won: the row exists with the *updated* content.
        # What must never happen: the row exists with its original (stale)
        # content, which would indicate a resurrection via INSERT.
        exists = CustomerAddress.objects.filter(pk=target_pk).exists()
        if exists:
            addr = CustomerAddress.objects.get(pk=target_pk)
            # Confirm ownership is intact.
            self.assertEqual(addr.user_id, customer.pk,
                'Resurrected row belongs to wrong customer.')
            # Confirm the row holds the *updated* values, not the originals.
            # A stale INSERT would reproduce the original label ('home') and
            # recipient ('Recipient'), which differ from the update values.
            self.assertEqual(addr.label, UPDATED_LABEL,
                f'Row exists but has stale label {addr.label!r}; expected {UPDATED_LABEL!r}.')
            self.assertEqual(addr.recipient_name, UPDATED_RECIPIENT,
                f'Row exists but has stale recipient {addr.recipient_name!r}.')
            self.assertEqual(addr.delivery_address, UPDATED_DELIVERY,
                f'Row exists but has stale delivery_address {addr.delivery_address!r}.')
            self.assertEqual(addr.barangay, UPDATED_BARANGAY,
                f'Row exists but has stale barangay {addr.barangay!r}.')

        defaults = CustomerAddress.objects.filter(
            user=customer, is_default=True).count()
        remaining = CustomerAddress.objects.filter(user=customer).count()
        self.assertLessEqual(defaults, 1,
            f'More than one default after update vs delete: {defaults}.')
        if remaining > 0:
            self.assertEqual(defaults, 1,
                'Remaining addresses have no default after update vs delete.')

    # 5. Concurrent deletion of the default address
    # Two workers both try to delete the same default address.
    # Only one deletion succeeds; the spare address must be promoted exactly
    # once (one default remains).
    def test_concurrent_default_deletion_exactly_one_promoted_default(self):
        customer = self._make_customer('conc_del')
        default_addr = self._make_address(customer, label='home', is_default=True)
        spare = self._make_address(customer, label='work', is_default=False)
        default_pk = default_addr.pk
        spare_pk = spare.pk
        barrier = threading.Barrier(2, timeout=10)

        def delete_worker():
            addr = CustomerAddress.objects.get(pk=default_pk)
            barrier.wait()
            services.delete_address(addr)

        w1 = _WorkerThread(delete_worker)
        w2 = _WorkerThread(delete_worker)
        w1.start(); w2.start()
        _join_workers(self, w1, w2)

        self.assertFalse(CustomerAddress.objects.filter(pk=default_pk).exists(),
            'Default address still exists after concurrent deletion.')
        defaults = CustomerAddress.objects.filter(
            user=customer, is_default=True).count()
        self.assertEqual(defaults, 1,
            f'Expected spare to be promoted exactly once; found {defaults} defaults.')
        spare.refresh_from_db()
        self.assertTrue(spare.is_default)
