"""Timezone and day-boundary tests for Finance sales."""

import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.finance.models import DailyFinance
from apps.finance.views import _get_cash_sales_for_date, _get_gcash_sales_for_date
from apps.orders.models import Order

TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def _order_at(local_date, hour, minute, total=Decimal('100.00'),
              payment_method='cash'):
    dt = timezone.make_aware(
        datetime.datetime.combine(local_date, datetime.time(hour, minute))
    )
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status='completed', is_paid=True, total=total, subtotal=total,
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


class DayBoundaryTest(TestCase):

    def test_start_and_end_of_local_day_included(self):
        _order_at(TODAY, 0, 0, Decimal('10.00'))
        _order_at(TODAY, 23, 59, Decimal('20.00'))
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('30.00'), 2))

    def test_previous_day_end_excluded(self):
        _order_at(YESTERDAY, 23, 59, Decimal('15.00'))
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('0.00'), 0))
        self.assertEqual(_get_cash_sales_for_date(YESTERDAY),
                         (Decimal('15.00'), 1))

    def test_today_start_excluded_from_yesterday(self):
        _order_at(TODAY, 0, 0, Decimal('5.00'))
        self.assertEqual(_get_cash_sales_for_date(YESTERDAY), (Decimal('0.00'), 0))

    def test_model_uses_local_date(self):
        _order_at(TODAY, 0, 1, Decimal('25.00'))
        _order_at(TODAY, 23, 59, Decimal('25.00'))
        rec = _finance(TODAY)
        self.assertEqual(rec.cash_sales, Decimal('50.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('50.00'))

    def test_gcash_boundary_matches_cash(self):
        _order_at(TODAY, 23, 59, Decimal('99.00'), payment_method='gcash')
        self.assertEqual(_get_gcash_sales_for_date(TODAY),
                         (Decimal('99.00'), 1))
        self.assertEqual(_get_cash_sales_for_date(TODAY), (Decimal('0.00'), 0))

    def test_localdate_is_used_for_finance_dates(self):
        self.assertEqual(timezone.localdate(), TODAY)
        rec = _finance(TODAY)
        self.assertEqual(rec.date, TODAY)
        self.assertEqual(rec.opening_coh, Decimal('0.00'))

    def test_pht_midnight_boundaries_in_utc(self):
        from zoneinfo import ZoneInfo
        pht = ZoneInfo('Asia/Manila')
        late = datetime.datetime.combine(
            YESTERDAY, datetime.time(23, 59), tzinfo=pht
        ).astimezone(datetime.timezone.utc)
        early = datetime.datetime.combine(
            TODAY, datetime.time(0, 30), tzinfo=pht
        ).astimezone(datetime.timezone.utc)
        # Both UTC instants fall on the previous UTC calendar date.
        self.assertEqual(late.astimezone(datetime.timezone.utc).date(), YESTERDAY)
        self.assertNotEqual(early.date(), TODAY)
        for dt, total in ((late, Decimal('15.00')), (early, Decimal('25.00'))):
            o = Order.objects.create(
                customer_name='Test', payment_method='cash', status='completed',
                is_paid=True, total=total, subtotal=total,
            )
            Order.objects.filter(pk=o.pk).update(created_at=dt)
        self.assertEqual(_get_cash_sales_for_date(YESTERDAY),
                         (Decimal('15.00'), 1))
        self.assertEqual(_get_cash_sales_for_date(TODAY),
                         (Decimal('25.00'), 1))
