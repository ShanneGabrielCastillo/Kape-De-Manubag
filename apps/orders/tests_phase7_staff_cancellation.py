"""Phase 7 Step 3 corrections: staff cancellation audit idempotency and strictness.

Covers:
- customer cancellation followed by staff cancellation creates one audit entry;
- repeated staff cancellation creates no duplicate audit or side effects;
- normal staff cancellation still works;
- strict audit failure rolls back order, stock, dispositions and reservations.
"""
from decimal import Decimal
from unittest.mock import patch

from django.db import DatabaseError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog
from apps.customers.tests_phase7_customer_cancellation import (
    _cashier,
    _customer,
    _item,
    _order,
    _placed_legacy_order,
    _post_cancel,
)
from apps.inventory.models import IngredientMovementLog, InventoryLog
from apps.orders.models import (
    CustomerOrderCancellation,
    OrderCancellationDisposition,
    OrderIngredientReservation,
    OrderItem,
)
from apps.orders.services import place_order_inventory
from apps.orders.tests_phase5b import _ingredient_product, _packaging_item


def _staff_cancel_url(order):
    return reverse('orders:update_status', args=[order.pk])


def _post_staff_cancel(client, order, **extra):
    data = {'status': 'cancelled'}
    data.update(extra)
    return client.post(_staff_cancel_url(order), data)


def _cancel_audit_count(order):
    return AuditLog.objects.filter(
        action='order.cancel', object_id=str(order.pk),
    ).count()


class StaffCancellationAuditTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.customer_client = Client()
        establish_otp_proof(self.customer_client, self.customer)
        self.staff_client = Client()
        establish_otp_proof(self.staff_client, self.cashier)

    def test_customer_then_staff_cancel_creates_one_audit_entry(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        self.assertEqual(_post_cancel(self.customer_client, order).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(_cancel_audit_count(order), 1)
        customer_entry = AuditLog.objects.get(
            action='order.cancel', object_id=str(order.pk),
        )
        self.assertEqual(customer_entry.user_id, self.customer.pk)

        response = _post_staff_cancel(self.staff_client, order)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'status': 'Cancelled'})
        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(product.stock_quantity, 10)
        self.assertEqual(
            CustomerOrderCancellation.objects.filter(order=order).count(), 1,
        )
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=order).count(), 1,
        )
        self.assertEqual(
            InventoryLog.objects.filter(
                product=product, action='adjustment',
            ).count(),
            1,
        )
        self.assertEqual(_cancel_audit_count(order), 1)
        self.assertEqual(
            AuditLog.objects.get(
                action='order.cancel', object_id=str(order.pk),
            ).user_id,
            self.customer.pk,
        )

    def test_repeated_staff_cancel_creates_one_audit_and_no_duplicate_side_effects(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        first = _post_staff_cancel(self.staff_client, order)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['success'])
        second = _post_staff_cancel(self.staff_client, order)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), {'success': True, 'status': 'Cancelled'})

        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(product.stock_quantity, 10)
        self.assertEqual(_cancel_audit_count(order), 1)
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=order).count(), 1,
        )
        self.assertEqual(
            InventoryLog.objects.filter(
                product=product, action='adjustment',
            ).count(),
            1,
        )

    def test_normal_staff_cancellation_still_works(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        response = _post_staff_cancel(self.staff_client, order)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertIsNotNone(order.cancelled_at)
        self.assertFalse(order.stock_deducted)
        self.assertEqual(product.stock_quantity, 10)
        disp = OrderCancellationDisposition.objects.get(order=order)
        self.assertEqual(disp.source, 'system_unpaid')
        entry = AuditLog.objects.get(
            action='order.cancel', object_id=str(order.pk),
        )
        self.assertEqual(entry.user_id, self.cashier.pk)
        self.assertIn('was awaiting_payment', entry.detail)


class StaffCancellationStrictAuditTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.staff_client = Client()
        establish_otp_proof(self.staff_client, self.cashier)

    def test_audit_failure_rolls_back_legacy_cancellation(self):
        order, _item_obj, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        order.refresh_from_db()
        product.refresh_from_db()
        stock_before = product.stock_quantity
        inventory_logs_before = InventoryLog.objects.filter(
            product=product,
        ).count()
        dispositions_before = OrderCancellationDisposition.objects.filter(
            order=order,
        ).count()
        audit_before = _cancel_audit_count(order)

        with patch.object(
            AuditLog.objects, 'create', side_effect=DatabaseError('audit down'),
        ):
            with self.assertRaises(DatabaseError):
                _post_staff_cancel(self.staff_client, order)

        order.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.cancelled_at)
        self.assertTrue(order.stock_deducted)
        self.assertEqual(product.stock_quantity, stock_before)
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=order).count(),
            dispositions_before,
        )
        self.assertEqual(
            InventoryLog.objects.filter(product=product).count(),
            inventory_logs_before,
        )
        self.assertEqual(_cancel_audit_count(order), audit_before)

    def test_audit_failure_rolls_back_reservations_and_cancellation_records(self):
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
        reservation_before = {
            'status': reservation.status,
            'ingr_on_hand': ingr_item.on_hand_quantity,
            'ingr_reserved': ingr_item.reserved_quantity,
            'pkg_on_hand': pkg_item.on_hand_quantity,
            'pkg_reserved': pkg_item.reserved_quantity,
            'movements': IngredientMovementLog.objects.filter(order=order).count(),
            'dispositions': OrderCancellationDisposition.objects.filter(
                order=order,
            ).count(),
        }
        self.assertEqual(reservation_before['status'], 'reserved')
        self.assertEqual(reservation_before['ingr_reserved'], Decimal('10.000'))
        self.assertEqual(reservation_before['pkg_reserved'], Decimal('1.000'))

        with patch.object(
            AuditLog.objects, 'create', side_effect=DatabaseError('audit down'),
        ):
            with self.assertRaises(DatabaseError):
                _post_staff_cancel(self.staff_client, order)

        order.refresh_from_db()
        ingr_item.refresh_from_db()
        pkg_item.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.cancelled_at)
        self.assertEqual(reservation.status, reservation_before['status'])
        self.assertEqual(ingr_item.on_hand_quantity, reservation_before['ingr_on_hand'])
        self.assertEqual(ingr_item.reserved_quantity, reservation_before['ingr_reserved'])
        self.assertEqual(pkg_item.on_hand_quantity, reservation_before['pkg_on_hand'])
        self.assertEqual(pkg_item.reserved_quantity, reservation_before['pkg_reserved'])
        self.assertEqual(
            IngredientMovementLog.objects.filter(order=order).count(),
            reservation_before['movements'],
        )
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=order).count(),
            reservation_before['dispositions'],
        )
        self.assertEqual(_cancel_audit_count(order), 0)
