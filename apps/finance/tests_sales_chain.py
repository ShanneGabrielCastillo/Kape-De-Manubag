"""Sales-filter chain tests: Finance sales match Order filters and Reports."""

import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.finance.models import DailyFinance
from apps.finance.views import _get_cash_sales_for_date, _get_gcash_sales_for_date
from apps.orders.models import Order

TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def _order(date, total=Decimal('100.00'), payment_method='cash',
           status='completed', is_paid=True, hour=12):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(hour, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status=status, is_paid=is_paid, total=total, subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    return o


def _finance(date):
    return DailyFinance.objects.create(
        date=date, previous_retained_coins=Decimal('0.00'),
        additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
        cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
        retained_coins=Decimal('0.00'),
    )


class OrderFilterChainTest(TestCase):

    def test_cash_and_gcash_are_independent(self):
        _order(TODAY, Decimal('100.00'), payment_method='cash')
        _order(TODAY, Decimal('250.00'), payment_method='gcash')
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('100.00'), 1))
        self.assertEqual(_get_gcash_sales_for_date(TODAY), (Decimal('250.00'), 1))
        rec = _finance(TODAY)
        self.assertEqual(rec.cash_sales, Decimal('100.00'))
        self.assertEqual(rec.gcash_sales, Decimal('250.00'))
        self.assertEqual(rec.total_sales, Decimal('350.00'))

    def test_only_completed_and_paid_orders_count(self):
        _order(TODAY, Decimal('10.00'), status='cancelled')
        _order(TODAY, Decimal('20.00'), status='preparing')
        _order(TODAY, Decimal('30.00'), status='completed', is_paid=False)
        _order(TODAY, Decimal('40.00'), status='completed', is_paid=True)
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('40.00'), 1))

    def test_date_isolation(self):
        _order(YESTERDAY, Decimal('70.00'))
        _order(TODAY, Decimal('30.00'))
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('30.00'), 1))
        self.assertEqual(_get_cash_sales_for_date(YESTERDAY), (Decimal('70.00'), 1))

    def test_no_double_counting_cash_and_gcash(self):
        _order(TODAY, Decimal('40.00'), payment_method='cash')
        _order(TODAY, Decimal('60.00'), payment_method='gcash')
        rec = _finance(TODAY)
        self.assertEqual(rec.total_sales, Decimal('100.00'))
        self.assertEqual(rec.cash_sales + rec.gcash_sales, rec.total_sales)
        # GCash is not in physical cash or remittance.
        self.assertEqual(rec.physical_cash_available, Decimal('40.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('40.00'))
