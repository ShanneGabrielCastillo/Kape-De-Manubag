"""Finance query count and annotation consistency tests."""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.finance.views import _annotate_history_qs, _get_cash_sales_for_date
from apps.orders.models import Order

User = get_user_model()
TODAY = timezone.localdate()


def _order(date, total, payment_method='cash'):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status='completed', is_paid=True, total=total, subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    return o


def _finance(date, **kwargs):
    defaults = dict(
        previous_retained_coins=Decimal('0.00'),
        additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
        cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
        retained_coins=Decimal('0.00'),
    )
    defaults.update(kwargs)
    return DailyFinance.objects.create(date=date, **defaults)


class CashSalesQueryTest(TestCase):

    def test_cash_sales_single_helper_returns_sum_and_count(self):
        _order(TODAY, Decimal('100.00'))
        _order(TODAY, Decimal('50.00'))
        with CaptureQueriesContext(connection) as ctx:
            total, count = _get_cash_sales_for_date(TODAY)
        self.assertEqual(total, Decimal('150.00'))
        self.assertEqual(count, 2)
        self.assertEqual(len(ctx), 1)


class HistoryQueryTest(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='cashier', password='pass123', email='cashier@example.com')
        self.user.role = 'cashier'
        self.user.save()
        self.client = Client()
        establish_otp_proof(self.client, self.user)

    def test_history_annotation_values_match(self):
        for i in range(3):
            d = TODAY - datetime.timedelta(days=i)
            _order(d, Decimal('100.00'))
            _finance(d, previous_retained_coins=Decimal('10.00'),
                     expenses=Decimal('5.00'))
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse('finance:history'))
        self.assertEqual(resp.status_code, 200)
        # Bounded query count (session/auth + records + count/pagination).
        self.assertLess(len(ctx), 20)
        rec = _annotate_history_qs(DailyFinance.objects.all()).get(date=TODAY)
        self.assertEqual(rec.annotated_cash_remitted, Decimal('105.00'))

    def test_index_query_count_is_bounded(self):
        _finance(TODAY)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertLess(len(ctx), 30)

    def test_print_query_count_is_bounded_and_stable(self):
        rec = _finance(TODAY, previous_retained_coins=Decimal('10.00'))
        _order(TODAY, Decimal('100.00'))
        url = reverse('finance:print', args=[rec.pk])
        self.client.get(url)  # warm up session state
        with CaptureQueriesContext(connection) as ctx_base:
            resp1 = self.client.get(url)
        self.assertEqual(resp1.status_code, 200)
        for _ in range(50):
            _order(TODAY, Decimal('50.00'))
        with CaptureQueriesContext(connection) as ctx_many:
            resp2 = self.client.get(url)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(len(ctx_base), len(ctx_many))
        self.assertLessEqual(len(ctx_many), 20)

    def test_index_query_count_is_stable_with_many_orders(self):
        _finance(TODAY - datetime.timedelta(days=1))
        url = reverse('finance:index')
        self.client.get(url)  # warm up session state
        with CaptureQueriesContext(connection) as ctx_base:
            resp1 = self.client.get(url)
        self.assertEqual(resp1.status_code, 200)
        for _ in range(40):
            _order(TODAY, Decimal('25.00'))
        with CaptureQueriesContext(connection) as ctx_many:
            resp2 = self.client.get(url)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(len(ctx_base), len(ctx_many))
        self.assertLessEqual(len(ctx_many), 30)

    def test_api_query_count_is_bounded_and_stable(self):
        _order(TODAY, Decimal('100.00'))
        url = reverse('finance:api_cash_sales') + f'?date={TODAY.isoformat()}'
        self.client.get(url)  # warm up session state
        with CaptureQueriesContext(connection) as ctx_base:
            resp1 = self.client.get(url)
        self.assertEqual(resp1.status_code, 200)
        for _ in range(40):
            _order(TODAY, Decimal('10.00'), payment_method='gcash')
        with CaptureQueriesContext(connection) as ctx_many:
            resp2 = self.client.get(url)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()['cash_sales'], '100.00')
        self.assertEqual(resp2.json()['gcash_sales'], '400.00')
        self.assertEqual(len(ctx_base), len(ctx_many))
        self.assertLessEqual(len(ctx_many), 20)
