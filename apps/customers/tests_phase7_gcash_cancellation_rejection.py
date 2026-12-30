"""Phase 7 Step 3 follow-up tests: staff rejection of pending GCash proof on
customer-cancelled orders.

Covers cancelled-order rejection, preserved payment/proof data, inventory and
finance safety, blocked verification, authorization, strict audit, rejection
note validation, and staff UI exposure.
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog
from apps.customers.tests_phase7_customer_cancellation import (
    _admin,
    _cashier,
    _customer,
    _item,
    _order,
    _placed_legacy_order,
    _post_cancel,
    _product,
)
from apps.finance.models import DailyFinance
from apps.inventory.models import (
    IngredientMovementLog,
    InventoryLog,
)
from apps.orders.models import (
    CODCollection,
    CustomerOrderCancellation,
    Order,
    OrderCancellationDisposition,
    OrderIngredientReservation,
    OrderItem,
)
from apps.orders.services import place_order_inventory
from apps.orders.tests_phase5b import _ingredient_product, _packaging_item, _uid

User = get_user_model()
PASSWORD = 'phase7-reject-test-pass'


class CancelledOrderGcashRejectionTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.admin = _admin()
        self.kitchen = User.objects.create_user(
            username=f'p7kitchen_{_uid()}',
            password=PASSWORD,
            role='kitchen_staff',
            email=f'p7kitchen_{_uid()}@example.com',
        )
        self.client = Client()
        establish_otp_proof(self.client, self.customer)
        self.staff_client = Client()
        establish_otp_proof(self.staff_client, self.cashier)

    def _cancel_url(self, order):
        return reverse('orders:reject_gcash_payment', args=[order.pk])

    def _placed_legacy_pending_gcash_order(self):
        order, item, product = _placed_legacy_order(
            self.customer, qty=2, stock=10,
        )
        order.payment_method = 'gcash'
        order.gcash_status = 'pending'
        order.gcash_reference = 'REF-P7-LEGACY'
        order.gcash_submitted_at = timezone.now()
        order.save(update_fields=[
            'payment_method', 'gcash_status', 'gcash_reference',
            'gcash_submitted_at',
        ])
        order.gcash_proof.name = 'gcash_proofs/proof-p7.jpg'
        order.save(update_fields=['gcash_proof'])
        return order, item, product

    def _placed_ingredient_pending_gcash_order(self):
        product, ingr_item, pkg_item, _recipe, _rule = _ingredient_product(
            pkg_item=_packaging_item(),
            qty_per_unit=Decimal('10.000'),
            pkg_qty=Decimal('1.000'),
        )
        order = _order(
            self.customer, order_type='dine_in',
            payment_method='gcash', gcash_status='pending',
            gcash_reference='REF-P7-ING', gcash_submitted_at=timezone.now(),
        )
        _item(
            order, product, quantity=1,
            mode=OrderItem.INVENTORY_MODE_INGREDIENT,
        )
        with transaction.atomic():
            place_order_inventory(order.pk)
        order.refresh_from_db()
        return order, ingr_item, pkg_item

    def _cancelled_pending_gcash_order(self):
        order, item, product = self._placed_legacy_pending_gcash_order()
        response = _post_cancel(self.client, order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(order.gcash_status, 'pending')
        return order, item, product

    # ── A. Cancelled-order rejection ───────────────────────────────────────

    def test_staff_can_reject_pending_gcash_proof_on_cancelled_order(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        amount_paid_before = order.amount_paid
        submitted_at_before = order.gcash_submitted_at
        proof_before = order.gcash_proof.name
        reference_before = order.gcash_reference

        response = self.staff_client.post(
            self._cancel_url(order),
            {'rejection_note': 'Reference not found'},
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['order_number'], order.order_number)
        self.assertIn('remains cancelled', data['message'])

        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(order.gcash_notes, 'Reference not found')
        self.assertEqual(order.gcash_verified_by_id, self.cashier.pk)
        self.assertIsNotNone(order.gcash_verified_at)
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.amount_paid, amount_paid_before)
        self.assertEqual(order.gcash_reference, reference_before)
        self.assertEqual(order.gcash_submitted_at, submitted_at_before)
        self.assertEqual(order.gcash_proof.name, proof_before)

    def test_admin_can_reject_cancelled_pending_gcash_proof(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        admin_client = Client()
        establish_otp_proof(admin_client, self.admin)

        response = admin_client.post(
            self._cancel_url(order), {'rejection_note': 'Invalid reference'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(order.gcash_verified_by_id, self.admin.pk)
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)

    # ── B. Inventory and finance ───────────────────────────────────────────

    def test_rejection_does_not_change_inventory_finance_or_cancellation_records(self):
        legacy_order, _legacy_item, legacy_product = (
            self._cancelled_pending_gcash_order()
        )
        legacy_product.refresh_from_db()
        ing_order, ingr_item, pkg_item = (
            self._placed_ingredient_pending_gcash_order()
        )
        _post_cancel(self.client, ing_order)
        ing_order.refresh_from_db()
        ingr_item.refresh_from_db()
        pkg_item.refresh_from_db()

        disposal_counts_before = {
            o.pk: OrderCancellationDisposition.objects.filter(order=o).count()
            for o in (legacy_order, ing_order)
        }
        inventory_logs_before = InventoryLog.objects.count()
        movement_logs_before = IngredientMovementLog.objects.count()
        reservation_before = OrderIngredientReservation.objects.get(order=ing_order)
        reservation_status_before = reservation_before.status
        daily_finance_before = DailyFinance.objects.count()
        cod_before = CODCollection.objects.count()
        cancellation_records_before = CustomerOrderCancellation.objects.count()
        legacy_stock_before = legacy_product.stock_quantity
        ingr_on_hand_before = ingr_item.on_hand_quantity
        pkg_on_hand_before = pkg_item.on_hand_quantity

        for order in (legacy_order, ing_order):
            response = self.staff_client.post(
                self._cancel_url(order), {'rejection_note': 'Duplicate payment'},
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()['success'])

        legacy_product.refresh_from_db()
        ingr_item.refresh_from_db()
        pkg_item.refresh_from_db()
        reservation_before.refresh_from_db()
        self.assertEqual(
            {
                o.pk: OrderCancellationDisposition.objects.filter(order=o).count()
                for o in (legacy_order, ing_order)
            },
            disposal_counts_before,
        )
        self.assertEqual(InventoryLog.objects.count(), inventory_logs_before)
        self.assertEqual(
            IngredientMovementLog.objects.count(), movement_logs_before,
        )
        self.assertEqual(reservation_before.status, reservation_status_before)
        self.assertEqual(reservation_before.status, 'released')
        self.assertEqual(DailyFinance.objects.count(), daily_finance_before)
        self.assertEqual(CODCollection.objects.count(), cod_before)
        self.assertEqual(
            CustomerOrderCancellation.objects.count(),
            cancellation_records_before,
        )
        self.assertEqual(legacy_product.stock_quantity, legacy_stock_before)
        self.assertEqual(ingr_item.on_hand_quantity, ingr_on_hand_before)
        self.assertEqual(pkg_item.on_hand_quantity, pkg_on_hand_before)
        legacy_order.refresh_from_db()
        ing_order.refresh_from_db()
        self.assertEqual(legacy_order.status, 'cancelled')
        self.assertEqual(ing_order.status, 'cancelled')
        self.assertFalse(legacy_order.is_paid)
        self.assertFalse(ing_order.is_paid)

    # ── C. Verification protection ─────────────────────────────────────────

    def test_cancelled_order_cannot_be_verified_before_or_after_rejection(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        verify_url = reverse('orders:verify_gcash_payment', args=[order.pk])

        before = self.staff_client.post(verify_url)
        self.assertEqual(before.status_code, 400)
        self.assertFalse(before.json()['success'])

        reject = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': 'Unverifiable'},
        )
        self.assertEqual(reject.status_code, 200)

        after = self.staff_client.post(verify_url)
        self.assertEqual(after.status_code, 400)
        self.assertFalse(after.json()['success'])

        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertIsNone(order.cashier_id)

    def test_valid_verification_for_awaiting_payment_order_still_works(self):
        order = _order(
            self.customer,
            payment_method='gcash',
            gcash_status='pending',
            gcash_reference='REF-AWAIT-OK',
            gcash_submitted_at=timezone.now(),
            total=Decimal('100.00'),
        )
        response = self.staff_client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertTrue(order.is_paid)
        self.assertEqual(order.gcash_status, 'verified')

    # ── D. Idempotency and authorization ───────────────────────────────────

    def test_second_rejection_fails_and_creates_no_extra_audit(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        first = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': 'First note'},
        )
        self.assertEqual(first.status_code, 200)
        audits_before = AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        ).count()
        self.assertEqual(audits_before, 1)

        second = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': 'Second note'},
        )
        self.assertEqual(second.status_code, 400)
        self.assertFalse(second.json()['success'])

        order.refresh_from_db()
        self.assertEqual(order.gcash_notes, 'First note')
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.gcash_rejected', object_id=str(order.pk),
            ).count(),
            1,
        )

    def test_get_is_rejected_without_changes(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.get(self._cancel_url(order))
        self.assertEqual(response.status_code, 405)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        ).exists())

    def test_anonymous_customer_and_kitchen_cannot_reject(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        url = self._cancel_url(order)

        anonymous = Client().post(url, {'rejection_note': 'anon'})
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous.url.startswith('/accounts/login/'))

        customer_client = Client()
        establish_otp_proof(customer_client, self.customer)
        customer_resp = customer_client.post(url, {'rejection_note': 'customer'})
        self.assertEqual(customer_resp.status_code, 302)
        self.assertEqual(customer_resp.url, reverse('menu:index'))

        kitchen_client = Client()
        establish_otp_proof(kitchen_client, self.kitchen)
        kitchen_resp = kitchen_client.post(url, {'rejection_note': 'kitchen'})
        self.assertEqual(kitchen_resp.status_code, 302)
        self.assertEqual(kitchen_resp.url, reverse('menu:index'))

        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.gcash_notes, '')
        self.assertEqual(order.status, 'cancelled')
        self.assertIsNone(order.gcash_verified_by_id)
        self.assertFalse(AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        ).exists())

    def test_completed_and_preparing_orders_cannot_be_rejected(self):
        for status in ('completed', 'preparing'):
            order = _order(
                self.customer,
                status=status,
                payment_method='gcash',
                gcash_status='pending',
                gcash_reference=f'REF-{status.upper()}',
                gcash_submitted_at=timezone.now(),
            )
            response = self.staff_client.post(
                self._cancel_url(order), {'rejection_note': 'not allowed'},
            )
            self.assertEqual(response.status_code, 400)
            self.assertFalse(response.json()['success'])
            order.refresh_from_db()
            self.assertEqual(order.gcash_status, 'pending')
            self.assertEqual(order.gcash_notes, '')
            self.assertEqual(order.status, status)
            self.assertFalse(AuditLog.objects.filter(
                action='order.gcash_rejected', object_id=str(order.pk),
            ).exists())

    # ── E. Audit ───────────────────────────────────────────────────────────

    def test_audit_records_staff_actor_without_rejection_note_text(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        secret_note = 'private rejection note text'
        response = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': secret_note},
        )
        self.assertEqual(response.status_code, 200)

        entries = AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        )
        self.assertEqual(entries.count(), 1)
        entry = entries.get()
        self.assertEqual(entry.user_id, self.cashier.pk)
        self.assertEqual(entry.object_type, 'order')
        self.assertNotIn(secret_note, entry.detail)
        self.assertIn('order_status=cancelled', entry.detail)
        order.refresh_from_db()
        self.assertEqual(order.gcash_notes, secret_note)

    def test_audit_failure_rolls_back_rejection(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        with patch.object(
            AuditLog.objects, 'create', side_effect=DatabaseError('audit down'),
        ):
            with self.assertRaises(DatabaseError):
                self.staff_client.post(
                    self._cancel_url(order),
                    {'rejection_note': 'should roll back'},
                )
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.gcash_notes, '')
        self.assertIsNone(order.gcash_verified_at)
        self.assertIsNone(order.gcash_verified_by_id)
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertFalse(AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        ).exists())

    # ── F. Input validation ────────────────────────────────────────────────

    def test_empty_rejection_note_is_supported(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.post(self._cancel_url(order), {})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(order.gcash_notes, '')

    def test_oversized_note_is_rejected_without_state_changes(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': 'x' * 501},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])
        self.assertIn('500 characters or fewer', response.json()['error'])
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.gcash_notes, '')
        self.assertIsNone(order.gcash_verified_at)
        self.assertIsNone(order.gcash_verified_by_id)
        self.assertEqual(order.status, 'cancelled')
        self.assertFalse(order.is_paid)
        self.assertFalse(AuditLog.objects.filter(
            action='order.gcash_rejected', object_id=str(order.pk),
        ).exists())

    def test_maximum_length_note_is_accepted(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        note = 'z' * 500
        response = self.staff_client.post(
            self._cancel_url(order), {'rejection_note': note},
        )
        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertEqual(order.gcash_notes, note)

    # ── G. Staff UI ────────────────────────────────────────────────────────

    def test_cancelled_order_detail_exposes_reject_action_only(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('This order is cancelled.', content)
        self.assertIn('REF-P7-LEGACY', content)
        self.assertIn('Reject Payment', content)
        self.assertIn(
            reverse('orders:reject_gcash_payment', args=[order.pk]), content,
        )
        self.assertNotIn(
            reverse('orders:verify_gcash_payment', args=[order.pk]), content,
        )

    def test_awaiting_payment_order_detail_keeps_verify_and_reject_controls(self):
        order = _order(
            self.customer,
            payment_method='gcash',
            gcash_status='pending',
            gcash_reference='REF-AWAIT-UI',
            gcash_submitted_at=timezone.now(),
        )
        response = self.staff_client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Verify Payment', content)
        self.assertIn('Reject Payment', content)
        self.assertIn(
            reverse('orders:verify_gcash_payment', args=[order.pk]), content,
        )
        self.assertIn(
            reverse('orders:reject_gcash_payment', args=[order.pk]), content,
        )

    def test_order_list_cancelled_pending_shows_review_not_verify(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.get(reverse('orders:order_list'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('js-gcash-review', content)
        self.assertIn(
            reverse('orders:reject_gcash_payment', args=[order.pk]), content,
        )
        self.assertNotIn(
            reverse('orders:verify_gcash_payment', args=[order.pk]), content,
        )

    def test_order_list_awaiting_pending_keeps_verify_control(self):
        order = _order(
            self.customer,
            payment_method='gcash',
            gcash_status='pending',
            gcash_reference='REF-AWAIT-LIST',
            gcash_submitted_at=timezone.now(),
        )
        response = self.staff_client.get(reverse('orders:order_list'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(
            reverse('orders:verify_gcash_payment', args=[order.pk]), content,
        )
        self.assertIn(
            reverse('orders:reject_gcash_payment', args=[order.pk]), content,
        )

    def test_gcash_payment_detail_allows_cancelled_pending_only(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.staff_client.get(
            reverse('orders:gcash_payment_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['is_cancelled'])
        self.assertEqual(data['order_status'], 'cancelled')
        self.assertEqual(data['gcash_reference'], 'REF-P7-LEGACY')
        self.assertIn('gcash_proof_url', data)

        completed = _order(
            self.customer,
            status='completed',
            payment_method='gcash',
            gcash_status='pending',
        )
        completed_resp = self.staff_client.get(
            reverse('orders:gcash_payment_detail', args=[completed.pk]),
        )
        self.assertEqual(completed_resp.status_code, 400)

    def test_customer_order_detail_has_no_staff_reject_controls(self):
        order, _item_obj, _product_obj = self._cancelled_pending_gcash_order()
        response = self.client.get(
            reverse('customers:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('Reject Payment', content)
        self.assertNotIn(
            reverse('orders:reject_gcash_payment', args=[order.pk]), content,
        )
