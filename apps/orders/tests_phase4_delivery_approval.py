"""Phase 4 focused tests for delivery quotation approval, delivery
confirmation, and the delivery payment/COD workflow.
"""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import IntegrityError, OperationalError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.orders.models import (
    DeliveryQuotation,
    DeliveryZone,
    DeliveryZoneArea,
    Order,
    OrderItem,
)
from apps.orders.services import (
    cod_collection_error,
    validate_status_transition,
)

User = get_user_model()
PASSWORD = 'kdm-phase4-test-1'


def _user(username, role):
    return User.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=unique_email(),
    )


def _zone(name='Zone A', fee='25.00'):
    return DeliveryZone.objects.create(name=name, default_fee=Decimal(fee))


def _order(**overrides):
    data = {
        'customer_name': 'Delivery Customer',
        'customer_phone': '09171234567',
        'order_type': 'delivery',
        'delivery_address': '123 Mabini Street',
        'barangay': 'Barangay Malinis',
        'landmark': 'Blue gate',
        'status': 'awaiting_payment',
        'payment_method': 'cash',
        'subtotal': Decimal('100.00'),
        'packaging_fee': Decimal('0.00'),
        'discount': Decimal('0.00'),
        'total': Decimal('100.00'),
    }
    data.update(overrides)
    return Order.objects.create(**data)


def _proof_file():
    try:
        from PIL import Image as PILImage
        buf = BytesIO()
        PILImage.new('RGB', (1, 1), color=(200, 100, 50)).save(buf, format='JPEG')
        raw = buf.getvalue()
    except ImportError:
        raw = (
            b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01'
            b'\x00\x00\xff\xd9'
        )
    return InMemoryUploadedFile(
        BytesIO(raw), 'gcash_proof', 'proof.jpg', 'image/jpeg', len(raw), None,
    )


class Phase4Base(TestCase):
    def setUp(self):
        self.admin = _user('p4_admin', 'admin')
        self.cashier = _user('p4_cashier', 'cashier')
        self.kitchen = _user('p4_kitchen', 'kitchen_staff')
        self.customer = _user('p4_customer', 'customer')
        self.zone = _zone()
        DeliveryZoneArea.objects.create(
            zone=self.zone, area_name='Barangay Malinis',
        )

    def _delivery_order(self, **overrides):
        order = _order(**overrides)
        order.delivery_zone = self.zone
        order.delivery_zone_name = self.zone.name
        order.delivery_zone_area = 'Barangay Malinis'
        order.save(update_fields=[
            'delivery_zone', 'delivery_zone_name', 'delivery_zone_area',
        ])
        OrderItem.objects.create(
            order=order, product=None, product_name='Coffee',
            category_name='Coffee', size='none', quantity=1,
            unit_price=order.subtotal, subtotal=order.subtotal,
        )
        return order

    def _submit_quote(self, order, fee='25.00', reason='Initial quote'):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:delivery_quotation_submit', args=[order.pk]),
            {'quoted_fee': fee, 'adjustment_reason': reason},
        )
        self.assertEqual(response.status_code, 302)
        return DeliveryQuotation.objects.filter(order=order).order_by('-version').first()

    def _accept_quote(self, order, version):
        return self.client.post(
            reverse(
                'orders:customer_delivery_quotation_accept',
                args=[order.tracking_token],
            ),
            {'quotation_version': str(version)},
        )

    def _reject_quote(self, order, version):
        return self.client.post(
            reverse(
                'orders:customer_delivery_quotation_reject',
                args=[order.tracking_token],
            ),
            {'quotation_version': str(version)},
        )

    def _approved_delivery(self, payment_method='cash', fee='25.00'):
        order = self._delivery_order(payment_method=payment_method)
        q = self._submit_quote(order, fee=fee)
        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        q.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        return order, q

    def _pending_gcash_delivery(self, fee='25.00'):
        order, q = self._approved_delivery(payment_method='gcash', fee=fee)
        order.gcash_status = 'pending'
        order.save(update_fields=['gcash_status'])
        return order, q

    def _confirm_delivery(self, order, user=None):
        establish_otp_proof(self.client, user or self.cashier)
        return self.client.post(
            reverse('orders:delivery_order_confirm', args=[order.pk]),
        )

    def _collect_cod(self, order, amount=None):
        establish_otp_proof(self.client, self.cashier)
        return self.client.post(
            reverse('orders:delivery_cod_collect', args=[order.pk]),
            {'amount_paid': str(amount if amount is not None else order.total)},
        )


class CustomerQuotationViewTests(Phase4Base):

    def test_customer_can_view_quotation_with_tracking_token(self):
        order = self._delivery_order()
        self._submit_quote(order)
        response = self.client.get(
            reverse('orders:customer_delivery_quotation', args=[order.tracking_token]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '25.00')
        self.assertIn('no-store', response['Cache-Control'])

    def test_incorrect_token_cannot_access_another_order(self):
        order = self._delivery_order()
        other = self._delivery_order()
        self._submit_quote(order)
        response = self.client.get(
            reverse('orders:customer_delivery_quotation', args=['wrong-token']),
        )
        self.assertIn(response.status_code, (404, 200))
        self.assertNotContains(response, order.order_number, status_code=response.status_code)
        # Confirming the correct token is scoped only to its own order.
        response = self.client.get(
            reverse('orders:customer_delivery_quotation', args=[other.tracking_token]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '25.00')

    def test_cannot_approve_using_get(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        response = self.client.get(
            reverse('orders:customer_delivery_quotation_accept', args=[order.tracking_token]),
        )
        self.assertEqual(response.status_code, 405)
        q.refresh_from_db()
        self.assertEqual(q.status, 'quoted')

    def test_csrf_protection_on_accept(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        client = Client(enforce_csrf_checks=True)
        response = client.post(
            reverse('orders:customer_delivery_quotation_accept', args=[order.tracking_token]),
            {'quotation_version': str(q.version)},
        )
        self.assertEqual(response.status_code, 403)
        q.refresh_from_db()
        self.assertEqual(q.status, 'quoted')

    def test_customer_accepts_quotation_activates_fee_and_total(self):
        order = self._delivery_order(
            subtotal=Decimal('100.00'),
            discount=Decimal('5.00'),
            total=Decimal('95.00'),
        )
        q = self._submit_quote(order, fee='25.00')
        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        self.assertIsNotNone(q.approved_at)
        self.assertEqual(order.delivery_fee, Decimal('25.00'))
        self.assertEqual(order.total, Decimal('120.00'))
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.delivery_confirmed_at)
        self.assertTrue(AuditLog.objects.filter(action='delivery_quotation.approve').exists())
        self.assertFalse(AuditLog.objects.filter(action='order.gcash_verified').exists())

    def test_customer_acceptance_advances_order_updated_at(self):
        order = self._delivery_order(
            subtotal=Decimal('100.00'),
            discount=Decimal('5.00'),
            total=Decimal('95.00'),
        )
        q = self._submit_quote(order, fee='25.00')
        stale = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(updated_at=stale)
        order.refresh_from_db()
        self.assertEqual(order.updated_at, stale)

        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)

        order.refresh_from_db()
        self.assertEqual(order.total, Decimal('120.00'))
        self.assertGreater(order.updated_at, stale)

    def test_acceptance_redirect_is_no_store(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        response = self._accept_quote(order, q.version)
        self.assertIn('no-store', response['Cache-Control'])

    def test_zero_or_negative_total_quotation_is_rejected_at_submission(self):
        cases = (
            (Decimal('0.00'), Decimal('0.00'), Decimal('0.00')),
            (Decimal('10.00'), Decimal('15.00'), Decimal('-5.00')),
        )
        for subtotal, discount, total in cases:
            with self.subTest(subtotal=subtotal, discount=discount):
                order = self._delivery_order(
                    subtotal=subtotal, discount=discount, total=total,
                )
                establish_otp_proof(self.client, self.cashier)
                response = self.client.post(
                    reverse('orders:delivery_quotation_submit', args=[order.pk]),
                    {'quoted_fee': '0.00', 'adjustment_reason': 'No fee'},
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'negative')
                self.assertFalse(
                    DeliveryQuotation.objects.filter(order=order).exists()
                )
                order.refresh_from_db()
                self.assertEqual(order.quoted_delivery_fee, Decimal('0.00'))
                self.assertEqual(order.delivery_fee, Decimal('0.00'))
                self.assertEqual(order.total, total)
                self.assertEqual(order.status, 'awaiting_payment')
                self.assertFalse(order.is_paid)
                self.assertFalse(AuditLog.objects.filter(
                    action='delivery_quotation.create',
                ).exists())

    def test_zero_or_negative_total_quotation_is_rejected_at_acceptance(self):
        cases = (
            (Decimal('0.00'), Decimal('0.00'), Decimal('0.00')),
            (Decimal('10.00'), Decimal('15.00'), Decimal('-5.00')),
        )
        for subtotal, discount, total in cases:
            with self.subTest(subtotal=subtotal, discount=discount):
                order = self._delivery_order(
                    subtotal=subtotal, discount=discount, total=total,
                )
                q = DeliveryQuotation.objects.create(
                    order=order, version=1, status='quoted',
                    quoted_fee=Decimal('0.00'), created_by=self.cashier,
                )
                response = self._accept_quote(order, q.version)
                self.assertEqual(response.status_code, 302)
                q.refresh_from_db()
                order.refresh_from_db()
                self.assertEqual(q.status, 'quoted')
                self.assertIsNone(q.approved_at)
                self.assertEqual(order.delivery_fee, Decimal('0.00'))
                self.assertEqual(order.total, total)
                self.assertEqual(order.status, 'awaiting_payment')
                self.assertFalse(order.is_paid)
                self.assertFalse(order.delivery_confirmed_at)
                self.assertFalse(AuditLog.objects.filter(
                    action='delivery_quotation.approve', object_id=str(q.pk),
                ).exists())

    def test_customer_cannot_tamper_fee_or_zone(self):
        order = self._delivery_order()
        q = self._submit_quote(order, fee='25.00')
        response = self.client.post(
            reverse('orders:customer_delivery_quotation_accept', args=[order.tracking_token]),
            {
                'quotation_version': str(q.version),
                'quoted_fee': '1.00',
                'fee': '1.00',
                'delivery_fee': '1.00',
                'zone': '999',
                'total': '1.00',
                'status': 'approved',
            },
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        q.refresh_from_db()
        self.assertEqual(order.delivery_fee, Decimal('25.00'))
        self.assertEqual(order.total, Decimal('125.00'))
        self.assertEqual(q.status, 'approved')

    def test_reject_quotation_preserves_history_fee_and_total(self):
        order = self._delivery_order()
        q = self._submit_quote(order, fee='25.00')
        response = self._reject_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'rejected')
        self.assertIsNotNone(q.rejected_at)
        self.assertEqual(order.delivery_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('100.00'))
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertTrue(AuditLog.objects.filter(action='delivery_quotation.reject').exists())

    def test_repeated_acceptance_is_idempotent(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        self._accept_quote(order, q.version)
        audits_before = AuditLog.objects.filter(action='delivery_quotation.approve').count()
        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        self.assertEqual(
            AuditLog.objects.filter(action='delivery_quotation.approve').count(),
            audits_before,
        )

    def test_repeated_rejection_is_idempotent(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        self._reject_quote(order, q.version)
        audits_before = AuditLog.objects.filter(action='delivery_quotation.reject').count()
        response = self._reject_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.status, 'rejected')
        self.assertEqual(
            AuditLog.objects.filter(action='delivery_quotation.reject').count(),
            audits_before,
        )

    def test_rejected_quotation_cannot_be_accepted(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        self._reject_quote(order, q.version)
        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'rejected')
        self.assertEqual(order.delivery_fee, Decimal('0.00'))
        self.assertEqual(
            AuditLog.objects.filter(action='delivery_quotation.approve').count(), 0,
        )

    def test_superseded_quotation_cannot_be_accepted_and_stale_version_rejected(self):
        order = self._delivery_order()
        q1 = self._submit_quote(order, fee='25.00')
        q2 = self._submit_quote(order, fee='30.00', reason='Corrected fee')
        q1.refresh_from_db()
        self.assertEqual(q1.status, 'superseded')
        self.assertEqual(q2.status, 'quoted')
        response = self._accept_quote(order, q1.version)
        self.assertEqual(response.status_code, 302)
        q1.refresh_from_db()
        q2.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q1.status, 'superseded')
        self.assertEqual(q2.status, 'quoted')
        self.assertEqual(order.delivery_fee, Decimal('0.00'))
        # Submitting an old version while the current quote is v2 is stale.
        response = self._accept_quote(order, 1)
        self.assertEqual(response.status_code, 302)
        q2.refresh_from_db()
        self.assertEqual(q2.status, 'quoted')

    def test_approved_quotation_cannot_be_accepted_as_new_action(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        self._accept_quote(order, q.version)
        q.refresh_from_db()
        approved_at = q.approved_at
        response = self._accept_quote(order, q.version)
        self.assertEqual(response.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        self.assertEqual(q.approved_at, approved_at)

    def test_completed_or_cancelled_order_cannot_accept_quotation(self):
        for status in ('completed', 'cancelled'):
            order = self._delivery_order(status=status)
            establish_otp_proof(self.client, self.cashier)
            # Quotation submit is blocked for terminal orders, so insert directly.
            q = DeliveryQuotation.objects.create(
                order=order, version=1, status='quoted', quoted_fee=Decimal('25.00'),
            )
            response = self._accept_quote(order, q.version)
            self.assertEqual(response.status_code, 302)
            q.refresh_from_db()
            self.assertEqual(q.status, 'quoted')
            order.refresh_from_db()
            self.assertEqual(order.delivery_fee, Decimal('0.00'))

    def test_staff_can_create_new_quotation_after_rejection(self):
        order = self._delivery_order()
        q1 = self._submit_quote(order, fee='25.00')
        self._reject_quote(order, q1.version)
        q2 = self._submit_quote(order, fee='35.00', reason='Updated fee')
        self.assertEqual(q2.version, 2)
        self.assertEqual(q2.status, 'quoted')
        q1.refresh_from_db()
        self.assertEqual(q1.status, 'rejected')
        order.refresh_from_db()
        self.assertEqual(order.delivery_fee, Decimal('0.00'))

    def test_staff_cannot_revise_approved_quotation(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        self._accept_quote(order, q.version)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:delivery_quotation_submit', args=[order.pk]),
            {'quoted_fee': '40.00', 'adjustment_reason': 'No longer allowed'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DeliveryQuotation.objects.filter(order=order).count(), 1)
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'approved')
        self.assertEqual(order.delivery_fee, Decimal('25.00'))

    def test_only_one_current_quotation_can_exist(self):
        order = self._delivery_order()
        q = self._submit_quote(order)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryQuotation.objects.create(
                    order=order, version=99, status='approved',
                    quoted_fee=Decimal('20.00'),
                )

    def test_quotation_belongs_to_tracked_order(self):
        order1 = self._delivery_order()
        order2 = self._delivery_order()
        q1 = self._submit_quote(order1)
        q2 = self._submit_quote(order2)
        response = self._accept_quote(order1, q2.version)
        self.assertEqual(response.status_code, 302)
        q1.refresh_from_db()
        q2.refresh_from_db()
        self.assertEqual(q1.status, 'approved')
        self.assertEqual(q2.status, 'quoted')


class StaffDeliveryConfirmationTests(Phase4Base):

    def test_admin_and_cashier_can_confirm_eligible_cod_delivery(self):
        for user in (self.admin, self.cashier):
            order, q = self._approved_delivery(payment_method='cash')
            response = self._confirm_delivery(order, user)
            self.assertEqual(response.status_code, 302)
            order.refresh_from_db()
            self.assertEqual(order.status, 'preparing')
            self.assertIsNotNone(order.delivery_confirmed_at)
            self.assertEqual(order.delivery_confirmed_by_id, user.pk)
            self.assertFalse(order.is_paid)
            self.assertIsNone(order.paid_at)
            self.assertTrue(AuditLog.objects.filter(action='delivery_order.confirm').exists())

    def test_kitchen_and_customer_cannot_confirm_delivery(self):
        order, q = self._approved_delivery()
        for user in (self.kitchen, self.customer):
            establish_otp_proof(self.client, user)
            response = self.client.post(
                reverse('orders:delivery_order_confirm', args=[order.pk]),
            )
            self.assertRedirects(
                response, reverse('menu:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
            order.refresh_from_db()
            self.assertIsNone(order.delivery_confirmed_at)
            self.assertNotEqual(order.status, 'preparing')

    def test_confirmation_cannot_bypass_approval(self):
        order = self._delivery_order()
        self._submit_quote(order)
        response = self._confirm_delivery(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.delivery_confirmed_at)
        self.assertFalse(AuditLog.objects.filter(action='delivery_order.confirm').exists())

    def test_gcash_confirmation_blocked_before_verification(self):
        order, q = self._pending_gcash_delivery()
        response = self._confirm_delivery(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.delivery_confirmed_at)

    def test_gcash_confirmation_succeeds_after_approval_and_verification(self):
        order, q = self._pending_gcash_delivery()
        establish_otp_proof(self.client, self.cashier)
        verify = self.client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertEqual(verify.status_code, 200)
        self.assertTrue(verify.json()['success'])
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.gcash_status, 'verified')
        self.assertEqual(order.status, 'awaiting_payment')
        response = self._confirm_delivery(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertIsNotNone(order.delivery_confirmed_at)

    def test_duplicate_confirmation_is_safe(self):
        order, q = self._approved_delivery()
        self._confirm_delivery(order)
        order.refresh_from_db()
        confirmed_at = order.delivery_confirmed_at
        audits_before = AuditLog.objects.filter(action='delivery_order.confirm').count()
        self._confirm_delivery(order)
        order.refresh_from_db()
        self.assertEqual(order.delivery_confirmed_at, confirmed_at)
        self.assertEqual(
            AuditLog.objects.filter(action='delivery_order.confirm').count(),
            audits_before,
        )

    def test_audit_failure_rolls_back_confirmation(self):
        order, q = self._approved_delivery()
        establish_otp_proof(self.client, self.cashier)
        with mock.patch(
            'apps.orders.views.log_action', side_effect=RuntimeError('audit down'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('orders:delivery_order_confirm', args=[order.pk]),
                )
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.delivery_confirmed_at)


class DeliveryPaymentTests(Phase4Base):

    def test_delivery_cod_cannot_be_processed_as_advance_payment(self):
        order, q = self._approved_delivery(payment_method='cash')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:process_payment', args=[order.pk]),
            {'amount_paid': '125.00', 'payment_method': 'cash'},
        )
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.status, 'awaiting_payment')

    def test_generic_accept_cannot_bypass_delivery_confirmation(self):
        order, q = self._approved_delivery()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:accept_order', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.delivery_confirmed_at)

    def test_gcash_submission_blocked_before_quotation_approval(self):
        order = self._delivery_order(payment_method='gcash')
        q = self._submit_quote(order)
        self.client.logout()
        response = self.client.post(
            reverse('orders:submit_gcash_payment', args=[order.tracking_token]),
            {'gcash_proof': _proof_file()},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('quotation', response.json()['error'].lower())
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'none')

    def test_gcash_submission_uses_approved_total_after_approval(self):
        order, q = self._pending_gcash_delivery(fee='25.00')
        order.gcash_status = 'none'
        order.save(update_fields=['gcash_status'])
        with mock.patch(
            'cloudinary_storage.storage.MediaCloudinaryStorage.save',
            return_value='gcash_proofs/proof.jpg',
        ):
            response = self.client.post(
                reverse('orders:submit_gcash_payment', args=[order.tracking_token]),
                {'gcash_proof': _proof_file(), 'amount_paid': '1.00'},
            )
        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertEqual(order.total, Decimal('125.00'))
        self.assertFalse(order.is_paid)

    def test_gcash_verification_uses_approved_total_and_does_not_prepare(self):
        order, q = self._pending_gcash_delivery(fee='25.00')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal('125.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertTrue(order.is_paid)
        self.assertEqual(order.gcash_status, 'verified')
        self.assertEqual(order.status, 'awaiting_payment')

    def test_gcash_verification_blocked_without_approved_quotation(self):
        order = self._delivery_order(payment_method='gcash')
        order.gcash_status = 'pending'
        order.save(update_fields=['gcash_status'])
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.gcash_status, 'pending')

    def test_non_delivery_payment_workflow_unchanged(self):
        order = _order(order_type='dine_in', total=Decimal('100.00'))
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:process_payment', args=[order.pk]),
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.status, 'preparing')

    def test_non_delivery_gcash_verify_still_moves_to_preparing(self):
        order = _order(
            order_type='takeout', payment_method='gcash',
            gcash_status='pending', total=Decimal('100.00'),
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertTrue(order.is_paid)

    def test_validated_transition_rejects_delivery_bypasses(self):
        order = self._delivery_order()
        with self.assertRaises(ValueError):
            validate_status_transition('awaiting_payment', 'preparing', order=order)
        order2, q = self._approved_delivery()
        with self.assertRaises(ValueError):
            validate_status_transition('awaiting_payment', 'preparing', order=order2)


class CodCollectionAndCompletionTests(Phase4Base):

    def _confirmed_cod(self):
        order, q = self._approved_delivery(payment_method='cash')
        self._confirm_delivery(order)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        return order

    def test_cod_cannot_be_collected_for_gcash_order(self):
        order, q = self._pending_gcash_delivery()
        order.delivery_confirmed_at = timezone.now()
        order.delivery_confirmed_by = self.cashier
        order.status = 'preparing'
        order.save(update_fields=[
            'delivery_confirmed_at', 'delivery_confirmed_by', 'status',
        ])
        response = self._collect_cod(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)

    def test_cod_cannot_be_collected_for_non_delivery_order(self):
        order = _order(order_type='dine_in', status='preparing')
        response = self._collect_cod(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)

    def test_cod_collection_records_payment_audit_and_rejects_duplicate(self):
        order = self._confirmed_cod()
        response = self._collect_cod(order, amount=Decimal('150.00'))
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))
        self.assertTrue(
            AuditLog.objects.filter(action='delivery_order.cod_collected').exists(),
        )
        audits_before = AuditLog.objects.filter(
            action='delivery_order.cod_collected',
        ).count()
        response = self._collect_cod(order)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(
            AuditLog.objects.filter(
                action='delivery_order.cod_collected',
            ).count(),
            audits_before,
        )

    def test_cod_completion_blocked_before_collection_and_allowed_after(self):
        order = self._confirmed_cod()
        self.assertEqual(order.status, 'preparing')
        order.status = 'ready'
        order.save(update_fields=['status'])
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'completed'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')

        self._collect_cod(order)
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.status, 'ready')
        with transaction.atomic():
            validate_status_transition('ready', 'completed', order=order)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'completed'},
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')

    def test_gcash_completion_blocked_before_verified_payment(self):
        order, q = self._approved_delivery(payment_method='gcash')
        order.status = 'ready'
        order.save(update_fields=['status'])
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)

    def test_non_delivery_completion_rule_unchanged(self):
        order = _order(order_type='takeout', status='ready', is_paid=False)
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)
        order.is_paid = True
        order.save(update_fields=['is_paid'])
        validate_status_transition('ready', 'completed', order=order)


class KitchenDeliveryVisibilityTests(Phase4Base):

    def _kitchen_visible_ids(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(reverse('kitchen:orders'))
        self.assertEqual(response.status_code, 200)
        api = self.client.get(reverse('kitchen:api_orders'))
        self.assertEqual(api.status_code, 200)
        api_ids = {row['order_id'] for row in api.json().get('preparing', [])}
        return response, api_ids

    def _set_preparing(self, order):
        order.status = 'preparing'
        order.save(update_fields=['status'])

    def test_unapproved_delivery_not_visible_in_kitchen(self):
        order = self._delivery_order()
        self._set_preparing(order)
        response, api_ids = self._kitchen_visible_ids()
        self.assertNotContains(response, order.order_number)
        self.assertNotIn(order.pk, api_ids)

    def test_approved_but_unconfirmed_delivery_not_visible(self):
        order, q = self._approved_delivery()
        self._set_preparing(order)
        response, api_ids = self._kitchen_visible_ids()
        self.assertNotContains(response, order.order_number)
        self.assertNotIn(order.pk, api_ids)

    def test_confirmed_cod_delivery_visible(self):
        order, q = self._approved_delivery(payment_method='cash')
        self._confirm_delivery(order)
        order.refresh_from_db()
        response, api_ids = self._kitchen_visible_ids()
        self.assertContains(response, order.order_number)
        self.assertIn(order.pk, api_ids)

    def test_confirmed_verified_gcash_delivery_visible(self):
        order, q = self._pending_gcash_delivery()
        establish_otp_proof(self.client, self.cashier)
        self.client.post(reverse('orders:verify_gcash_payment', args=[order.pk]))
        self._confirm_delivery(order)
        order.refresh_from_db()
        response, api_ids = self._kitchen_visible_ids()
        self.assertContains(response, order.order_number)
        self.assertIn(order.pk, api_ids)

    def test_confirmed_gcash_delivery_without_verification_not_visible(self):
        order, q = self._approved_delivery(payment_method='gcash')
        order.delivery_confirmed_at = timezone.now()
        order.delivery_confirmed_by = self.cashier
        order.status = 'preparing'
        order.save(update_fields=[
            'delivery_confirmed_at', 'delivery_confirmed_by', 'status',
        ])
        response, api_ids = self._kitchen_visible_ids()
        self.assertNotContains(response, order.order_number)
        self.assertNotIn(order.pk, api_ids)

    def test_non_delivery_kitchen_rules_unchanged(self):
        order = _order(order_type='dine_in', status='preparing')
        response, api_ids = self._kitchen_visible_ids()
        self.assertContains(response, order.order_number)
        self.assertIn(order.pk, api_ids)

    def test_kitchen_cannot_confirm_or_collect(self):
        order, q = self._approved_delivery()
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.post(
            reverse('orders:delivery_order_confirm', args=[order.pk]),
        )
        self.assertRedirects(
            response, reverse('menu:index'), fetch_redirect_response=False,
        )
        order.refresh_from_db()
        self.assertIsNone(order.delivery_confirmed_at)
        response = self.client.post(
            reverse('orders:delivery_cod_collect', args=[order.pk]),
        )
        self.assertRedirects(
            response, reverse('menu:index'), fetch_redirect_response=False,
        )
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
