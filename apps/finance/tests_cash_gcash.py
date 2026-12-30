"""
Cash / GCash handling verification tests — Kape De Manubag.

Proves that:
  - Cash Sales and GCash Sales use the same Order filters as Reports
  - GCash is included in Total Sales but excluded from physical cash and
    Cash Remitted to Owner
  - GCash never needs a manual deduction field (gcash_payments is removed)
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.finance.views import _get_cash_sales_for_date, _get_gcash_sales_for_date
from apps.orders.models import Order

User = get_user_model()

TODAY = timezone.localdate()


def _user(username, role='cashier'):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


def _order(date, payment_method='cash', total=Decimal('100.00'),
           status='completed', is_paid=True):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(10, 0)))
    o = Order.objects.create(
        customer_name='Test',
        payment_method=payment_method,
        status=status,
        is_paid=is_paid,
        total=total,
        subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    o.refresh_from_db()
    return o


def _finance(date, **kwargs):
    defaults = dict(
        previous_retained_coins=Decimal('0.00'),
        additional_starting_cash=Decimal('0.00'),
        expenses=Decimal('0.00'),
        cash_advance=Decimal('0.00'),
        floating_cash=Decimal('0.00'),
        retained_coins=Decimal('0.00'),
    )
    defaults.update(kwargs)
    return DailyFinance.objects.create(date=date, **defaults)


class CashOnlyDayTest(TestCase):

    def test_cash_only(self):
        _order(TODAY, payment_method='cash', total=Decimal('120.00'))
        _order(TODAY, payment_method='cash', total=Decimal('80.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        self.assertEqual(_get_cash_sales_for_date(TODAY)[0], Decimal('200.00'))
        self.assertEqual(_get_gcash_sales_for_date(TODAY)[0], Decimal('0.00'))
        self.assertEqual(rec.cash_sales, Decimal('200.00'))
        self.assertEqual(rec.gcash_sales, Decimal('0.00'))
        self.assertEqual(rec.total_sales, Decimal('200.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('250.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('250.00'))


class GCashOnlyDayTest(TestCase):

    def test_gcash_only_excluded_from_physical_cash(self):
        _order(TODAY, payment_method='gcash', total=Decimal('300.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        self.assertEqual(rec.cash_sales, Decimal('0.00'))
        self.assertEqual(rec.gcash_sales, Decimal('300.00'))
        self.assertEqual(rec.total_sales, Decimal('300.00'))
        self.assertEqual(rec.opening_coh, Decimal('50.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('50.00'))
        # GCash goes to the owner's GCash account, not the cash drawer.
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('50.00'))


class MixedDayTest(TestCase):

    def test_mixed_cash_and_gcash(self):
        _order(TODAY, payment_method='cash', total=Decimal('250.00'))
        _order(TODAY, payment_method='gcash', total=Decimal('175.00'))
        rec = _finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            additional_starting_cash=Decimal('50.00'),
            expenses=Decimal('25.00'),
            cash_advance=Decimal('10.00'),
            floating_cash=Decimal('15.00'),
            retained_coins=Decimal('20.00'),
        )
        self.assertEqual(rec.opening_coh, Decimal('150.00'))
        self.assertEqual(rec.total_sales, Decimal('425.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('400.00'))
        # 150 + 250 - 25 - 10 - 15 - 20 - 50 = 280
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('280.00'))


class NoSalesTest(TestCase):

    def test_no_orders(self):
        rec = _finance(TODAY, previous_retained_coins=Decimal('75.00'))
        self.assertEqual(rec.cash_sales, Decimal('0.00'))
        self.assertEqual(rec.gcash_sales, Decimal('0.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('75.00'))


class FinanceCOHTest(TestCase):

    def setUp(self):
        self.user = _user('cashier')
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_gcash_payments_field_removed(self):
        names = {f.name for f in DailyFinance._meta.get_fields()}
        self.assertNotIn('gcash_payments', names)
        self.assertNotIn('previous_coh', names)
        self.assertNotIn('coins', names)

    def test_index_displays_gcash_note(self):
        _order(TODAY, payment_method='gcash', total=Decimal('99.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "owner's GCash")
        self.assertContains(resp, '₱99.00')

    def test_api_returns_both_totals(self):
        _order(TODAY, payment_method='cash', total=Decimal('10.00'))
        _order(TODAY, payment_method='gcash', total=Decimal('20.00'))
        resp = self.client.get(
            reverse('finance:api_cash_sales'), {'date': TODAY.isoformat()}
        )
        data = resp.json()
        self.assertEqual(data['cash_sales'], '10.00')
        self.assertEqual(data['gcash_sales'], '20.00')
