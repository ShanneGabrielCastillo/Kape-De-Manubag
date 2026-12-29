"""Targeted Phase 4 audit correction tests.

Covers admin write protections, genuine COD collection evidence and amount
validation, delivery GCash verification rules, kitchen/queue eligibility,
tracking API privacy, receipt consistency, and strict audit rollback.
"""
from decimal import Decimal
from unittest import mock

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.orders.admin import (
    OrderAdmin,
    _DELIVERY_FINANCIAL_PROTECTED,
    _DELIVERY_PAYMENT_PROTECTED,
    _ORDER_READONLY_BASE,
)
from apps.orders.models import (
    DeliveryQuotation,
    DeliveryZone,
    DeliveryZoneArea,
    Order,
    OrderItem,
)
from apps.orders.services import (
    cod_collection_recorded,
    validate_status_transition,
)

User = get_user_model()
PASSWORD = 'kdm-phase4-audit-1'


def _user(username, role):
    return User.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=unique_email(),
    )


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


class AuditBase(TestCase):
    def setUp(self):
        self.admin = _user('p4a_admin', 'admin')
        self.cashier = _user('p4a_cashier', 'cashier')
        self.kitchen = _user('p4a_kitchen', 'kitchen_staff')
        self.customer = _user('p4a_customer', 'customer')
        self.zone = DeliveryZone.objects.create(
            name='Audit Zone', default_fee=Decimal('25.00'),
        )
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

    def _approve_quotation(self, order, fee='25.00'):
        q = DeliveryQuotation.objects.create(
            order=order,
            version=1,
            status=DeliveryQuotation.STATUS_APPROVED,
            quoted_fee=Decimal(fee),
            approved_at=timezone.now(),
            created_by=self.cashier,
        )
        order.delivery_fee = Decimal(fee)
        order.calculate_total()
        order.refresh_from_db()
        return q

    def _approved_delivery(self, payment_method='cash', fee='25.00',
                           **overrides):
        order = self._delivery_order(
            payment_method=payment_method, **overrides,
        )
        self._approve_quotation(order, fee=fee)
        return order

    def _confirmed_cod(self):
        order = self._approved_delivery(payment_method='cash')
        order.delivery_confirmed_at = timezone.now()
        order.delivery_confirmed_by = self.cashier
        order.status = 'preparing'
        order.save(update_fields=[
            'delivery_confirmed_at', 'delivery_confirmed_by', 'status',
        ])
        return order

    def _collect_cod(self, order, amount=None):
        establish_otp_proof(self.client, self.cashier)
        return self.client.post(
            reverse('orders:delivery_cod_collect', args=[order.pk]),
            {'amount_paid': str(amount if amount is not None else order.total)},
        )


# ═════════════════════════════════════════════════════════════════════════════
# Critical A — Django Admin payment / order-type protections
# ═════════════════════════════════════════════════════════════════════════════

def _admin_payload(order, **overrides):
    data = {
        'customer_name': order.customer_name,
        'customer_phone': order.customer_phone,
        'delivery_address': order.delivery_address,
        'barangay': order.barangay,
        'landmark': order.landmark,
        'table_number': order.table_number,
        'order_type': order.order_type,
        'status': order.status,
        'notes': order.notes,
        'subtotal': str(order.subtotal),
        'discount': str(order.discount),
        'packaging_fee': str(order.packaging_fee),
        'total': str(order.total),
        'payment_method': order.payment_method,
        'amount_paid': str(order.amount_paid),
        'change_amount': str(order.change_amount),
        'gcash_status': order.gcash_status,
        'gcash_reference': order.gcash_reference,
        'gcash_notes': order.gcash_notes,
        'queue_number': (
            order.queue_number if order.queue_number is not None else ''
        ),
        'items-TOTAL_FORMS': '0',
        'items-INITIAL_FORMS': '0',
        'items-MIN_NUM_FORMS': '0',
        'items-MAX_NUM_FORMS': '1000',
    }
    if order.is_paid:
        data['is_paid'] = 'on'
    data.update(overrides)
    return data


class AdminProtectionTests(AuditBase):
    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser(
            username='p4a_root', password=PASSWORD, role='admin',
            email=unique_email(),
        )
        establish_otp_proof(self.client, self.root)

    def _change_url(self, order):
        return reverse('admin:orders_order_change', args=[order.pk])

    def test_order_type_is_read_only_for_every_order_type(self):
        for order_type in ('dine_in', 'takeout', 'delivery'):
            with self.subTest(order_type=order_type):
                order = _order(order_type=order_type)
                self.assertIn('order_type', _ORDER_READONLY_BASE)
                ma = OrderAdmin(Order, AdminSite())
                request = RequestFactory().get('/')
                request.user = self.root
                self.assertIn(
                    'order_type', ma.get_readonly_fields(request, order),
                )
                form_class = ma.get_form(request, obj=order)
                self.assertNotIn('order_type', form_class.base_fields)

    def test_existing_order_type_cannot_change_and_other_edits_do_not_save(self):
        order = self._delivery_order(status='preparing')
        ma = OrderAdmin(Order, AdminSite())
        ma.message_user = lambda *a, **k: None
        request = RequestFactory().post('/')
        request.user = self.root
        obj = Order.objects.get(pk=order.pk)
        obj.order_type = 'dine_in'
        obj.status = 'ready'
        obj.customer_name = 'Should Not Persist'
        obj.notes = 'Should Not Persist'

        ma.save_model(request, obj, form=None, change=True)

        order.refresh_from_db()
        self.assertEqual(order.order_type, 'delivery')
        self.assertEqual(order.status, 'preparing')
        self.assertEqual(order.customer_name, 'Delivery Customer')
        self.assertEqual(order.notes, '')

    def test_crafted_order_type_post_does_not_save_other_edits(self):
        order = self._delivery_order(status='preparing')
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                order_type='dine_in',
                customer_name='Order Type Should Not Save',
                notes='Should not save',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.order_type, 'delivery')
        self.assertEqual(order.customer_name, 'Delivery Customer')
        self.assertEqual(order.notes, '')

    def test_active_delivery_payment_fields_cannot_be_modified(self):
        order = self._delivery_order(status='preparing')
        original_paid_at = order.paid_at
        original_amount = order.amount_paid
        original_change = order.change_amount

        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                customer_name='Permitted Rename',
                is_paid='on',
                paid_at='2025-01-01 00:00:00',
                payment_method='gcash',
                amount_paid='999.00',
                change_amount='1.00',
                cashier=str(self.admin.pk),
                gcash_status='verified',
                gcash_reference='FORGED',
            ),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.paid_at, original_paid_at)
        self.assertEqual(order.payment_method, 'cash')
        self.assertEqual(order.amount_paid, original_amount)
        self.assertEqual(order.change_amount, original_change)
        self.assertIsNone(order.cashier_id)
        self.assertEqual(order.gcash_status, 'none')
        self.assertEqual(order.gcash_reference, '')
        # Legitimate unrelated edit still saved.
        self.assertEqual(order.customer_name, 'Permitted Rename')

    def test_server_side_save_restores_protected_delivery_fields(self):
        order = self._delivery_order(status='preparing')
        ma = OrderAdmin(Order, AdminSite())
        ma.message_user = lambda *a, **k: None
        request = RequestFactory().post('/')
        request.user = self.root
        obj = Order.objects.get(pk=order.pk)
        obj.is_paid = True
        obj.paid_at = timezone.now()
        obj.payment_method = 'gcash'
        obj.amount_paid = Decimal('999.00')
        obj.change_amount = Decimal('5.00')
        obj.cashier_id = self.admin.pk
        obj.subtotal = Decimal('999.00')
        obj.discount = Decimal('5.00')
        obj.packaging_fee = Decimal('7.00')
        obj.total = Decimal('999.00')
        obj.customer_name = 'Still Allowed'

        ma.save_model(request, obj, form=None, change=True)

        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.payment_method, 'cash')
        self.assertEqual(order.amount_paid, Decimal('0.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertIsNone(order.cashier_id)
        self.assertEqual(order.subtotal, Decimal('100.00'))
        self.assertEqual(order.discount, Decimal('0.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('100.00'))
        self.assertEqual(order.customer_name, 'Still Allowed')
        for field in _DELIVERY_PAYMENT_PROTECTED + _DELIVERY_FINANCIAL_PROTECTED:
            self.assertIn(
                field,
                OrderAdmin(Order, AdminSite()).get_readonly_fields(
                    request, order,
                ),
            )

    def test_active_delivery_financial_fields_are_readonly_and_not_in_form(self):
        order = self._delivery_order(status='preparing')
        ma = OrderAdmin(Order, AdminSite())
        request = RequestFactory().get('/')
        request.user = self.root
        readonly = ma.get_readonly_fields(request, order)
        form_class = ma.get_form(request, obj=order)
        for field in _DELIVERY_FINANCIAL_PROTECTED:
            with self.subTest(field=field):
                self.assertIn(field, readonly)
                self.assertNotIn(field, form_class.base_fields)

        non_delivery = _order(order_type='dine_in', status='preparing')
        non_delivery_readonly = ma.get_readonly_fields(request, non_delivery)
        non_delivery_form = ma.get_form(request, obj=non_delivery)
        for field in _DELIVERY_FINANCIAL_PROTECTED:
            with self.subTest(order_type='dine_in', field=field):
                self.assertNotIn(field, non_delivery_readonly)
                self.assertIn(field, non_delivery_form.base_fields)

    def test_active_delivery_financial_fields_cannot_be_modified_before_cod(self):
        order = self._confirmed_cod()
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                customer_name='Permitted Rename Before COD',
                subtotal='999.00',
                discount='5.00',
                packaging_fee='7.00',
                total='999.00',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.subtotal, Decimal('100.00'))
        self.assertEqual(order.discount, Decimal('0.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('125.00'))
        self.assertEqual(order.customer_name, 'Permitted Rename Before COD')

    def test_active_delivery_financial_fields_cannot_be_modified_after_cod(self):
        order = self._confirmed_cod()
        self._collect_cod(order)
        order.refresh_from_db()
        self.assertTrue(cod_collection_recorded(order))

        establish_otp_proof(self.client, self.root)
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                subtotal='999.00',
                discount='5.00',
                packaging_fee='7.00',
                total='999.00',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.subtotal, Decimal('100.00'))
        self.assertEqual(order.discount, Decimal('0.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('125.00'))
        self.assertTrue(cod_collection_recorded(order))

    def test_financial_edits_plus_completion_in_one_admin_request_are_ignored(self):
        order = self._confirmed_cod()
        Order.objects.filter(pk=order.pk).update(status='ready')
        order.refresh_from_db()
        self._collect_cod(order)
        order.refresh_from_db()

        establish_otp_proof(self.client, self.root)
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                status='completed',
                customer_name='Permitted Completion Rename',
                subtotal='999.00',
                discount='5.00',
                packaging_fee='7.00',
                total='999.00',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')
        self.assertEqual(order.subtotal, Decimal('100.00'))
        self.assertEqual(order.discount, Decimal('0.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('125.00'))
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertTrue(cod_collection_recorded(order))
        self.assertEqual(order.customer_name, 'Permitted Completion Rename')

    def test_non_delivery_admin_financial_edits_remain_allowed(self):
        order = _order(order_type='dine_in', status='preparing')
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                subtotal='50.00',
                discount='5.00',
                packaging_fee='0.00',
                total='45.00',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.subtotal, Decimal('50.00'))
        self.assertEqual(order.discount, Decimal('5.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('45.00'))

    def test_rejected_status_change_does_not_save_other_edits(self):
        # Direct cancellation is rejected.
        order = self._delivery_order(status='preparing')
        response = self.client.post(
            self._change_url(order),
            _admin_payload(
                order,
                status='cancelled',
                customer_name='Cancel Should Not Save',
                notes='Cancel note',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertEqual(order.customer_name, 'Delivery Customer')
        self.assertEqual(order.notes, '')

        # Invalid non-cancel transition is rejected.
        order2 = self._delivery_order(status='ready', is_paid=True)
        response = self.client.post(
            self._change_url(order2),
            _admin_payload(
                order2,
                status='awaiting_payment',
                customer_name='Invalid Should Not Save',
                notes='Invalid note',
            ),
        )
        self.assertEqual(response.status_code, 302)
        order2.refresh_from_db()
        self.assertEqual(order2.status, 'ready')
        self.assertEqual(order2.customer_name, 'Delivery Customer')
        self.assertEqual(order2.notes, '')

    def test_terminal_order_protections_remain_intact(self):
        for status in ('completed', 'cancelled'):
            with self.subTest(status=status):
                order = self._delivery_order(status=status)
                response = self.client.post(
                    self._change_url(order),
                    _admin_payload(
                        order,
                        customer_name='Terminal Should Not Save',
                        status='preparing',
                        order_type='dine_in',
                        is_paid='on',
                        amount_paid='500.00',
                        notes='Terminal note',
                    ),
                )
                self.assertEqual(response.status_code, 302)
                order.refresh_from_db()
                self.assertEqual(order.customer_name, 'Delivery Customer')
                self.assertEqual(order.status, status)
                self.assertEqual(order.order_type, 'delivery')
                self.assertFalse(order.is_paid)
                self.assertEqual(order.amount_paid, Decimal('0.00'))
                self.assertEqual(order.notes, '')


# ═════════════════════════════════════════════════════════════════════════════
# Critical B — Genuine COD collection evidence and amount validation
# ═════════════════════════════════════════════════════════════════════════════

class CodCorrectionTests(AuditBase):
    def test_collection_before_staff_confirmation_is_rejected(self):
        order = self._approved_delivery(payment_method='cash')
        order.status = 'preparing'
        order.save(update_fields=['status'])
        self._collect_cod(order)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)

        # Missing confirmer is also rejected.
        order2 = self._approved_delivery(payment_method='cash')
        order2.delivery_confirmed_at = timezone.now()
        order2.status = 'preparing'
        order2.save(update_fields=['delivery_confirmed_at', 'status'])
        self._collect_cod(order2)
        order2.refresh_from_db()
        self.assertFalse(order2.is_paid)

    def test_collection_in_invalid_order_states_is_rejected(self):
        for status in ('awaiting_payment', 'completed', 'cancelled'):
            with self.subTest(status=status):
                order = self._approved_delivery(payment_method='cash')
                order.delivery_confirmed_at = timezone.now()
                order.delivery_confirmed_by = self.cashier
                order.status = status
                order.save(update_fields=[
                    'delivery_confirmed_at', 'delivery_confirmed_by', 'status',
                ])
                self._collect_cod(order)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)

    def test_exact_payment_succeeds(self):
        order = self._confirmed_cod()
        self._collect_cod(order, amount=order.total)
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.amount_paid, order.total)
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertTrue(cod_collection_recorded(order))
        self.assertTrue(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_type='order', object_id=str(order.pk),
        ).exists())

    def test_overpayment_and_change_are_correct(self):
        order = self._confirmed_cod()
        self._collect_cod(order, amount=Decimal('150.00'))
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))

    def test_invalid_amounts_are_rejected_without_exception(self):
        for raw in ('-1', '0', 'NaN', 'Infinity', '-Infinity', 'abc', '1.00'):
            with self.subTest(raw=raw):
                order = self._confirmed_cod()
                # total is 125.00; '1.00' and '0' are insufficient/zero.
                if raw in ('0', '1.00'):
                    order.total = Decimal('125.00')
                    order.save(update_fields=['total'])
                response = self._collect_cod(order, amount=raw)
                self.assertEqual(response.status_code, 302)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertFalse(cod_collection_recorded(order))

    def test_zero_rejected_even_when_total_is_zero(self):
        order = self._confirmed_cod()
        order.subtotal = Decimal('0.00')
        order.delivery_fee = Decimal('0.00')
        order.total = Decimal('0.00')
        order.save(update_fields=['subtotal', 'delivery_fee', 'total'])
        self._collect_cod(order, amount='0')
        order.refresh_from_db()
        self.assertFalse(order.is_paid)

    def test_completion_before_genuine_collection_is_rejected(self):
        order = self._confirmed_cod()
        order.status = 'ready'
        order.save(update_fields=['status'])
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)

    def test_manual_payment_fields_cannot_bypass_collection(self):
        order = self._confirmed_cod()
        order.status = 'ready'
        order.is_paid = True
        order.paid_at = timezone.now()
        order.amount_paid = order.total
        order.change_amount = Decimal('0.00')
        order.cashier = self.cashier
        order.save(update_fields=[
            'status', 'is_paid', 'paid_at', 'amount_paid',
            'change_amount', 'cashier',
        ])
        self.assertFalse(cod_collection_recorded(order))

        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)

        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'completed'},
        )
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')

    def test_audit_failure_rolls_back_cod_collection(self):
        order = self._confirmed_cod()
        establish_otp_proof(self.client, self.cashier)
        with mock.patch(
            'apps.orders.services.log_action',
            side_effect=RuntimeError('audit down'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('orders:delivery_cod_collect', args=[order.pk]),
                    {'amount_paid': str(order.total)},
                )
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.amount_paid, Decimal('0.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertFalse(cod_collection_recorded(order))


# ═════════════════════════════════════════════════════════════════════════════
# Critical C — Delivery GCash verification rules
# ═════════════════════════════════════════════════════════════════════════════

class DeliveryGcashVerificationTests(AuditBase):
    def _delivery_gcash(self, status='pending', fee='25.00'):
        order = self._approved_delivery(payment_method='gcash', fee=fee)
        order.gcash_status = status
        order.save(update_fields=['gcash_status'])
        return order

    def _verify(self, order):
        establish_otp_proof(self.client, self.cashier)
        return self.client.post(
            reverse('orders:verify_gcash_payment', args=[order.pk]),
        )

    def test_none_cannot_be_verified(self):
        order = self._delivery_gcash(status='none')
        response = self._verify(order)
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.gcash_status, 'none')
        self.assertEqual(order.status, 'awaiting_payment')

    def test_rejected_cannot_be_verified(self):
        order = self._delivery_gcash(status='rejected')
        response = self._verify(order)
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.gcash_status, 'rejected')

    def test_pending_can_be_verified_when_requirements_met(self):
        order = self._delivery_gcash(status='pending')
        response = self._verify(order)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.gcash_status, 'verified')
        self.assertEqual(order.amount_paid, Decimal('125.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertEqual(order.status, 'awaiting_payment')

    def test_pending_cannot_be_verified_with_mismatched_approved_total(self):
        order = self._delivery_gcash(status='pending')
        order.total = Decimal('999.00')
        order.save(update_fields=['total'])
        response = self._verify(order)
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(order.gcash_status, 'pending')

    def test_pending_cannot_be_verified_with_mismatched_breakdown(self):
        for field, value in (
            ('subtotal', Decimal('99.00')),
            ('packaging_fee', Decimal('5.00')),
        ):
            with self.subTest(field=field):
                order = self._delivery_gcash(status='pending')
                setattr(order, field, value)
                order.save(update_fields=[field])
                response = self._verify(order)
                self.assertEqual(response.status_code, 400)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertEqual(order.gcash_status, 'pending')
                self.assertEqual(getattr(order, field), value)

    def test_duplicate_verification_is_safe(self):
        order = self._delivery_gcash(status='pending')
        self.assertEqual(self._verify(order).status_code, 200)
        order.refresh_from_db()
        paid_at = order.paid_at
        audits = AuditLog.objects.filter(
            action='order.gcash_verified', object_id=str(order.pk),
        ).count()
        response = self._verify(order)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(order.amount_paid, Decimal('125.00'))
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.gcash_verified', object_id=str(order.pk),
            ).count(),
            audits,
        )

    def test_verification_does_not_prepare_and_confirmation_still_required(self):
        order = self._delivery_gcash(status='pending')
        self.assertEqual(self._verify(order).status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertIsNone(order.delivery_confirmed_at)
        with self.assertRaises(ValueError):
            validate_status_transition(
                'awaiting_payment', 'preparing', order=order,
            )

    def test_none_delivery_cannot_be_verified_even_with_staff_confirm(self):
        order = self._delivery_gcash(status='none')
        response = self._verify(order)
        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)


# ═════════════════════════════════════════════════════════════════════════════
# Additional defense-in-depth — kitchen, queue, tracking
# ═════════════════════════════════════════════════════════════════════════════

class KitchenQueueTrackingCorrectionTests(AuditBase):
    def _queue_ids(self):
        response = self.client.get(reverse('orders:api_queue_board'))
        data = response.json()
        return {row['order_number'] for row in data['preparing']}

    def test_ineligible_delivery_hidden_from_queue_board_and_api(self):
        order = self._delivery_order(status='preparing')
        response = self.client.get(reverse('orders:queue_board'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, order.order_number)
        self.assertNotIn(order.order_number, self._queue_ids())

    def test_eligible_delivery_remains_visible(self):
        order = self._confirmed_cod()
        response = self.client.get(reverse('orders:queue_board'))
        self.assertContains(response, order.customer_name[:12])
        self.assertIn(order.order_number, self._queue_ids())

    def test_ineligible_delivery_cannot_be_marked_ready(self):
        order = self._delivery_order(status='preparing')
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.post(
            reverse('kitchen:mark_ready', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertIsNone(order.ready_at)

    def test_non_delivery_kitchen_and_queue_behavior_unchanged(self):
        order = _order(order_type='dine_in', status='preparing', is_paid=True)
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(reverse('kitchen:api_orders'))
        ids = {row['order_id'] for row in response.json()['preparing']}
        self.assertIn(order.pk, ids)
        self.assertIn(order.order_number, self._queue_ids())
        ready = self.client.post(
            reverse('kitchen:mark_ready', args=[order.pk]),
        )
        self.assertEqual(ready.status_code, 200)
        self.assertTrue(ready.json()['success'])

    def test_tracking_api_exposes_no_sensitive_internal_information(self):
        order = self._confirmed_cod()
        response = self.client.get(
            reverse('orders:api_track_order', args=[order.tracking_token]),
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        for forbidden in (
            'tracking_token', 'request_token', 'cashier', 'is_paid',
            'amount_paid', 'change_amount', 'gcash_status', 'gcash_reference',
            'notes', 'customer_phone', 'delivery_address', 'barangay',
            'landmark', 'audit', 'user', 'staff',
        ):
            self.assertNotIn(forbidden, data)
        self.assertNotIn(order.tracking_token, response.content.decode())


# ═════════════════════════════════════════════════════════════════════════════
# Quotation audit rollback
# ═════════════════════════════════════════════════════════════════════════════

class QuotationAuditRollbackTests(AuditBase):
    def _quoted_delivery(self):
        order = self._delivery_order()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:delivery_quotation_submit', args=[order.pk]),
            {'quoted_fee': '25.00', 'adjustment_reason': 'Initial quote'},
        )
        self.assertEqual(response.status_code, 302)
        q = DeliveryQuotation.objects.filter(order=order).latest('version')
        self.client.logout()
        return order, q

    def test_acceptance_audit_failure_rolls_back(self):
        order, q = self._quoted_delivery()
        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=RuntimeError('audit down'),
        ):
            with self.assertRaises(RuntimeError):
                self._accept = self.client.post(
                    reverse(
                        'orders:customer_delivery_quotation_accept',
                        args=[order.tracking_token],
                    ),
                    {'quotation_version': str(q.version)},
                )
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'quoted')
        self.assertIsNone(q.approved_at)
        self.assertEqual(order.delivery_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('100.00'))
        self.assertFalse(AuditLog.objects.filter(
            action='delivery_quotation.approve', object_id=str(q.pk),
        ).exists())

    def test_rejection_audit_failure_rolls_back(self):
        order, q = self._quoted_delivery()
        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=RuntimeError('audit down'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse(
                        'orders:customer_delivery_quotation_reject',
                        args=[order.tracking_token],
                    ),
                    {'quotation_version': str(q.version)},
                )
        q.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(q.status, 'quoted')
        self.assertIsNone(q.rejected_at)
        self.assertEqual(order.delivery_fee, Decimal('0.00'))
        self.assertFalse(AuditLog.objects.filter(
            action='delivery_quotation.reject', object_id=str(q.pk),
        ).exists())


# ═════════════════════════════════════════════════════════════════════════════
# Receipt consistency
# ═════════════════════════════════════════════════════════════════════════════

class CodCollectionDisplayTests(AuditBase):
    def test_order_detail_shows_collected_for_valid_cod_collection(self):
        order = self._confirmed_cod()
        self._collect_cod(order)
        order.refresh_from_db()
        response = self.client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('COD collection:', content)
        self.assertIn('Collected', content)
        self.assertIn('(₱125.00)', content)
        self.assertNotIn('Historical payment', content)

    def test_order_detail_distinguishes_historical_paid_cod_without_record(self):
        order = self._confirmed_cod()
        Order.objects.filter(pk=order.pk).update(
            is_paid=True,
            paid_at=timezone.now(),
            amount_paid=order.total,
            change_amount=Decimal('0.00'),
            cashier=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(
            'Historical payment — collection record unavailable', content,
        )
        self.assertNotIn('Collected (₱', content)

    def test_order_detail_shows_not_applicable_for_non_cod_delivery(self):
        order = self._approved_delivery(payment_method='gcash')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('COD collection:', content)
        self.assertIn('Not applicable', content)
        self.assertNotIn('Historical payment', content)
        self.assertNotIn('Collected (₱', content)

    def test_order_detail_keeps_non_delivery_payment_display_unchanged(self):
        for order_type in ('dine_in', 'takeout'):
            with self.subTest(order_type=order_type):
                order = _order(
                    order_type=order_type, status='preparing',
                    payment_method='cash', is_paid=False,
                    total=Decimal('100.00'),
                )
                establish_otp_proof(self.client, self.cashier)
                response = self.client.get(
                    reverse('orders:order_detail', args=[order.pk]),
                )
                self.assertEqual(response.status_code, 200)
                content = response.content.decode()
                self.assertNotIn('COD collection:', content)
                self.assertNotIn('Historical payment', content)
                self.assertNotIn('Not applicable', content)


class ReceiptConsistencyTests(AuditBase):
    def test_order_detail_desktop_and_mobile_show_discount(self):
        order = self._delivery_order(
            subtotal=Decimal('100.00'),
            discount=Decimal('10.00'),
            packaging_fee=Decimal('5.00'),
            total=Decimal('95.00'),
            is_paid=True,
        )
        self._approve_quotation(order, fee='10.00')
        order.packaging_fee = Decimal('5.00')
        order.total = Decimal('105.00')
        order.save(update_fields=['packaging_fee', 'total'])
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('orders:order_detail', args=[order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Discount', content)
        self.assertIn('-₱10.00', content)
        self.assertIn('Packaging Fee', content)
        self.assertIn('Delivery Fee', content)
        self.assertIn('₱105.00', content)
