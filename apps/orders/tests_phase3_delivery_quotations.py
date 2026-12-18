"""Phase 3 focused tests for staff delivery quotation management."""
from decimal import Decimal
import functools
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from apps.audit.models import AuditLog
from apps.orders.models import (
    DeliveryQuotation,
    DeliveryZone,
    DeliveryZoneArea,
    Order,
)

User = get_user_model()
PASSWORD = 'kdm-quotation-test-1'


def _user(username, role):
    return User.objects.create_user(
        username=username, password=PASSWORD, role=role,
    )


def _zone(name='Zone A', fee='25.00'):
    return DeliveryZone.objects.create(
        name=name, default_fee=Decimal(fee),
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
        'total': Decimal('100.00'),
    }
    data.update(overrides)
    return Order.objects.create(**data)


def _submit_url(order):
    return reverse('orders:delivery_quotation_submit', args=[order.pk])


def _require_sqlite(test_func):
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'sqlite':
            self.skipTest(
                'SQLite lock handling is SQLite-only. '
                f'Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


class DeliveryQuotationPermissionTests(TestCase):

    def setUp(self):
        self.admin = _user('quote_admin', 'admin')
        self.cashier = _user('quote_cashier', 'cashier')
        self.kitchen = _user('quote_kitchen', 'kitchen_staff')
        self.customer = _user('quote_customer', 'customer')
        self.order = _order()
        self.list_url = reverse('orders:delivery_quotation_list')

    def test_admin_and_cashier_can_view_quotation_list(self):
        for user in (self.admin, self.cashier):
            self.client.force_login(user)
            response = self.client.get(self.list_url)
            self.assertEqual(response.status_code, 200, user.role)
            self.assertContains(response, self.order.order_number)

    def test_admin_and_cashier_can_create_quotation(self):
        for index, user in enumerate((self.admin, self.cashier), start=1):
            order = _order(customer_name=f'Customer {index}')
            zone = _zone(name=f'Zone {index}')
            order.delivery_zone = zone
            order.save(update_fields=['delivery_zone'])
            self.client.force_login(user)
            response = self.client.post(
                _submit_url(order),
                {'quoted_fee': '25.00', 'adjustment_reason': 'Default fee'},
            )
            self.assertEqual(response.status_code, 302, user.role)
            self.assertTrue(
                DeliveryQuotation.objects.filter(
                    order=order, version=1,
                ).exists(),
                user.role,
            )

    def test_kitchen_and_customer_cannot_access_quotation_pages_or_actions(self):
        for user in (self.kitchen, self.customer):
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(self.list_url).status_code, 302, user.role,
            )
            self.assertEqual(
                self.client.post(
                    _submit_url(self.order),
                    {'quoted_fee': '20.00', 'adjustment_reason': 'Test'},
                ).status_code,
                302,
                user.role,
            )
            self.assertEqual(
                self.client.get(
                    reverse('orders:order_detail', args=[self.order.pk]),
                ).status_code,
                302,
                user.role,
            )
        self.assertEqual(DeliveryQuotation.objects.count(), 0)

    def test_sidebar_hides_link_from_kitchen_and_shows_it_for_cashier(self):
        self.client.force_login(self.kitchen)
        response = self.client.get(reverse('kitchen:orders'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Delivery Quotations')

        self.client.force_login(self.cashier)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Delivery Quotations"')
        html = response.content.decode()
        anchor = re.search(
            r'<a [^>]*aria-label="Delivery Quotations"[^>]*>', html,
        ).group(0)
        self.assertIn('sidebar-link active', anchor)

    def test_quotation_sidebar_link_is_not_active_on_other_order_pages(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('orders:order_detail', args=[self.order.pk]),
        )
        html = response.content.decode()
        anchor = re.search(
            r'<a [^>]*aria-label="Delivery Quotations"[^>]*>', html,
        ).group(0)
        self.assertNotIn('sidebar-link active', anchor)


class DeliveryQuotationInitialTests(TestCase):

    def setUp(self):
        self.cashier = _user('quote_initial_cashier', 'cashier')
        self.client.force_login(self.cashier)
        self.zone = _zone(name='Zone A', fee='25.00')
        DeliveryZoneArea.objects.create(
            zone=self.zone, area_name='Barangay Malinis',
        )
        self.order = _order()
        self.order.delivery_zone = self.zone
        self.order.delivery_zone_name = 'Zone A'
        self.order.delivery_zone_area = 'Barangay Malinis'
        self.order.save(update_fields=[
            'delivery_zone', 'delivery_zone_name', 'delivery_zone_area',
        ])

    def test_initial_quotation_creates_version_one_with_snapshots(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.assertRedirects(
            response,
            reverse('orders:order_detail', args=[self.order.pk]),
        )
        quotation = DeliveryQuotation.objects.get(order=self.order)
        self.assertEqual(quotation.version, 1)
        self.assertEqual(quotation.status, 'quoted')
        self.assertEqual(quotation.quoted_fee, Decimal('25.00'))
        self.assertEqual(quotation.zone_id, self.zone.pk)
        self.assertEqual(quotation.zone_name_snapshot, 'Zone A')
        self.assertEqual(quotation.zone_area_snapshot, 'Barangay Malinis')
        self.assertEqual(
            quotation.zone_default_fee_snapshot, Decimal('25.00'),
        )
        self.assertEqual(quotation.created_by_id, self.cashier.pk)

        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('25.00'))
        self.assertEqual(self.order.delivery_fee, Decimal('0'))
        self.assertEqual(self.order.status, 'awaiting_payment')
        self.assertFalse(self.order.is_paid)
        self.assertEqual(self.order.total, Decimal('100.00'))

    def test_no_zone_manual_quotation_requires_reason_and_does_not_auto_assign(self):
        order = _order(barangay='Barangay Malinis')
        self.assertTrue(DeliveryZoneArea.objects.filter(
            normalized_name='barangay malinis', zone=self.zone,
        ).exists())

        response = self.client.post(
            _submit_url(order),
            {'quoted_fee': '30.00', 'adjustment_reason': ''},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.filter(order=order).count(), 0)
        order.refresh_from_db()
        self.assertIsNone(order.delivery_zone_id)
        self.assertEqual(order.quoted_delivery_fee, Decimal('0'))

        response = self.client.post(
            _submit_url(order),
            {'quoted_fee': '30.00', 'adjustment_reason': 'Manual delivery fee'},
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertIsNone(order.delivery_zone_id)
        self.assertEqual(order.quoted_delivery_fee, Decimal('30.00'))
        quotation = DeliveryQuotation.objects.get(order=order)
        self.assertEqual(quotation.version, 1)
        self.assertIsNone(quotation.zone_id)
        self.assertEqual(quotation.zone_name_snapshot, '')
        self.assertIsNone(quotation.zone_default_fee_snapshot)
        self.assertEqual(quotation.adjustment_reason, 'Manual delivery fee')

    def test_zone_default_fee_is_not_automatically_applied(self):
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('0'))
        self.assertFalse(DeliveryQuotation.objects.exists())

    def test_non_delivery_order_cannot_be_quoted(self):
        order = _order(order_type='dine_in')
        response = self.client.post(
            _submit_url(order),
            {'quoted_fee': '10.00', 'adjustment_reason': 'Not delivery'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DeliveryQuotation.objects.filter(order=order).exists())

    def test_zone_snapshots_remain_unchanged_after_zone_edit(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        quotation = DeliveryQuotation.objects.get(order=self.order)

        self.zone.name = 'Zone A Renamed'
        self.zone.default_fee = Decimal('60.00')
        self.zone.save(update_fields=['name', 'default_fee', 'updated_at'])
        DeliveryZoneArea.objects.filter(zone=self.zone).update(
            area_name='New Area Name',
        )

        quotation.refresh_from_db()
        self.assertEqual(quotation.zone_name_snapshot, 'Zone A')
        self.assertEqual(quotation.zone_area_snapshot, 'Barangay Malinis')
        self.assertEqual(
            quotation.zone_default_fee_snapshot, Decimal('25.00'),
        )


class DeliveryQuotationValidationTests(TestCase):

    def setUp(self):
        self.cashier = _user('quote_validation_cashier', 'cashier')
        self.client.force_login(self.cashier)
        self.zone = _zone(name='Zone A', fee='25.00')
        self.order = _order(
            delivery_zone=self.zone,
            delivery_zone_name='Zone A',
            delivery_zone_area='Barangay Malinis',
        )

    def test_negative_fee_is_rejected(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '-1.00', 'adjustment_reason': 'Negative'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.count(), 0)
        self.assertContains(response, 'Quoted delivery fee cannot be negative')

    def test_reason_required_when_fee_differs_from_zone_default(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '30.00', 'adjustment_reason': ''},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.count(), 0)
        self.assertContains(response, 'reason is required')

    def test_reason_optional_when_first_quote_matches_zone_default(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DeliveryQuotation.objects.count(), 1)

    def test_malformed_non_numeric_fee_is_rejected(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': 'not-a-number', 'adjustment_reason': 'Bad fee'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.count(), 0)
        self.assertContains(response, 'quoted_fee')

    def test_fee_with_too_many_decimal_places_is_rejected(self):
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.001', 'adjustment_reason': 'Too precise'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.count(), 0)

    def test_revision_always_requires_reason_even_if_same_fee(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DeliveryQuotation.objects.count(), 1)
        self.assertContains(response, 'reason is required for every quotation revision')

        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': 'Reconfirmed fee'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DeliveryQuotation.objects.count(), 2)


class DeliveryQuotationRevisionTests(TestCase):

    def setUp(self):
        self.cashier = _user('quote_revision_cashier', 'cashier')
        self.client.force_login(self.cashier)
        self.zone = _zone(name='Zone A', fee='25.00')
        self.order = _order(
            delivery_zone=self.zone,
            delivery_zone_name='Zone A',
            delivery_zone_area='Barangay Malinis',
            subtotal=Decimal('100.00'),
            total=Decimal('100.00'),
        )

    def test_revision_supersedes_previous_and_preserves_original(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        first = DeliveryQuotation.objects.get(order=self.order, version=1)
        original_created_at = first.created_at
        original_reason = first.adjustment_reason

        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '40.00', 'adjustment_reason': 'Far barangay'},
        )
        self.assertEqual(response.status_code, 302)

        quotations = list(
            DeliveryQuotation.objects.filter(order=self.order).order_by('version')
        )
        self.assertEqual([q.version for q in quotations], [1, 2])
        first, second = quotations
        self.assertEqual(first.status, 'superseded')
        self.assertIsNotNone(first.superseded_at)
        self.assertEqual(first.superseded_by_id, second.pk)
        self.assertEqual(first.quoted_fee, Decimal('25.00'))
        self.assertEqual(first.adjustment_reason, original_reason)
        self.assertEqual(first.created_at, original_created_at)
        self.assertEqual(first.created_by_id, self.cashier.pk)

        self.assertEqual(second.status, 'quoted')
        self.assertEqual(second.quoted_fee, Decimal('40.00'))
        self.assertEqual(second.adjustment_reason, 'Far barangay')

        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('40.00'))
        self.assertEqual(self.order.delivery_fee, Decimal('0'))
        self.assertEqual(self.order.status, 'awaiting_payment')
        self.assertFalse(self.order.is_paid)
        self.assertEqual(self.order.total, Decimal('100.00'))

    def test_completed_and_cancelled_orders_cannot_receive_quotations(self):
        for status in ('completed', 'cancelled'):
            with self.subTest(status=status):
                order = _order(
                    status=status,
                    delivery_zone=self.zone,
                    delivery_zone_name='Zone A',
                )
                response = self.client.post(
                    _submit_url(order),
                    {'quoted_fee': '25.00', 'adjustment_reason': 'Reason'},
                )
                self.assertEqual(response.status_code, 302)
                self.assertFalse(
                    DeliveryQuotation.objects.filter(order=order).exists()
                )

    def test_completed_order_history_remains_viewable_and_form_disabled(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.order.status = 'completed'
        self.order.save(update_fields=['status'])

        detail_url = reverse('orders:order_detail', args=[self.order.pk])
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Quotation History')
        self.assertContains(response, '25.00')
        self.assertNotContains(
            response,
            f'action="{_submit_url(self.order)}"',
        )
        self.assertContains(
            response, 'new quotations and revisions are disabled',
        )

    def test_completed_order_cannot_receive_revision(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.order.status = 'completed'
        self.order.save(update_fields=['status'])

        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '40.00', 'adjustment_reason': 'Try revision'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            DeliveryQuotation.objects.filter(order=self.order).count(), 1,
        )

    def test_cancelled_order_cannot_receive_new_quotation(self):
        order = _order(
            status='cancelled',
            delivery_zone=self.zone,
            delivery_zone_name='Zone A',
        )
        response = self.client.post(
            _submit_url(order),
            {'quoted_fee': '25.00', 'adjustment_reason': 'Reason'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DeliveryQuotation.objects.filter(order=order).exists())

    def test_cancelled_order_cannot_receive_revision(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.order.status = 'cancelled'
        self.order.save(update_fields=['status'])

        response = self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '40.00', 'adjustment_reason': 'Try revision'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            DeliveryQuotation.objects.filter(order=self.order).count(), 1,
        )
        quotation = DeliveryQuotation.objects.get(order=self.order)
        self.assertEqual(quotation.status, 'quoted')
        self.assertEqual(quotation.quoted_fee, Decimal('25.00'))

    def test_cancelled_order_history_remains_visible_and_form_unavailable(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        self.order.status = 'cancelled'
        self.order.save(update_fields=['status'])

        response = self.client.get(
            reverse('orders:order_detail', args=[self.order.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Quotation History')
        self.assertContains(response, '25.00')
        self.assertNotContains(
            response,
            f'action="{_submit_url(self.order)}"',
        )
        self.assertContains(
            response, 'new quotations and revisions are disabled',
        )


class DeliveryQuotationAuditTests(TestCase):

    def setUp(self):
        self.admin = _user('quote_audit_admin', 'admin')
        self.client.force_login(self.admin)
        self.zone = _zone(name='Zone A', fee='25.00')
        self.order = _order(
            delivery_zone=self.zone,
            delivery_zone_name='Zone A',
            delivery_zone_area='Barangay Malinis',
        )

    def test_create_and_revision_audit_events_are_recorded(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        create_log = AuditLog.objects.get(
            action='delivery_quotation.create',
        )
        self.assertEqual(create_log.object_type, 'deliveryquotation')
        self.assertEqual(create_log.user_id, self.admin.pk)
        self.assertIn('version=1', create_log.detail)
        self.assertIn('quoted_fee=25.00', create_log.detail)
        self.assertIn('order_number=', create_log.detail)

        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '35.00', 'adjustment_reason': 'Revised fee'},
        )
        revise_log = AuditLog.objects.get(
            action='delivery_quotation.revise',
        )
        self.assertEqual(revise_log.user_id, self.admin.pk)
        self.assertIn('version=2', revise_log.detail)
        self.assertIn('quoted_fee=35.00', revise_log.detail)
        self.assertIn('reason=Revised fee', revise_log.detail)

    def test_create_rolls_back_when_audit_logging_fails(self):
        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=RuntimeError('audit boom'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    _submit_url(self.order),
                    {'quoted_fee': '25.00', 'adjustment_reason': ''},
                )
        self.assertEqual(DeliveryQuotation.objects.count(), 0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('0'))

    def test_revision_rolls_back_when_audit_logging_fails(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        first = DeliveryQuotation.objects.get(order=self.order, version=1)

        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=RuntimeError('audit boom'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    _submit_url(self.order),
                    {'quoted_fee': '35.00', 'adjustment_reason': 'Revised'},
                )

        self.assertEqual(DeliveryQuotation.objects.count(), 1)
        first.refresh_from_db()
        self.assertEqual(first.status, 'quoted')
        self.assertIsNone(first.superseded_at)
        self.assertIsNone(first.superseded_by_id)
        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('25.00'))

    @_require_sqlite
    def test_simulated_sqlite_lock_error_returns_friendly_response_and_rolls_back(self):
        # Simulated exception test, not a real concurrent transaction test.
        # Raise on revision after supersede/new/create writes so rollback of
        # the entire transaction is verified.
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        first = DeliveryQuotation.objects.get(order=self.order, version=1)

        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=OperationalError('database is locked'),
        ):
            response = self.client.post(
                _submit_url(self.order),
                {'quoted_fee': '35.00', 'adjustment_reason': 'Revised'},
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response,
            reverse('orders:order_detail', args=[self.order.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(DeliveryQuotation.objects.count(), 1)
        first.refresh_from_db()
        self.assertEqual(first.status, 'quoted')
        self.assertIsNone(first.superseded_at)
        self.assertIsNone(first.superseded_by_id)
        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('25.00'))

        # The redirected order detail page shows the friendly retry message.
        response = self.client.get(
            reverse('orders:order_detail', args=[self.order.pk]),
        )
        self.assertContains(response, 'database was busy')

    def test_simulated_integrity_error_returns_friendly_conflict_response(self):
        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=IntegrityError('simulated conflict'),
        ):
            response = self.client.post(
                _submit_url(self.order),
                {'quoted_fee': '25.00', 'adjustment_reason': ''},
                follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'conflicting database change')
        self.assertNotContains(response, 'another quotation was created')
        self.assertEqual(DeliveryQuotation.objects.count(), 0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.quoted_delivery_fee, Decimal('0'))

    def test_unrelated_operational_error_is_not_suppressed(self):
        with mock.patch(
            'apps.orders.views.log_action',
            side_effect=OperationalError('disk I/O error'),
        ):
            with self.assertRaises(OperationalError):
                self.client.post(
                    _submit_url(self.order),
                    {'quoted_fee': '25.00', 'adjustment_reason': ''},
                )
        self.assertEqual(DeliveryQuotation.objects.count(), 0)


class DeliveryQuotationIntegrityTests(TestCase):

    def setUp(self):
        self.cashier = _user('quote_integrity_cashier', 'cashier')
        self.client.force_login(self.cashier)
        self.order = _order()

    def test_unique_order_version_constraint_blocks_duplicates(self):
        DeliveryQuotation.objects.create(
            order=self.order, version=1, quoted_fee=Decimal('20.00'),
            adjustment_reason='First',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryQuotation.objects.create(
                    order=self.order, version=1, quoted_fee=Decimal('25.00'),
                    adjustment_reason='Duplicate',
                )

    def test_database_rejects_negative_quoted_fee(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryQuotation.objects.create(
                    order=self.order, version=1, quoted_fee=Decimal('-1.00'),
                    adjustment_reason='Invalid',
                )

    def test_sequential_quotes_increment_version_without_duplicates(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '20.00', 'adjustment_reason': 'First'},
        )
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': 'Second'},
        )
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '30.00', 'adjustment_reason': 'Third'},
        )
        versions = list(
            DeliveryQuotation.objects.filter(order=self.order)
            .order_by('version')
            .values_list('version', flat=True)
        )
        self.assertEqual(versions, [1, 2, 3])
        self.assertEqual(
            DeliveryQuotation.objects.filter(
                order=self.order, status='quoted',
            ).count(),
            1,
        )

    def test_order_cannot_be_hard_deleted_while_quotations_exist(self):
        DeliveryQuotation.objects.create(
            order=self.order, version=1, quoted_fee=Decimal('20.00'),
            adjustment_reason='First',
        )
        from django.db.models.deletion import ProtectedError
        with self.assertRaises(ProtectedError):
            self.order.delete()

    def test_conditional_unique_constraint_rejects_second_current_quotation(self):
        DeliveryQuotation.objects.create(
            order=self.order, version=1, quoted_fee=Decimal('20.00'),
            adjustment_reason='First', status='quoted',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryQuotation.objects.create(
                    order=self.order, version=2, quoted_fee=Decimal('25.00'),
                    adjustment_reason='Second', status='quoted',
                )

    def test_multiple_superseded_quotations_are_permitted(self):
        DeliveryQuotation.objects.create(
            order=self.order, version=1, quoted_fee=Decimal('20.00'),
            adjustment_reason='First', status='superseded',
        )
        DeliveryQuotation.objects.create(
            order=self.order, version=2, quoted_fee=Decimal('25.00'),
            adjustment_reason='Second', status='superseded',
        )
        DeliveryQuotation.objects.create(
            order=self.order, version=3, quoted_fee=Decimal('30.00'),
            adjustment_reason='Current', status='quoted',
        )
        self.assertEqual(DeliveryQuotation.objects.filter(
            order=self.order, status='superseded',
        ).count(), 2)
        self.assertEqual(DeliveryQuotation.objects.filter(
            order=self.order, status='quoted',
        ).count(), 1)


class DeliveryQuotationListPageTests(TestCase):

    def setUp(self):
        self.cashier = _user('quote_list_cashier', 'cashier')
        self.client.force_login(self.cashier)
        self.zone = _zone(name='Zone A', fee='25.00')
        self.order = _order(
            delivery_zone=self.zone,
            delivery_zone_name='Zone A',
            delivery_zone_area='Barangay Malinis',
        )

    def test_list_shows_order_details_zone_and_link(self):
        response = self.client.get(reverse('orders:delivery_quotation_list'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(self.order.order_number, content)
        self.assertIn('Delivery Customer', content)
        self.assertIn('09171234567', content)
        self.assertIn('123 Mabini Street', content)
        self.assertIn('Barangay Malinis', content)
        self.assertIn('Blue gate', content)
        self.assertIn('Zone A', content)
        self.assertIn(
            reverse('orders:order_detail', args=[self.order.pk]), content,
        )

    def test_list_shows_no_zone_message_when_no_zone_assigned(self):
        _order(customer_name='No Zone Customer')
        response = self.client.get(reverse('orders:delivery_quotation_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No delivery zone assigned')

    def test_list_shows_current_quotation_status_fee_version_and_date(self):
        self.client.post(
            _submit_url(self.order),
            {'quoted_fee': '25.00', 'adjustment_reason': ''},
        )
        response = self.client.get(reverse('orders:delivery_quotation_list'))
        content = response.content.decode()
        self.assertIn('Quoted', content)
        self.assertIn('25.00', content)
        self.assertIn('v1', content)

    def test_delivery_quotation_list_excludes_non_delivery_orders(self):
        delivery_order = _order(customer_name='Delivery Listed')
        non_delivery = _order(
            customer_name='Dine In Hidden', order_type='dine_in',
        )
        response = self.client.get(reverse('orders:delivery_quotation_list'))
        content = response.content.decode()
        self.assertIn(delivery_order.order_number, content)
        self.assertNotIn(non_delivery.order_number, content)
