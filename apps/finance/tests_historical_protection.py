"""Historical protection, delete guards, and order-state exclusion tests."""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.finance.models import DailyFinance, FINANCE_DELETE_ERROR
from apps.orders.models import Order

User = get_user_model()
TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def _user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='pass123')
    u.role = role
    u.save()
    return u


def _order(date, payment_method='cash', status='completed',
           is_paid=True, total=Decimal('100.00')):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status=status, is_paid=is_paid, total=total, subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    return o


class FinanceDeleteProtectionTest(TestCase):

    def test_instance_delete_blocked(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        with self.assertRaises(ValidationError) as ctx:
            rec.delete()
        self.assertIn(FINANCE_DELETE_ERROR, str(ctx.exception))
        self.assertTrue(DailyFinance.objects.filter(pk=rec.pk).exists())

    def test_queryset_delete_blocked(self):
        from django.db import transaction
        DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                DailyFinance.objects.all().delete()
        self.assertTrue(DailyFinance.objects.filter(date=TODAY).exists())

    def test_admin_delete_blocked_message(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        from apps.finance.admin import DailyFinanceAdmin
        from django.contrib import admin
        from django.test import RequestFactory
        model_admin = DailyFinanceAdmin(DailyFinance, admin.site)
        request = RequestFactory().get('/')
        from django.contrib.messages.storage.fallback import FallbackStorage
        request.session = {}
        request._messages = FallbackStorage(request)
        model_admin.delete_model(request, rec)
        self.assertTrue(DailyFinance.objects.filter(pk=rec.pk).exists())

    def test_admin_delete_queryset_blocked_message(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        from apps.finance.admin import DailyFinanceAdmin
        from django.contrib import admin
        from django.test import RequestFactory
        from django.contrib.messages.storage.fallback import FallbackStorage
        model_admin = DailyFinanceAdmin(DailyFinance, admin.site)
        request = RequestFactory().post('/')
        request.session = {}
        request._messages = FallbackStorage(request)
        model_admin.delete_queryset(request, DailyFinance.objects.filter(pk=rec.pk))
        self.assertTrue(DailyFinance.objects.filter(pk=rec.pk).exists())


class CancelledOrderTest(TestCase):

    def test_cancelled_paid_order_excluded_from_sales(self):
        _order(TODAY, payment_method='cash', status='cancelled', is_paid=True)
        _order(TODAY, payment_method='gcash', status='cancelled', is_paid=True)
        _order(TODAY, payment_method='cash', status='completed', is_paid=True,
               total=Decimal('50.00'))
        rec = DailyFinance.objects.create(
            date=TODAY, previous_retained_coins=Decimal('0.00'),
            additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
            cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
            retained_coins=Decimal('0.00'),
        )
        self.assertEqual(rec.cash_sales, Decimal('50.00'))
        self.assertEqual(rec.gcash_sales, Decimal('0.00'))
        self.assertEqual(rec.total_sales, Decimal('50.00'))


class OrderStatusTransitionTest(TestCase):

    def test_only_completed_paid_orders_count(self):
        _order(TODAY, status='awaiting_payment', total=Decimal('10.00'))
        _order(TODAY, status='preparing', total=Decimal('20.00'))
        _order(TODAY, status='ready', total=Decimal('30.00'))
        _order(TODAY, status='completed', is_paid=False, total=Decimal('40.00'))
        _order(TODAY, status='completed', is_paid=True, total=Decimal('50.00'))
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        self.assertEqual(rec.cash_sales, Decimal('50.00'))


class SnapshotPreservationTest(TestCase):

    def test_editing_yesterday_does_not_change_today_snapshot(self):
        DailyFinance.objects.create(
            date=YESTERDAY, previous_retained_coins=Decimal('0.00'),
            additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
            cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
            retained_coins=Decimal('20.00'),
        )
        today = DailyFinance.objects.create(
            date=TODAY, previous_retained_coins=Decimal('20.00'),
            additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
            cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
            retained_coins=Decimal('0.00'),
        )
        yesterday = DailyFinance.objects.get(date=YESTERDAY)
        yesterday.retained_coins = Decimal('99.00')
        yesterday.save()
        today.refresh_from_db()
        self.assertEqual(today.previous_retained_coins, Decimal('20.00'))

    def test_unverified_record_has_no_confirmed_remittance(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        self.assertIsNone(rec.cash_remitted_to_owner)
        self.assertFalse(rec.inputs_verified)
