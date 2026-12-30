"""
Finance module tests — Kape De Manubag (redesigned accounting).

Covers:
  - Model formulas: Opening COH, Total Sales, Physical Cash Available,
    Cash Remitted to Owner
  - NULL means unverified; 0 means verified zero
  - Index view, print view, API, history view basics
  - Form validation (future date, negative values, empty coercion)
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.finance.views import _annotate_history_qs
from apps.orders.models import Order

User = get_user_model()

TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def make_user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='testpass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


def make_order(date, payment_method='cash', status='completed',
               is_paid=True, total=Decimal('100.00')):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    order = Order.objects.create(
        customer_name='Test',
        payment_method=payment_method,
        status=status,
        is_paid=is_paid,
        total=total,
        subtotal=total,
    )
    Order.objects.filter(pk=order.pk).update(created_at=dt)
    order.refresh_from_db()
    return order


def make_finance(date, previous_retained_coins=Decimal('0.00'),
                 additional_starting_cash=Decimal('0.00'),
                 expenses=Decimal('0.00'), cash_advance=Decimal('0.00'),
                 floating_cash=Decimal('0.00'), retained_coins=Decimal('0.00'),
                 **kwargs):
    return DailyFinance.objects.create(
        date=date,
        previous_retained_coins=previous_retained_coins,
        additional_starting_cash=additional_starting_cash,
        expenses=expenses,
        cash_advance=cash_advance,
        floating_cash=floating_cash,
        retained_coins=retained_coins,
        **kwargs
    )


class DailyFinanceModelTest(TestCase):

    def test_normal_sales_day(self):
        make_order(TODAY, payment_method='cash', total=Decimal('350.00'))
        make_order(TODAY, payment_method='cash', total=Decimal('150.00'))
        rec = make_finance(
            TODAY,
            previous_retained_coins=Decimal('1000.00'),
            additional_starting_cash=Decimal('0.00'),
            expenses=Decimal('200.00'),
            cash_advance=Decimal('0.00'),
            floating_cash=Decimal('100.00'),
            retained_coins=Decimal('50.00'),
        )
        self.assertEqual(rec.cash_sales, Decimal('500.00'))
        self.assertEqual(rec.gcash_sales, Decimal('0.00'))
        self.assertEqual(rec.total_sales, Decimal('500.00'))
        self.assertEqual(rec.opening_coh, Decimal('1000.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('1500.00'))
        self.assertEqual(rec.total_deductions, Decimal('350.00'))
        # 1000 + 500 - 200 - 0 - 100 - 50 - 0 = 1150
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('1150.00'))

    def test_no_sales_day(self):
        rec = make_finance(
            TODAY,
            previous_retained_coins=Decimal('500.00'),
            expenses=Decimal('100.00'),
        )
        self.assertEqual(rec.cash_sales, Decimal('0.00'))
        self.assertEqual(rec.opening_coh, Decimal('500.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('500.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('400.00'))

    def test_additional_starting_cash_under_opening_and_remittance(self):
        make_order(TODAY, payment_method='cash', total=Decimal('300.00'))
        rec = make_finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            additional_starting_cash=Decimal('200.00'),
            expenses=Decimal('50.00'),
            retained_coins=Decimal('100.00'),
        )
        self.assertEqual(rec.opening_coh, Decimal('300.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('600.00'))
        # 300 + 300 - 50 - 100 - 200 = 250
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('250.00'))

    def test_null_inputs_make_figures_pending(self):
        rec = DailyFinance.objects.create(
            date=TODAY, previous_retained_coins=None,
            additional_starting_cash=None, expenses=None,
            cash_advance=None, floating_cash=None, retained_coins=None,
            is_auto_generated=True,
        )
        self.assertFalse(rec.inputs_verified)
        self.assertIsNone(rec.opening_coh)
        self.assertIsNone(rec.physical_cash_available)
        self.assertIsNone(rec.total_deductions)
        self.assertIsNone(rec.cash_remitted_to_owner)
        # Sales are still known from Order data.
        self.assertEqual(rec.total_sales, Decimal('0.00'))
        self.assertEqual(str(rec), f"Finance {TODAY}")

    def test_verified_zero_is_not_null(self):
        rec = make_finance(TODAY, previous_retained_coins=Decimal('0.00'))
        self.assertTrue(rec.inputs_verified)
        self.assertEqual(rec.opening_coh, Decimal('0.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('0.00'))


class FinanceViewTest(TestCase):

    def setUp(self):
        self.user = make_user()
        self.client = Client()
        establish_otp_proof(self.client, self.user)

    def _post(self, **overrides):
        data = {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '100.00',
            'additional_starting_cash': '0.00',
            'expenses': '20.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '30.00',
        }
        data.update(overrides)
        return self.client.post(reverse('finance:index'), data)

    def test_index_get_ok(self):
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Opening COH')
        self.assertContains(resp, 'Cash Remitted to Owner')

    def test_post_creates_verified_record(self):
        make_order(TODAY, payment_method='cash', total=Decimal('200.00'))
        resp = self._post()
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.previous_retained_coins, Decimal('100.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('250.00'))
        self.assertEqual(rec.prepared_by, self.user)
        self.assertFalse(rec.is_auto_generated)

    def test_post_update_keeps_snapshot(self):
        rec = make_finance(TODAY, previous_retained_coins=Decimal('100.00'))
        self._post(expenses='40.00')
        rec.refresh_from_db()
        self.assertEqual(rec.expenses, Decimal('40.00'))
        self.assertEqual(rec.previous_retained_coins, Decimal('100.00'))

    def test_future_date_rejected(self):
        future = TODAY + datetime.timedelta(days=1)
        resp = self._post(date=future.isoformat())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyFinance.objects.filter(date=future).exists())
        self.assertContains(resp, 'future dates')

    def test_negative_value_rejected(self):
        resp = self._post(expenses='-5.00')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyFinance.objects.filter(date=TODAY).exists())
        self.assertContains(resp, 'cannot be negative')

    def test_empty_manual_fields_become_verified_zero(self):
        resp = self._post(
            additional_starting_cash='', expenses='', cash_advance='',
            floating_cash='', retained_coins='',
        )
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.additional_starting_cash, Decimal('0.00'))
        self.assertEqual(rec.expenses, Decimal('0.00'))
        self.assertEqual(rec.retained_coins, Decimal('0.00'))
        self.assertTrue(rec.inputs_verified)


class FinancePrintViewTest(TestCase):

    def setUp(self):
        self.user = make_user()
        self.client = Client()
        establish_otp_proof(self.client, self.user)

    def test_print_view_shows_new_figures(self):
        make_order(TODAY, payment_method='cash', total=Decimal('400.00'))
        rec = make_finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            expenses=Decimal('50.00'),
            retained_coins=Decimal('50.00'),
        )
        resp = self.client.get(reverse('finance:print', args=[rec.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'CASH REMITTED TO OWNER')
        self.assertContains(resp, 'Previous Retained Coins')
        self.assertContains(resp, '₱400.00')

    def test_print_view_unverified_shows_pending(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        resp = self.client.get(reverse('finance:print', args=[rec.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'UNVERIFIED')
        self.assertContains(resp, 'Pending verification')


class FinanceApiTest(TestCase):

    def setUp(self):
        self.user = make_user()
        self.client = Client()
        establish_otp_proof(self.client, self.user)

    def test_api_returns_cash_and_gcash_as_strings(self):
        make_order(TODAY, payment_method='cash', total=Decimal('123.10'))
        make_order(TODAY, payment_method='gcash', total=Decimal('50.00'))
        resp = self.client.get(
            reverse('finance:api_cash_sales'), {'date': TODAY.isoformat()}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['cash_sales'], '123.10')
        self.assertEqual(data['gcash_sales'], '50.00')
        self.assertEqual(data['cash_order_count'], 1)
        self.assertEqual(data['gcash_order_count'], 1)

    def test_api_invalid_date(self):
        resp = self.client.get(reverse('finance:api_cash_sales'), {'date': 'bad'})
        self.assertEqual(resp.status_code, 400)

    def test_api_missing_date_returns_400(self):
        resp = self.client.get(reverse('finance:api_cash_sales'))
        self.assertEqual(resp.status_code, 400)


class FinanceHistoryFilterTests(TestCase):

    def setUp(self):
        self.user = make_user()
        self.client = Client()
        establish_otp_proof(self.client, self.user)

    def test_history_filters_by_month_and_search(self):
        make_finance(TODAY, previous_retained_coins=Decimal('10.00'))
        make_finance(YESTERDAY, previous_retained_coins=Decimal('5.00'))
        resp = self.client.get(
            reverse('finance:history'), {'q': TODAY.isoformat()}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['records']), 1)
        resp2 = self.client.get(
            reverse('finance:history'), {'month': TODAY.strftime('%Y-%m')}
        )
        self.assertEqual(resp2.status_code, 200)

    def test_annotation_matches_model_properties(self):
        make_order(TODAY, payment_method='cash', total=Decimal('200.00'))
        make_finance(
            TODAY,
            previous_retained_coins=Decimal('50.00'),
            additional_starting_cash=Decimal('25.00'),
            expenses=Decimal('10.00'),
            retained_coins=Decimal('15.00'),
        )
        rec = _annotate_history_qs(DailyFinance.objects.all()).get(date=TODAY)
        self.assertEqual(rec.annotated_cash_remitted, rec.cash_remitted_to_owner)
        self.assertEqual(rec.annotated_opening_coh, rec.opening_coh)
        self.assertEqual(rec.annotated_physical_cash, rec.physical_cash_available)
        self.assertEqual(rec.annotated_total_sales, rec.total_sales)

    def test_annotated_unverified_is_none(self):
        DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        rec = _annotate_history_qs(DailyFinance.objects.all()).get(date=TODAY)
        self.assertIsNone(rec.annotated_cash_remitted)
        self.assertIsNone(rec.annotated_opening_coh)
