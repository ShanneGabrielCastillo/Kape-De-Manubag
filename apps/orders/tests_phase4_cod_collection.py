"""Phase 4 CODCollection integrity tests.

These tests cover creation eligibility, append-only model/queryset and
database protections, COD completion consistency, rollback behavior, and
duplicate handling.  True row-lock concurrency is tested only on PostgreSQL;
SQLite ignores SELECT ... FOR UPDATE, so the SQLite test run relies on the
unique constraint and transaction rollback as the duplicate backstop.
"""
import functools
import importlib
import sqlite3
import threading
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.orders.models import (
    CODCollection,
    DeliveryQuotation,
    DeliveryZone,
    DeliveryZoneArea,
    Order,
    OrderItem,
)
from apps.orders.services import (
    approved_delivery_total_error,
    cod_collection_recorded,
    delivery_confirmation_error,
    record_cod_collection,
    validate_status_transition,
)

User = get_user_model()
PASSWORD = 'kdm-phase4-cod-1'


def _user(username, role):
    return User.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=unique_email(),
    )


def _require_postgresql(test_func):
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'PostgreSQL required for real row-lock concurrency. '
                f'Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


class CodCollectionTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = _user('p4cod_admin', 'admin')
        cls.cashier = _user('p4cod_cashier', 'cashier')
        cls.kitchen = _user('p4cod_kitchen', 'kitchen_staff')
        cls.customer = _user('p4cod_customer', 'customer')
        cls.zone = DeliveryZone.objects.create(
            name='COD Zone', default_fee=Decimal('25.00'),
        )
        DeliveryZoneArea.objects.create(
            zone=cls.zone, area_name='Barangay Malinis',
        )

    def _make_order(self, *, order_type='delivery', payment_method='cash',
                    status='preparing', approved=True, confirmed=True,
                    subtotal=Decimal('100.00'), discount=Decimal('0.00'),
                    packaging_fee=Decimal('0.00'),
                    delivery_fee=Decimal('25.00'), total=None, quoted_fee=None):
        if total is None:
            total = subtotal - discount + (
                delivery_fee if order_type == 'delivery' else Decimal('0.00')
            )
        order = Order.objects.create(
            customer_name='COD Customer',
            customer_phone='09171234567',
            order_type=order_type,
            status=status,
            payment_method=payment_method,
            delivery_address='123 Mabini Street',
            barangay='Barangay Malinis',
            subtotal=subtotal,
            discount=discount,
            packaging_fee=packaging_fee,
            delivery_fee=delivery_fee if order_type == 'delivery' else Decimal('0.00'),
            total=total,
        )
        OrderItem.objects.create(
            order=order,
            product=None,
            product_name='Coffee',
            category_name='Coffee',
            size='none',
            quantity=1,
            unit_price=subtotal,
            subtotal=subtotal,
        )
        if order_type == 'delivery' and approved:
            DeliveryQuotation.objects.create(
                order=order,
                version=1,
                status=DeliveryQuotation.STATUS_APPROVED,
                quoted_fee=(
                    delivery_fee if quoted_fee is None else quoted_fee
                ),
                approved_at=timezone.now(),
                created_by=self.cashier,
            )
        if order_type == 'delivery' and confirmed:
            order.delivery_confirmed_at = timezone.now()
            order.delivery_confirmed_by = self.cashier
            order.save(update_fields=[
                'delivery_confirmed_at', 'delivery_confirmed_by',
            ])
        return order

    def _collect(self, order, amount=None, actor=None):
        return record_cod_collection(
            order.pk,
            amount if amount is not None else order.total,
            actor or self.cashier,
        )

    def _make_collection(self, order):
        collection = self._collect(order, order.total)
        order.refresh_from_db()
        return collection

    def _collect_via_view(self, order, amount=None):
        establish_otp_proof(self.client, self.cashier)
        return self.client.post(
            reverse('orders:delivery_cod_collect', args=[order.pk]),
            {'amount_paid': str(amount if amount is not None else order.total)},
        )


class CodCollectionCreationTests(CodCollectionTestBase):
    def test_valid_collection_creates_one_record_and_strict_audit(self):
        order = self._make_order()
        collection = self._collect(order, Decimal('150.00'))
        order.refresh_from_db()
        self.assertEqual(CODCollection.objects.count(), 1)
        self.assertEqual(collection.order_id, order.pk)
        self.assertEqual(collection.amount_received, Decimal('150.00'))
        self.assertEqual(collection.change_given, Decimal('25.00'))
        self.assertEqual(collection.collected_by_id, self.cashier.pk)
        self.assertEqual(collection.collected_at, order.paid_at)
        self.assertTrue(order.is_paid)
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertTrue(cod_collection_recorded(order))
        self.assertTrue(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_type='order', object_id=str(order.pk),
        ).exists())

    def test_collection_advances_order_updated_at(self):
        order = self._make_order()
        stale = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(updated_at=stale)
        order.refresh_from_db()
        self.assertEqual(order.updated_at, stale)

        self._collect(order)

        order.refresh_from_db()
        self.assertGreater(order.updated_at, stale)

    def test_exact_payment_and_overpayment_calculate_change(self):
        for amount, expected_change in (
            (Decimal('125.00'), Decimal('0.00')),
            (Decimal('150.00'), Decimal('25.00')),
        ):
            with self.subTest(amount=amount):
                order = self._make_order()
                collection = self._collect(order, amount)
                self.assertEqual(collection.amount_received, amount)
                self.assertEqual(collection.change_given, expected_change)
                order.refresh_from_db()
                self.assertEqual(order.change_amount, expected_change)
                self.assertEqual(CODCollection.objects.filter(order=order).count(), 1)

    def test_collection_before_staff_confirmation_is_rejected(self):
        missing_time = self._make_order(confirmed=False)
        missing_time.delivery_confirmed_by = self.cashier
        missing_time.save(update_fields=['delivery_confirmed_by'])
        missing_by = self._make_order(confirmed=False)
        missing_by.delivery_confirmed_at = timezone.now()
        missing_by.save(update_fields=['delivery_confirmed_at'])
        for order in (missing_time, missing_by):
            with self.subTest(order=order.pk):
                with self.assertRaises(ValueError):
                    self._collect(order)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_collection_for_unapproved_quotation_is_rejected(self):
        order = self._make_order(approved=False)
        DeliveryQuotation.objects.create(
            order=order,
            version=1,
            status=DeliveryQuotation.STATUS_QUOTED,
            quoted_fee=Decimal('25.00'),
            created_by=self.cashier,
        )
        with self.assertRaises(ValueError):
            self._collect(order)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_collection_rejected_when_approved_fee_differs_from_order_fee(self):
        order = self._make_order(quoted_fee=Decimal('30.00'))
        with self.assertRaises(ValueError):
            self._collect(order, Decimal('150.00'))
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_collection_rejected_when_stored_total_differs_from_approved_total(self):
        order = self._make_order(total=Decimal('120.00'))
        with self.assertRaises(ValueError):
            self._collect(order, Decimal('125.00'))
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_approved_total_uses_discount_then_delivery_fee_for_change(self):
        order = self._make_order(
            subtotal=Decimal('100.00'),
            discount=Decimal('10.00'),
            delivery_fee=Decimal('25.00'),
        )
        self.assertEqual(order.total, Decimal('115.00'))
        collection = self._collect(order, Decimal('130.00'))
        self.assertEqual(collection.amount_received, Decimal('130.00'))
        self.assertEqual(collection.change_given, Decimal('15.00'))
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal('130.00'))
        self.assertEqual(order.change_amount, Decimal('15.00'))

    def test_collection_for_non_delivery_and_non_cod_is_rejected(self):
        dine_in = self._make_order(order_type='dine_in', status='preparing')
        gcash = self._make_order(payment_method='gcash', status='preparing')
        for order in (dine_in, gcash):
            with self.subTest(order=order.pk):
                with self.assertRaises(ValueError):
                    self._collect(order)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_collection_in_invalid_order_states_is_rejected(self):
        for status in ('awaiting_payment', 'completed', 'cancelled'):
            with self.subTest(status=status):
                order = self._make_order(status=status)
                with self.assertRaises(ValueError):
                    self._collect(order)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_invalid_amounts_are_rejected(self):
        order = self._make_order()
        invalid_amounts = (
            Decimal('-1.00'), Decimal('0.00'), Decimal('100.00'),
            Decimal('NaN'), Decimal('Infinity'), Decimal('-Infinity'),
            'abc', '100.001', Decimal('999999999.99'),
        )
        for raw in invalid_amounts:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self._collect(order, raw)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_extreme_finite_amounts_are_rejected_without_payment_or_collection(self):
        order = self._make_order()
        for raw in (
            '1e999999', Decimal('1e999999'), '1E+1000000',
            Decimal('9.9e999999'), Decimal('1e999999999'),
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self._collect(order, raw)
                order.refresh_from_db()
                self.assertFalse(order.is_paid)
                self.assertIsNone(order.paid_at)
                self.assertFalse(
                    CODCollection.objects.filter(order=order).exists()
                )

        response = self._collect_via_view(order, '1e999999')
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_zero_rejected_even_when_total_is_zero(self):
        order = self._make_order(
            subtotal=Decimal('0.00'), delivery_fee=Decimal('0.00'),
            total=Decimal('0.00'),
        )
        with self.assertRaises(ValueError):
            self._collect(order, Decimal('0.00'))
        order.refresh_from_db()
        self.assertFalse(order.is_paid)

    def test_customer_and_kitchen_cannot_use_collection_endpoint(self):
        order = self._make_order()
        for user in (self.customer, self.kitchen):
            with self.subTest(user=user.username):
                establish_otp_proof(self.client, user)
                self.client.post(
                    reverse('orders:delivery_cod_collect', args=[order.pk]),
                    {'amount_paid': str(order.total)},
                )
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_non_cashier_actor_rejected_by_service(self):
        order = self._make_order()
        for actor in (self.kitchen, self.customer):
            with self.subTest(actor=actor.username):
                with self.assertRaises(ValueError):
                    self._collect(order, actor=actor)
        self.assertFalse(CODCollection.objects.filter(order=order).exists())


class _OrderItemsOverride:
    """Temporary descriptor returning caller-supplied items for Order.items."""

    def __init__(self, items):
        self._items = items

    def __get__(self, instance, owner):
        return SimpleNamespace(all=lambda: self._items)


class CodCollectionFinancialValidationTests(CodCollectionTestBase):
    def _error_with_override(self, field, value):
        order = self._make_order()
        if field in ('item_subtotal', 'item_packaging_fee_unit'):
            item = order.items.get()
            if field == 'item_subtotal':
                item.subtotal = value
            else:
                item.packaging_fee_unit = value
            with mock.patch.object(
                Order, 'items', new=_OrderItemsOverride([item])
            ):
                return approved_delivery_total_error(order)[0]
        if field == 'quoted_fee':
            quote = order.quotations.get()
            quote.quoted_fee = value
            with mock.patch(
                'apps.orders.services.get_approved_quotation',
                return_value=quote,
            ), mock.patch(
                'apps.orders.services.get_active_quotation',
                return_value=quote,
            ):
                return approved_delivery_total_error(order)[0]
        setattr(order, field, value)
        return approved_delivery_total_error(order)[0]

    def test_collection_rejects_each_stored_breakdown_mismatch_without_repair(self):
        cases = (
            ('subtotal', Decimal('99.00'), 'subtotal'),
            ('packaging_fee', Decimal('5.00'), 'packaging fee'),
            ('delivery_fee', Decimal('30.00'), 'delivery fee'),
            ('total', Decimal('130.00'), 'order total'),
        )
        for field, value, message_part in cases:
            with self.subTest(field=field):
                order = self._make_order()
                Order.objects.filter(pk=order.pk).update(**{field: value})
                order.refresh_from_db()
                error, approved_total = approved_delivery_total_error(order)
                self.assertIsNotNone(error)
                self.assertIn(message_part, error.lower())
                self.assertIsNone(approved_total)
                with self.assertRaises(ValueError):
                    self._collect(order)
                order.refresh_from_db()
                self.assertEqual(getattr(order, field), value)
                self.assertFalse(order.is_paid)
                self.assertFalse(CODCollection.objects.filter(order=order).exists())

    def test_completion_rejects_inconsistent_breakdown_after_collection(self):
        order = self._make_order(status='ready')
        self._collect(order)
        Order.objects.filter(pk=order.pk).update(subtotal=Decimal('99.00'))
        order.refresh_from_db()
        self.assertTrue(cod_collection_recorded(order))
        with self.assertRaises(ValueError) as raised:
            validate_status_transition('ready', 'completed', order=order)
        self.assertIn('subtotal', str(raised.exception).lower())
        order.refresh_from_db()
        self.assertEqual(order.subtotal, Decimal('99.00'))

    def test_negative_values_are_rejected(self):
        fields = (
            'subtotal', 'packaging_fee', 'discount', 'delivery_fee',
            'total', 'quoted_fee', 'item_subtotal',
            'item_packaging_fee_unit',
        )
        for field in fields:
            with self.subTest(field=field):
                error = self._error_with_override(field, Decimal('-1.00'))
                self.assertIsNotNone(error)
                self.assertIn('cannot be negative', error.lower())

    def test_non_finite_values_are_rejected(self):
        fields = (
            'subtotal', 'packaging_fee', 'discount', 'delivery_fee',
            'total', 'quoted_fee', 'item_subtotal',
            'item_packaging_fee_unit',
        )
        for field in fields:
            for value in (
                Decimal('NaN'), Decimal('Infinity'), Decimal('-Infinity'),
            ):
                with self.subTest(field=field, value=value):
                    error = self._error_with_override(field, value)
                    self.assertIsNotNone(error)
                    self.assertIn('invalid', error.lower())

    def test_excessive_precision_is_rejected_not_rounded(self):
        fields = (
            'subtotal', 'packaging_fee', 'discount', 'delivery_fee',
            'total', 'quoted_fee', 'item_subtotal',
            'item_packaging_fee_unit',
        )
        for field in fields:
            with self.subTest(field=field):
                error = self._error_with_override(field, Decimal('100.001'))
                self.assertIsNotNone(error)
                self.assertIn('two decimal places', error.lower())

        order = self._make_order()
        order.total = Decimal('125.000')
        error, approved_total = approved_delivery_total_error(order)
        self.assertIsNone(error)
        self.assertEqual(approved_total, Decimal('125.00'))

    def test_field_maximum_limits_are_rejected(self):
        fields = (
            'subtotal', 'packaging_fee', 'discount', 'delivery_fee',
            'total', 'quoted_fee', 'item_subtotal',
        )
        for field in fields:
            with self.subTest(field=field):
                error = self._error_with_override(
                    field, Decimal('100000000.00'),
                )
                self.assertIsNotNone(error)
                self.assertIn('maximum allowed amount', error.lower())

        error = self._error_with_override(
            'item_packaging_fee_unit', Decimal('1000000.00'),
        )
        self.assertIsNotNone(error)
        self.assertIn('maximum allowed amount', error.lower())

    def test_zero_total_delivery_order_is_rejected_before_confirmation(self):
        awaiting = self._make_order(
            status='awaiting_payment', confirmed=False,
            subtotal=Decimal('0.00'), delivery_fee=Decimal('0.00'),
            total=Decimal('0.00'), quoted_fee=Decimal('0.00'),
        )
        confirm_error = delivery_confirmation_error(awaiting)
        self.assertIsNotNone(confirm_error)
        self.assertIn('greater than zero', confirm_error.lower())
        cod_error, approved_total = approved_delivery_total_error(awaiting)
        self.assertIsNotNone(cod_error)
        self.assertIn('greater than zero', cod_error.lower())
        self.assertIsNone(approved_total)

        preparing = self._make_order(
            subtotal=Decimal('0.00'), delivery_fee=Decimal('0.00'),
            total=Decimal('0.00'), quoted_fee=Decimal('0.00'),
        )
        with self.assertRaises(ValueError) as raised:
            self._collect(preparing)
        self.assertIn('greater than zero', str(raised.exception).lower())
        preparing.refresh_from_db()
        self.assertFalse(preparing.is_paid)
        self.assertFalse(CODCollection.objects.filter(order=preparing).exists())


class CodCollectionImmutabilityTests(CodCollectionTestBase):
    def test_model_save_and_delete_are_blocked(self):
        order = self._make_order()
        collection = self._make_collection(order)
        collection.amount_received = Decimal('999.00')
        with self.assertRaises(ValidationError):
            collection.save()
        collection.refresh_from_db()
        self.assertEqual(collection.amount_received, Decimal('125.00'))
        with self.assertRaises(ValidationError):
            collection.delete()
        self.assertTrue(CODCollection.objects.filter(pk=collection.pk).exists())

    def test_queryset_update_delete_and_bulk_update_are_blocked(self):
        order = self._make_order()
        collection = self._make_collection(order)
        with self.assertRaises(ValidationError):
            CODCollection.objects.filter(pk=collection.pk).update(
                amount_received=Decimal('999.00'),
            )
        with self.assertRaises(ValidationError):
            CODCollection.objects.filter(pk=collection.pk).delete()
        collection.amount_received = Decimal('999.00')
        with self.assertRaises(ValidationError):
            CODCollection.objects.bulk_update([collection], ['amount_received'])
        collection.refresh_from_db()
        self.assertEqual(collection.amount_received, Decimal('125.00'))

    def test_database_trigger_blocks_raw_update_and_delete(self):
        order = self._make_order()
        collection = self._make_collection(order)
        table = CODCollection._meta.db_table
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f'UPDATE {table} SET amount_received = %s WHERE id = %s',
                        [Decimal('999.00'), collection.pk],
                    )
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f'DELETE FROM {table} WHERE id = %s', [collection.pk],
                    )
        collection.refresh_from_db()
        self.assertEqual(collection.amount_received, Decimal('125.00'))
        self.assertTrue(CODCollection.objects.filter(pk=collection.pk).exists())

    def test_public_creation_helper_is_removed(self):
        from apps.orders import models as order_models
        self.assertFalse(hasattr(order_models, 'allow_cod_collection_creation'))
        self.assertTrue(hasattr(order_models, '_allow_cod_collection_creation'))

    def test_ordinary_orm_creation_outside_service_is_blocked(self):
        order = self._make_order()
        now = timezone.now()
        defaults = dict(
            amount_received=order.total, change_given=Decimal('0.00'),
            collected_by=self.cashier, collected_at=now,
        )
        with self.assertRaises(PermissionError):
            CODCollection.objects.create(order=order, **defaults)
        instance = CODCollection(order=order, **defaults)
        with self.assertRaises(PermissionError):
            instance.save()
        with self.assertRaises(PermissionError):
            CODCollection.objects.bulk_create([instance])
        with self.assertRaises(PermissionError):
            CODCollection.objects.get_or_create(order=order, defaults=defaults)
        with self.assertRaises(PermissionError):
            CODCollection.objects.update_or_create(order=order, defaults=defaults)
        with self.assertRaises(PermissionError):
            CODCollection._base_manager.create(order=order, **defaults)
        with self.assertRaises(PermissionError):
            CODCollection._base_manager.bulk_create([instance])
        with self.assertRaises(PermissionError):
            instance.save_base()
        self.assertEqual(CODCollection.objects.count(), 0)

    def test_save_base_cannot_update_an_existing_collection(self):
        order = self._make_order()
        collection = self._make_collection(order)
        collection.amount_received = Decimal('999.00')
        with self.assertRaises(ValidationError):
            collection.save_base()
        collection.refresh_from_db()
        self.assertEqual(collection.amount_received, Decimal('125.00'))

    def test_admin_does_not_expose_collection_model(self):
        self.assertFalse(django_admin.site.is_registered(CODCollection))
        with self.assertRaises(NoReverseMatch):
            reverse('admin:orders_codcollection_change', args=[1])


class CodCollectionCompletionTests(CodCollectionTestBase):
    def _set_ready(self, order):
        Order.objects.filter(pk=order.pk).update(status='ready')
        order.refresh_from_db()
        return order

    def test_completion_without_collection_rejected_even_with_audit_log(self):
        order = self._set_ready(self._make_order())
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(
            is_paid=True, paid_at=now, amount_paid=order.total,
            change_amount=Decimal('0.00'), cashier=self.cashier,
        )
        AuditLog.objects.create(
            user=self.cashier, action='delivery_order.cod_collected',
            object_type='order', object_id=str(order.pk),
            object_repr=str(order),
        )
        order.refresh_from_db()
        self.assertFalse(cod_collection_recorded(order))
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=order)

    def test_collection_from_another_order_cannot_authorize(self):
        first = self._make_order()
        first_collection = self._make_collection(first)
        second = self._set_ready(self._make_order())
        Order.objects.filter(pk=second.pk).update(
            is_paid=True, paid_at=first_collection.collected_at,
            amount_paid=first_collection.amount_received,
            change_amount=first_collection.change_given,
            cashier=self.cashier,
        )
        second.refresh_from_db()
        self.assertFalse(cod_collection_recorded(second))
        with self.assertRaises(ValueError):
            validate_status_transition('ready', 'completed', order=second)

    def test_mismatched_payment_fields_reject_completion(self):
        mutations = (
            ('amount', {'amount_paid': Decimal('126.00')}),
            ('change', {'change_amount': Decimal('1.00')}),
            ('cashier', {'cashier': self.admin}),
            ('paid_at', {'paid_at': None}),
        )
        for label, values in mutations:
            with self.subTest(mismatch=label):
                order = self._set_ready(self._make_order())
                self._make_collection(order)
                Order.objects.filter(pk=order.pk).update(**values)
                order.refresh_from_db()
                self.assertFalse(cod_collection_recorded(order))
                with self.assertRaises(ValueError):
                    validate_status_transition('ready', 'completed', order=order)

    def test_correct_collection_allows_completion(self):
        order = self._make_order(status='ready')
        self._make_collection(order)
        order.refresh_from_db()
        validate_status_transition('ready', 'completed', order=order)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'completed'},
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')

    def test_completion_by_different_staff_preserves_collector_update_status(self):
        order = self._set_ready(self._make_order())
        collection = self._collect(order, Decimal('150.00'))
        order.refresh_from_db()
        establish_otp_proof(self.client, self.admin)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'completed'},
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        collection.refresh_from_db()
        self.assertEqual(order.status, 'completed')
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertEqual(collection.collected_by_id, self.cashier.pk)
        self.assertTrue(cod_collection_recorded(order))
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))
        self.assertTrue(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk), user=self.cashier,
        ).exists())
        self.assertTrue(AuditLog.objects.filter(
            action='order.status_changed',
            object_id=str(order.pk), user=self.admin,
        ).exists())

    def test_completion_by_different_staff_preserves_collector_quick_status(self):
        order = self._set_ready(self._make_order())
        collection = self._collect(order, Decimal('150.00'))
        order.refresh_from_db()
        establish_otp_proof(self.client, self.admin)
        response = self.client.post(
            reverse('orders:quick_status_advance', args=[order.pk]),
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        collection.refresh_from_db()
        self.assertEqual(order.status, 'completed')
        self.assertEqual(order.cashier_id, self.cashier.pk)
        self.assertEqual(collection.collected_by_id, self.cashier.pk)
        self.assertTrue(cod_collection_recorded(order))
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))
        self.assertTrue(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk), user=self.cashier,
        ).exists())
        self.assertTrue(AuditLog.objects.filter(
            action='order.status_changed',
            object_id=str(order.pk), user=self.admin,
        ).exists())

    def test_other_order_types_keep_existing_completion_rules(self):
        paid_dine_in = self._make_order(order_type='dine_in', status='ready')
        Order.objects.filter(pk=paid_dine_in.pk).update(
            is_paid=True, paid_at=timezone.now(), cashier=self.cashier,
        )
        paid_dine_in.refresh_from_db()
        validate_status_transition('ready', 'completed', order=paid_dine_in)

        unpaid_takeout = self._make_order(order_type='takeout', status='ready')
        with self.assertRaises(ValueError):
            validate_status_transition(
                'ready', 'completed', order=unpaid_takeout,
            )

        delivery_gcash = self._make_order(
            payment_method='gcash', status='ready',
        )
        Order.objects.filter(pk=delivery_gcash.pk).update(
            is_paid=True, gcash_status='verified', paid_at=timezone.now(),
            amount_paid=delivery_gcash.total, cashier=self.cashier,
        )
        delivery_gcash.refresh_from_db()
        self.assertFalse(cod_collection_recorded(delivery_gcash))
        validate_status_transition(
            'ready', 'completed', order=delivery_gcash,
        )


class CodCollectionTransactionTests(CodCollectionTestBase):
    def test_audit_database_failure_rolls_back_collection_and_payment(self):
        order = self._make_order()
        with mock.patch.object(
            AuditLog.objects, 'create',
            side_effect=DatabaseError('audit down'),
        ):
            with self.assertRaises(DatabaseError):
                self._collect(order, order.total)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.amount_paid, Decimal('0.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertEqual(CODCollection.objects.count(), 0)
        self.assertFalse(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk),
        ).exists())

    def test_custom_audit_logger_cannot_bypass_mandatory_audit(self):
        order = self._make_order()
        calls = []

        def fake_logger(*args, **kwargs):
            calls.append((args, kwargs))

        with self.assertRaises(TypeError):
            record_cod_collection(
                order.pk, order.total, self.cashier,
                audit_logger=fake_logger,
            )
        self.assertEqual(calls, [])
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertEqual(CODCollection.objects.count(), 0)
        self.assertFalse(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk),
        ).exists())

    def test_collection_creation_failure_leaves_payment_unchanged(self):
        order = self._make_order()
        with mock.patch.object(
            CODCollection.objects, 'create',
            side_effect=DatabaseError('collection down'),
        ):
            with self.assertRaises(DatabaseError):
                self._collect(order, order.total)
        order.refresh_from_db()
        self.assertFalse(order.is_paid)
        self.assertIsNone(order.paid_at)
        self.assertEqual(order.amount_paid, Decimal('0.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertFalse(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk),
        ).exists())

    def test_duplicate_submission_creates_one_collection_and_preserves_payment(self):
        order = self._make_order()
        collection = self._collect(order, Decimal('150.00'))
        order.refresh_from_db()
        paid_at = order.paid_at
        audits_before = AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk),
        ).count()
        with self.assertRaises(ValueError):
            self._collect(order, Decimal('200.00'))
        order.refresh_from_db()
        self.assertEqual(CODCollection.objects.filter(order=order).count(), 1)
        self.assertEqual(CODCollection.objects.get(order=order).pk, collection.pk)
        self.assertEqual(order.amount_paid, Decimal('150.00'))
        self.assertEqual(order.change_amount, Decimal('25.00'))
        self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(AuditLog.objects.filter(
            action='delivery_order.cod_collected',
            object_id=str(order.pk),
        ).count(), audits_before)

    def test_duplicate_view_submission_is_safe(self):
        order = self._make_order()
        response = self._collect_via_view(order, Decimal('150.00'))
        self.assertEqual(response.status_code, 302)
        response = self._collect_via_view(order, Decimal('200.00'))
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(CODCollection.objects.filter(order=order).count(), 1)
        self.assertEqual(order.amount_paid, Decimal('150.00'))


class _FakeSQLiteCursor:
    def __init__(self, connection):
        self._cursor = connection.cursor()

    def execute(self, sql, params=None):
        if params is not None:
            sql = sql.replace('%s', '?')
        if params is None:
            return self._cursor.execute(sql)
        return self._cursor.execute(sql, params)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def close(self):
        self._cursor.close()


class _FakeSQLiteConnection:
    vendor = 'sqlite'

    def __init__(self, trigger_sql=None):
        self._conn = sqlite3.connect(':memory:')
        self._conn.execute(
            'CREATE TABLE orders_codcollection '
            '(id INTEGER PRIMARY KEY, amount_received NUMERIC, change_given NUMERIC)'
        )
        self._conn.execute(
            'INSERT INTO orders_codcollection '
            '(id, amount_received, change_given) VALUES (1, 10, 0)'
        )
        if trigger_sql:
            self._conn.executescript(trigger_sql)

    def cursor(self):
        return _FakeSQLiteCursor(self._conn)

    def close(self):
        self._conn.close()

    def trigger_names(self):
        cursor = self._conn.cursor()
        try:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
            return {row[0] for row in cursor.fetchall()}
        finally:
            cursor.close()

    def trigger_sql(self, name):
        cursor = self._conn.cursor()
        try:
            cursor.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'trigger' AND name = ?",
                [name],
            )
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            cursor.close()


class _FakeSQLiteSchemaEditor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=None):
        cursor = self.connection.cursor()
        try:
            cursor.execute(sql, params or [])
        finally:
            cursor.close()


class _FakePGCursor:
    def __init__(self, connection):
        self.connection = connection
        self._rows = []
        self._one = None

    def execute(self, sql, params=None):
        normalized = ' '.join(sql.split())
        if 'SELECT current_schema()' in normalized:
            self._rows = [('public',)]
            self._one = ('public',)
        elif 'FROM pg_proc' in normalized:
            self._rows = list(self.connection.function_rows)
            self._one = self._rows[0] if self._rows else None
        elif 'FROM pg_trigger' in normalized:
            self._rows = list(self.connection.trigger_rows)
            self._one = self._rows[0] if self._rows else None
        else:
            self.connection.ddl.append(sql)
            self._rows = []
            self._one = None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakePGConnection:
    vendor = 'postgresql'

    def __init__(self, function_rows=(), trigger_rows=()):
        self.function_rows = list(function_rows)
        self.trigger_rows = list(trigger_rows)
        self.ddl = []

    def cursor(self):
        return _FakePGCursor(self)


class _FakePGSchemaEditor:
    def __init__(self, connection):
        self.connection = connection

    def quote_name(self, name):
        return f'"{name}"'

    def execute(self, sql, params=None):
        self.connection.ddl.append(sql)


class CodCollectionMigrationTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.migration = importlib.import_module(
            'apps.orders.migrations.0036_phase4_cod_collection'
        )

    def _sqlite_editor(self, trigger_sql=None):
        return _FakeSQLiteSchemaEditor(
            _FakeSQLiteConnection(trigger_sql=trigger_sql)
        )

    def _pg_editor(self, **overrides):
        return _FakePGSchemaEditor(_FakePGConnection(**overrides))

    def test_sqlite_forward_and_reverse_manage_only_migration_triggers(self):
        editor = self._sqlite_editor()
        self.migration.create_codcollection_triggers(None, editor)
        self.assertEqual(
            editor.connection.trigger_names(),
            {
                'orders_codcollection_no_update',
                'orders_codcollection_no_delete',
            },
        )
        cursor = editor.connection.cursor()
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                cursor.execute(
                    'UPDATE orders_codcollection SET amount_received = 999 '
                    'WHERE id = 1'
                )
            with self.assertRaises(sqlite3.DatabaseError):
                cursor.execute(
                    'DELETE FROM orders_codcollection WHERE id = 1'
                )
        finally:
            cursor.close()

        self.migration.remove_codcollection_triggers(None, editor)
        self.assertEqual(editor.connection.trigger_names(), set())

    def test_sqlite_forward_collision_fails_without_changing_existing_trigger(self):
        existing_sql = (
            'CREATE TRIGGER orders_codcollection_no_update '
            'BEFORE UPDATE ON orders_codcollection '
            'BEGIN SELECT 1; END;'
        )
        editor = self._sqlite_editor(existing_sql)
        with self.assertRaises(RuntimeError) as raised:
            self.migration.create_codcollection_triggers(None, editor)
        self.assertIn('already exist', str(raised.exception).lower())
        self.assertEqual(
            editor.connection.trigger_names(),
            {'orders_codcollection_no_update'},
        )
        self.assertIn(
            'SELECT 1',
            editor.connection.trigger_sql('orders_codcollection_no_update'),
        )

    def test_sqlite_reverse_refuses_to_drop_pre_existing_trigger(self):
        existing_sql = (
            'CREATE TRIGGER orders_codcollection_no_update '
            'BEFORE UPDATE ON orders_codcollection '
            'BEGIN SELECT 1; END;'
        )
        editor = self._sqlite_editor(existing_sql)
        with self.assertRaises(RuntimeError) as raised:
            self.migration.remove_codcollection_triggers(None, editor)
        self.assertIn('refusing to drop', str(raised.exception).lower())
        self.assertIn(
            'SELECT 1',
            editor.connection.trigger_sql('orders_codcollection_no_update'),
        )

    def test_pg_forward_refuses_existing_function_before_any_ddl(self):
        editor = self._pg_editor(function_rows=[(1, 'BEGIN END;')])
        with self.assertRaises(RuntimeError) as raised:
            self.migration.create_codcollection_triggers(None, editor)
        self.assertIn('already exists', str(raised.exception).lower())
        self.assertEqual(editor.connection.ddl, [])

    def test_pg_forward_refuses_existing_trigger_before_any_ddl(self):
        editor = self._pg_editor(
            trigger_rows=[('orders_codcollection_no_update', 9)]
        )
        with self.assertRaises(RuntimeError) as raised:
            self.migration.create_codcollection_triggers(None, editor)
        self.assertIn('already exist', str(raised.exception).lower())
        self.assertEqual(editor.connection.ddl, [])

    def test_pg_forward_creates_scoped_function_and_triggers_without_or_replace(self):
        editor = self._pg_editor()
        self.migration.create_codcollection_triggers(None, editor)
        ddl = '\n'.join(editor.connection.ddl)
        self.assertIn(
            'CREATE FUNCTION "public"."orders_codcollection_immutable_fn"()',
            ddl,
        )
        self.assertNotIn('CREATE OR REPLACE', ddl.upper())
        self.assertEqual(ddl.count('CREATE TRIGGER'), 2)
        self.assertIn('ON "public"."orders_codcollection"', ddl)

    def test_pg_reverse_refuses_foreign_function_or_trigger(self):
        foreign_function = self._pg_editor(
            function_rows=[(1, 'BEGIN RETURN NEW; END;')]
        )
        with self.assertRaises(RuntimeError):
            self.migration.remove_codcollection_triggers(None, foreign_function)
        self.assertEqual(foreign_function.connection.ddl, [])

        foreign_trigger = self._pg_editor(
            function_rows=[(1, self.migration._PG_BODY)],
            trigger_rows=[('orders_codcollection_no_update', 2)],
        )
        with self.assertRaises(RuntimeError):
            self.migration.remove_codcollection_triggers(None, foreign_trigger)
        self.assertEqual(foreign_trigger.connection.ddl, [])

    def test_pg_reverse_drops_only_owned_objects(self):
        editor = self._pg_editor(
            function_rows=[(1, self.migration._PG_BODY)],
            trigger_rows=[
                ('orders_codcollection_no_update', 1),
                ('orders_codcollection_no_delete', 1),
            ],
        )
        self.migration.remove_codcollection_triggers(None, editor)
        ddl = '\n'.join(editor.connection.ddl)
        self.assertIn(
            'DROP TRIGGER IF EXISTS "orders_codcollection_no_update" '
            'ON "public"."orders_codcollection"',
            ddl,
        )
        self.assertIn(
            'DROP TRIGGER IF EXISTS "orders_codcollection_no_delete" '
            'ON "public"."orders_codcollection"',
            ddl,
        )
        self.assertIn(
            'DROP FUNCTION IF EXISTS '
            '"public"."orders_codcollection_immutable_fn"()',
            ddl,
        )


class CodCollectionConcurrencyTests(TransactionTestCase):
    """PostgreSQL-only concurrency check; SQLite cannot provide row locks."""

    databases = {'default'}

    @_require_postgresql
    def test_parallel_collections_create_exactly_one_record(self):
        cashier = _user('p4cod_thread_cashier', 'cashier')
        zone = DeliveryZone.objects.create(
            name='COD Thread Zone', default_fee=Decimal('25.00'),
        )
        DeliveryZoneArea.objects.create(
            zone=zone, area_name='Barangay Thread',
        )
        order = Order.objects.create(
            customer_name='Thread Customer',
            order_type='delivery',
            status='preparing',
            payment_method='cash',
            delivery_address='Thread Street',
            barangay='Barangay Thread',
            subtotal=Decimal('100.00'),
            delivery_fee=Decimal('25.00'),
            total=Decimal('125.00'),
            delivery_confirmed_at=timezone.now(),
            delivery_confirmed_by=cashier,
        )
        OrderItem.objects.create(
            order=order,
            product=None,
            product_name='Coffee',
            category_name='Coffee',
            size='none',
            quantity=1,
            unit_price=Decimal('100.00'),
            subtotal=Decimal('100.00'),
        )
        DeliveryQuotation.objects.create(
            order=order, version=1,
            status=DeliveryQuotation.STATUS_APPROVED,
            quoted_fee=Decimal('25.00'),
            approved_at=timezone.now(), created_by=cashier,
        )
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            try:
                barrier.wait(timeout=10)
                record_cod_collection(order.pk, order.total, cashier)
                results.append('ok')
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(results, ['ok'])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertIn('already been recorded', str(errors[0]))
        collection = CODCollection.objects.get(order=order)
        self.assertEqual(collection.amount_received, Decimal('125.00'))
        self.assertEqual(collection.change_given, Decimal('0.00'))
        self.assertEqual(collection.collected_by_id, cashier.pk)
        self.assertIsNotNone(collection.collected_at)
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        self.assertEqual(order.amount_paid, Decimal('125.00'))
        self.assertEqual(order.change_amount, Decimal('0.00'))
        self.assertEqual(order.cashier_id, cashier.pk)
        self.assertEqual(order.paid_at, collection.collected_at)
