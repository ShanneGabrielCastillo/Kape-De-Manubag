"""Phase 7 Step 3 tests: customer self-service order cancellation.

Covers eligibility, HTTP/security, optional reason, GCash and delivery
safeguards, inventory restoration, atomicity, and audit/staff visibility.
PostgreSQL-only concurrency tests live in
``tests_phase7_customer_cancellation_pg.py``.
"""
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog
from apps.finance.models import DailyFinance
from apps.inventory.models import (
    IngredientMovementLog,
    InventoryLog,
)
from apps.menu.models import Category, Product
from apps.orders.models import (
    CODCollection,
    CustomerOrderCancellation,
    DeliveryQuotation,
    Order,
    OrderCancellationDisposition,
    OrderIngredientReservation,
    OrderItem,
)
from apps.orders.services import (
    cod_collection_error,
    place_order_inventory,
    record_cod_collection,
)
from apps.orders.tests_phase5b import (
    _ingredient_product,
    _packaging_item,
    _uid,
)

User = get_user_model()
PASSWORD = 'phase7-cancel-test-pass'


def _category():
    return Category.objects.create(
        name=f'P7Cat {_uid()}', slug=f'p7cat-{_uid()}',
    )


def _product(stock=10):
    return Product.objects.create(
        category=_category(),
        name=f'P7Prod {_uid()}',
        price=Decimal('50.00'),
        stock_quantity=stock,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
        takeout_packaging_fee=Decimal('0.00'),
    )


def _customer():
    username = f'p7cust_{_uid()}'
    return User.objects.create_user(
        username=username, password=PASSWORD, role='customer',
        email=f'{username}@example.com',
    )


def _cashier():
    username = f'p7cash_{_uid()}'
    return User.objects.create_user(
        username=username, password=PASSWORD, role='cashier',
        email=f'{username}@example.com',
    )


def _admin():
    username = f'p7admin_{_uid()}'
    return User.objects.create_superuser(
        username=username, password=PASSWORD, role='admin',
        email=f'{username}@example.com',
    )


def _order(customer=None, **kwargs):
    defaults = {
        'customer_name': 'P7 Customer',
        'order_type': 'takeout',
        'status': 'awaiting_payment',
        'payment_method': 'cash',
    }
    defaults.update(kwargs)
    return Order.objects.create(customer=customer, **defaults)


def _item(order, product, quantity=1, mode=OrderItem.INVENTORY_MODE_LEGACY):
    return OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        category_name=product.category.name,
        packaging_eligible=False,
        size='none',
        quantity=quantity,
        unit_price=Decimal('50.00'),
        subtotal=Decimal('50.00') * quantity,
        inventory_mode=mode,
    )


def _placed_legacy_order(customer, qty=2, stock=10):
    product = _product(stock=stock)
    order = _order(customer)
    item = _item(order, product, quantity=qty)
    with transaction.atomic():
        place_order_inventory(order.pk)
    order.refresh_from_db()
    product.refresh_from_db()
    return order, item, product


def _cancel_url(order):
    return reverse('customers:order_cancel', args=[order.pk])


def _post_cancel(client, order, **data):
    return client.post(_cancel_url(order), data)


# ══════════════════════════════════════════════════════════════════════════════
# A. Eligibility
# ══════════════════════════════════════════════════════════════════════════════

class CancellationEligibilityTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        establish_otp_proof(self.client, self.customer)

    def test_owner_can_cancel_unpaid_awaiting_payment_order(self):
        order = _order(self.customer)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertIsNotNone(order.cancelled_at)
        self.assertIsNotNone(order.updated_at)
        self.assertTrue(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )

    def test_paid_awaiting_payment_order_cannot_be_cancelled(self):
        order = _order(self.customer, is_paid=True)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.cancelled_at)
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(action='order.cancel', object_id=str(order.pk)).exists()
        )

    def test_preparing_order_cannot_be_cancelled(self):
        order = _order(self.customer, status='preparing', is_paid=True)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )

    def test_ready_order_cannot_be_cancelled(self):
        order = _order(self.customer, status='ready', is_paid=True)
        _post_cancel(self.client, order)
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )

    def test_completed_order_cannot_be_cancelled(self):
        order = _order(
            self.customer, status='completed', is_paid=True,
            completed_at=timezone.now(),
        )
        _post_cancel(self.client, order)
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )

    def test_already_cancelled_order_is_idempotent(self):
        order = _order(self.customer)
        first = _post_cancel(self.client, order, reason='first')
        second = _post_cancel(self.client, order, reason='second')
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(
            CustomerOrderCancellation.objects.filter(order=order).count(), 1,
        )
        record = CustomerOrderCancellation.objects.get(order=order)
        self.assertEqual(record.reason, 'first')
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.cancel', object_id=str(order.pk),
            ).count(),
            1,
        )

    def test_missing_order_returns_404(self):
        response = self.client.post(
            reverse('customers:order_cancel', args=[999999]),
        )
        self.assertEqual(response.status_code, 404)

    def test_another_customers_order_returns_404(self):
        other = _customer()
        order = _order(other)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 404)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')

    def test_guest_order_cannot_be_cancelled_through_customer_endpoint(self):
        order = _order(customer=None)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 404)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')

    def test_staff_account_cannot_use_customer_cancellation_endpoint(self):
        order = _order(self.customer)
        for staff in (_cashier(), _admin()):
            client = Client()
            establish_otp_proof(client, staff)
            response = _post_cancel(client, order)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, reverse('menu:index'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')


# ══════════════════════════════════════════════════════════════════════════════
# B. HTTP / security
# ══════════════════════════════════════════════════════════════════════════════

class CancellationHttpSecurityTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.order = _order(self.customer)
        establish_otp_proof(self.client, self.customer)

    def test_get_is_rejected(self):
        response = self.client.get(_cancel_url(self.order))
        self.assertEqual(response.status_code, 405)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'awaiting_payment')

    def test_post_without_csrf_token_is_rejected(self):
        csrf_client = Client(enforce_csrf_checks=True)
        establish_otp_proof(csrf_client, self.customer)
        response = csrf_client.post(_cancel_url(self.order), {'reason': 'x'})
        self.assertEqual(response.status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'awaiting_payment')

    def test_unauthenticated_access_redirects_to_login(self):
        anon = Client()
        response = anon.post(_cancel_url(self.order))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('/accounts/login/'))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'awaiting_payment')

    def test_client_supplied_fields_cannot_bypass_server_checks(self):
        other = _customer()
        response = self.client.post(_cancel_url(self.order), {
            'reason': 'changed mind',
            'status': 'preparing',
            'is_paid': '1',
            'customer': str(other.pk),
            'order_id': str(self.order.pk),
        })
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        # The server ignored status/is_paid/customer and applied the approved
        # cancellation path for this owner's awaiting_payment unpaid order.
        self.assertEqual(self.order.status, 'cancelled')
        self.assertFalse(self.order.is_paid)
        self.assertEqual(self.order.customer_id, self.customer.pk)

    def test_oversized_reason_is_rejected_without_mutation(self):
        order = _order(self.customer)
        response = self.client.post(
            _cancel_url(order), {'reason': 'x' * 501},
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(action='order.cancel', object_id=str(order.pk)).exists()
        )


# ══════════════════════════════════════════════════════════════════════════════
# C. GCash safeguards
# ══════════════════════════════════════════════════════════════════════════════

class NegotiationGCashCancellationTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        establish_otp_proof(self.client, self.customer)

    def _pending_gcash_order(self, **kwargs):
        order = _order(
            self.customer,
            payment_method='gcash',
            gcash_status='pending',
            gcash_reference='REF-P7-001',
            gcash_submitted_at=timezone.now(),
            **kwargs,
        )
        order.gcash_proof.name = 'gcash_proofs/proof-p7.jpg'
        order.save(update_fields=['gcash_proof'])
        return order

    def test_unpaid_pending_gcash_order_can_be_cancelled_and_proof_preserved(self):
        order = self._pending_gcash_order()
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.gcash_reference, 'REF-P7-001')
        self.assertEqual(order.gcash_proof.name, 'gcash_proofs/proof-p7.jpg')
        self.assertIsNotNone(order.gcash_submitted_at)

    def test_cancelled_order_cannot_be_verified_as_paid(self):
        order = self._pending_gcash_order()
        _post_cancel(self.client, order)
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        response = staff_client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertEqual(order.gcash_status, 'pending')
        self.assertIsNone(order.paid_at)

    def test_cancelled_order_cannot_move_to_preparing_via_status_endpoint(self):
        order = self._pending_gcash_order()
        _post_cancel(self.client, order)
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        response = staff_client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'preparing'},
        )
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)

    def test_cancelled_order_cannot_be_paid_through_process_payment(self):
        order = self._pending_gcash_order()
        _post_cancel(self.client, order)
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        response = staff_client.post(
            reverse('orders:process_payment', args=[order.pk]),
            {'amount_paid': '500', 'payment_method': 'gcash'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)

    def test_valid_gcash_verification_still_works_for_eligible_order(self):
        order = self._pending_gcash_order()
        order.total = Decimal('100.00')
        order.save(update_fields=['total'])
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        response = staff_client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertTrue(order.is_paid)
        self.assertEqual(order.gcash_status, 'verified')

    def test_rejected_gcash_submission_for_eligible_order_still_works(self):
        order = self._pending_gcash_order()
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        response = staff_client.post(
            reverse('orders:reject_gcash_payment', args=[order.pk]),
            {'rejection_note': 'invalid reference'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(order.is_paid)


# ══════════════════════════════════════════════════════════════════════════════
# D. Delivery safeguards
# ══════════════════════════════════════════════════════════════════════════════

class CustomerCancellationDeliveryTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        establish_otp_proof(self.client, self.customer)

    def _approved_quotation(self, order, fee=Decimal('50.00')):
        order.delivery_fee = fee
        order.quoted_delivery_fee = fee
        order.save(update_fields=['delivery_fee', 'quoted_delivery_fee'])
        return DeliveryQuotation.objects.create(
            order=order,
            version=1,
            status=DeliveryQuotation.STATUS_APPROVED,
            quoted_fee=fee,
            created_by=self.cashier,
            approved_at=timezone.now(),
            zone_name_snapshot='Purok 1',
            zone_area_snapshot='Purok 1',
        )

    def test_unpaid_delivery_order_without_quotation_can_be_cancelled(self):
        order = _order(self.customer, order_type='delivery', payment_method='cash')
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')

    def test_unpaid_delivery_order_with_approved_quotation_can_be_cancelled(self):
        order = _order(
            self.customer, order_type='delivery', payment_method='cash',
            delivery_address='123 Test St', barangay='Purok 1',
        )
        quotation = self._approved_quotation(order)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        quotation.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(order.delivery_fee, Decimal('50.00'))
        self.assertEqual(order.quoted_delivery_fee, Decimal('50.00'))
        self.assertEqual(quotation.status, 'approved')
        self.assertEqual(quotation.quoted_fee, Decimal('50.00'))
        self.assertIsNotNone(quotation.approved_at)

    def test_delivery_already_in_preparation_cannot_be_customer_cancelled(self):
        order = _order(
            self.customer, order_type='delivery', status='preparing',
            payment_method='cash', is_paid=False,
            delivery_confirmed_at=timezone.now(),
            delivery_confirmed_by=self.cashier,
        )
        self._approved_quotation(order)
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertIsNone(order.cancelled_at)
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )

    def test_cod_collection_cannot_be_recorded_for_cancelled_order(self):
        order = _order(
            self.customer, order_type='delivery', status='cancelled',
            payment_method='cash',
        )
        self.assertIn(
            'cancelled', cod_collection_error(order).lower(),
        )
        with self.assertRaises(ValueError):
            record_cod_collection(order.pk, Decimal('100.00'), self.cashier)


# ══════════════════════════════════════════════════════════════════════════════
# E. Optional reason and safe rendering
# ══════════════════════════════════════════════════════════════════════════════

class CustomerCancellationReasonTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        establish_otp_proof(self.client, self.customer)

    def test_cancellation_succeeds_without_reason(self):
        order = _order(self.customer)
        _post_cancel(self.client, order)
        record = CustomerOrderCancellation.objects.get(order=order)
        self.assertEqual(record.reason, '')
        self.assertEqual(record.cancelled_by_id, self.customer.pk)

    def test_cancellation_succeeds_with_valid_reason(self):
        order = _order(self.customer)
        _post_cancel(self.client, order, reason='  Ordered by mistake  ')
        record = CustomerOrderCancellation.objects.get(order=order)
        self.assertEqual(record.reason, 'Ordered by mistake')

    def test_reason_visible_to_owner_and_staff_but_escaped(self):
        order = _order(self.customer)
        payload = '<script>alert("xss")</script> changed my mind'
        _post_cancel(self.client, order, reason=payload)

        customer_resp = self.client.get(
            reverse('customers:order_detail', args=[order.pk]),
        )
        self.assertEqual(customer_resp.status_code, 200)
        self.assertContains(customer_resp, '&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;', html=False)
        self.assertNotContains(customer_resp, '<script>alert("xss")</script>')

        staff_client = Client()
        establish_otp_proof(staff_client, _cashier())
        staff_resp = staff_client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(staff_resp.status_code, 200)
        self.assertContains(staff_resp, 'Customer Cancellation')
        self.assertContains(staff_resp, '&lt;script&gt;', html=False)
        self.assertNotContains(staff_resp, '<script>alert("xss")</script>')

    def test_other_customer_cannot_view_reason(self):
        order = _order(self.customer)
        _post_cancel(self.client, order, reason='private reason')
        other = _customer()
        other_client = Client()
        establish_otp_proof(other_client, other)
        response = other_client.get(
            reverse('customers:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, 'private reason', status_code=404)

    def test_audit_metadata_does_not_contain_raw_reason(self):
        order = _order(self.customer)
        reason = 'very private cancellation detail'
        _post_cancel(self.client, order, reason=reason)
        entry = AuditLog.objects.get(action='order.cancel', object_id=str(order.pk))
        self.assertEqual(entry.user_id, self.customer.pk)
        self.assertNotIn(reason, entry.detail)
        self.assertIn(order.order_number, entry.detail)

    def test_reason_is_not_mixed_into_inventory_dispositions(self):
        order, item, _prod = _placed_legacy_order(self.customer)
        _post_cancel(self.client, order, reason='reason text')
        disp = OrderCancellationDisposition.objects.get(order=order, order_item=item)
        self.assertNotIn('reason text', disp.note)
        self.assertEqual(disp.source, 'system_unpaid')

    def test_invalid_oversized_reason_does_not_mutate_order(self):
        order = _order(self.customer)
        response = self.client.post(
            _cancel_url(order), {'reason': 'y' * 1000}, follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '500 characters or fewer')
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(action='order.cancel', object_id=str(order.pk)).exists()
        )


# ══════════════════════════════════════════════════════════════════════════════
# F. Inventory and atomicity
# ══════════════════════════════════════════════════════════════════════════════

class CustomerCancellationInventoryTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        establish_otp_proof(self.client, self.customer)

    def test_legacy_stock_restored_exactly_once_and_disposition_created(self):
        order, item, product = _placed_legacy_order(self.customer, qty=2, stock=10)
        self.assertEqual(product.stock_quantity, 8)
        self.assertTrue(order.stock_deducted)

        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.stock_deducted)
        self.assertEqual(product.stock_quantity, 10)

        disp = OrderCancellationDisposition.objects.get(order=order, order_item=item)
        self.assertEqual(disp.source, 'system_unpaid')
        self.assertEqual(disp.prepared_units, 0)
        self.assertEqual(disp.unprepared_units, 2)
        self.assertEqual(disp.discarded_units, 0)
        self.assertEqual(
            InventoryLog.objects.filter(product=product, action='adjustment').count(),
            1,
        )

    def test_repeated_cancellation_does_not_restore_inventory_again(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        _post_cancel(self.client, order)
        _post_cancel(self.client, order, reason='again')
        product.refresh_from_db()
        self.assertEqual(product.stock_quantity, 10)
        self.assertEqual(
            InventoryLog.objects.filter(product=product, action='adjustment').count(),
            1,
        )
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=order).count(), 1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.cancel', object_id=str(order.pk),
            ).count(),
            1,
        )

    def test_ingredient_and_packaging_reservations_released_exactly_once(self):
        product, ingr_item, pkg_item, _recipe, _rule = _ingredient_product(
            pkg_item=_packaging_item(),
            qty_per_unit=Decimal('10.000'),
            pkg_qty=Decimal('1.000'),
        )
        order = _order(self.customer, order_type='dine_in')
        _item(
            order, product, quantity=1,
            mode=OrderItem.INVENTORY_MODE_INGREDIENT,
        )
        with transaction.atomic():
            place_order_inventory(order.pk)
        order.refresh_from_db()
        ingr_item.refresh_from_db()
        pkg_item.refresh_from_db()
        reservation = OrderIngredientReservation.objects.get(order=order)
        self.assertEqual(reservation.status, 'reserved')
        self.assertEqual(ingr_item.reserved_quantity, Decimal('10.000'))
        self.assertEqual(pkg_item.reserved_quantity, Decimal('1.000'))

        _post_cancel(self.client, order)
        order.refresh_from_db()
        ingr_item.refresh_from_db()
        pkg_item.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(reservation.status, 'released')
        self.assertEqual(ingr_item.reserved_quantity, Decimal('0.000'))
        self.assertEqual(pkg_item.reserved_quantity, Decimal('0.000'))
        self.assertEqual(ingr_item.on_hand_quantity, Decimal('1000.000'))
        self.assertEqual(pkg_item.on_hand_quantity, Decimal('500.000'))

        releases = IngredientMovementLog.objects.filter(
            order=order,
            movement_type=IngredientMovementLog.MOVEMENT_RESERVATION_RELEASE,
        )
        self.assertEqual(releases.count(), 2)
        self.assertEqual(
            set(releases.values_list('inventory_item_id', flat=True)),
            {ingr_item.pk, pkg_item.pk},
        )

        # Duplicate request must not add release movements.
        _post_cancel(self.client, order, reason='second')
        self.assertEqual(
            IngredientMovementLog.objects.filter(
                order=order,
                movement_type=IngredientMovementLog.MOVEMENT_RESERVATION_RELEASE,
            ).count(),
            2,
        )

    def test_failure_during_cancellation_rolls_back_all_side_effects(self):
        order, item, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        with patch(
            'apps.orders.services.log_action',
            side_effect=DatabaseError('audit unavailable'),
        ):
            with self.assertRaises(DatabaseError):
                self.client.post(_cancel_url(order), {'reason': 'rollback'})
        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.cancelled_at)
        self.assertTrue(order.stock_deducted)
        self.assertEqual(product.stock_quantity, 8)
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )
        self.assertFalse(
            OrderCancellationDisposition.objects.filter(order=order).exists()
        )
        self.assertEqual(
            InventoryLog.objects.filter(product=product, action='adjustment').count(),
            0,
        )
        self.assertFalse(
            AuditLog.objects.filter(action='order.cancel', object_id=str(order.pk)).exists()
        )

    def test_existing_staff_cancellation_still_works(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        cashier_client = Client()
        establish_otp_proof(cashier_client, _cashier())
        response = cashier_client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'cancelled'},
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(product.stock_quantity, 10)
        # Staff cancellation must not create a customer cancellation record.
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )


# ══════════════════════════════════════════════════════════════════════════════
# G. UI and regression
# ══════════════════════════════════════════════════════════════════════════════

class CustomerCancellationUiRegressionTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        establish_otp_proof(self.client, self.customer)

    def test_cancel_action_shown_only_for_eligible_order(self):
        eligible = _order(self.customer)
        eligible_resp = self.client.get(
            reverse('customers:order_detail', args=[eligible.pk]),
        )
        self.assertContains(eligible_resp, 'Cancel Order')
        self.assertContains(eligible_resp, 'name="reason"')
        self.assertContains(eligible_resp, 'maxlength="500"')

        ineligible_cases = [
            {'is_paid': True},
            {'status': 'preparing'},
            {'status': 'ready'},
            {'status': 'completed'},
            {'status': 'cancelled'},
        ]
        for overrides in ineligible_cases:
            order = _order(self.customer, **overrides)
            resp = self.client.get(
                reverse('customers:order_detail', args=[order.pk]),
            )
            self.assertNotContains(resp, 'Cancel Order')
            self.assertNotContains(resp, reverse(
                'customers:order_cancel', args=[order.pk],
            ))

    def test_existing_track_action_preserved(self):
        order = _order(self.customer)
        resp = self.client.get(
            reverse('customers:order_detail', args=[order.pk]),
        )
        self.assertContains(resp, reverse(
            'orders:order_tracker', args=[order.tracking_token],
        ))
        self.assertContains(resp, reverse('customers:order_list'))

    def test_customer_order_history_remains_owner_only(self):
        order = _order(self.customer)
        _post_cancel(self.client, order, reason='cust reason')
        other = _customer()
        other_client = Client()
        establish_otp_proof(other_client, other)
        list_resp = other_client.get(reverse('customers:order_list'))
        self.assertNotContains(list_resp, order.order_number)
        detail_resp = other_client.get(
            reverse('customers:order_detail', args=[order.pk]),
        )
        self.assertEqual(detail_resp.status_code, 404)

    def test_guest_checkout_behavior_unchanged(self):
        # Guest checkout still creates an unowned awaiting_payment order and
        # no customer cancellation record.
        product = _product()
        client = Client()
        session = client.session
        session['_seed'] = 'x'
        session.save()
        from apps.orders.models import Cart, CartItem
        cart, _ = Cart.objects.get_or_create(session_key=session.session_key)
        CartItem.objects.create(
            cart=cart, product=product, size='none', quantity=1,
            unit_price=product.get_price_for_size('none'),
        )
        response = client.post(reverse('orders:checkout'), {
            'customer_name': 'Guest P7',
            'order_type': 'takeout',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(customer_name='Guest P7')
        self.assertIsNone(order.customer_id)
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(
            CustomerOrderCancellation.objects.filter(order=order).exists()
        )
