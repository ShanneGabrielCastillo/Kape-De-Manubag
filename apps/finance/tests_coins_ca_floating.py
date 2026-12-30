"""
Deduction tests: Expenses, Cash Advance, Floating Cash, Retained Coins.

Covers:
  - Every deduction reduces Cash Remitted to Owner exactly once
  - Retained Coins is deducted today and carried once to tomorrow's opening
  - Floating Cash does not carry forward
  - Zero values, negative rejection, empty coercion
  - SQL annotations match model properties
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.finance.views import _annotate_history_qs
from apps.orders.models import Order

User = get_user_model()

TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def _user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


def _order(date, total=Decimal('500.00'), payment_method='cash'):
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
        additional_starting_cash=Decimal('0.00'),
        expenses=Decimal('0.00'),
        cash_advance=Decimal('0.00'),
        floating_cash=Decimal('0.00'),
        retained_coins=Decimal('0.00'),
    )
    defaults.update(kwargs)
    return DailyFinance.objects.create(date=date, **defaults)


class NormalValuesTest(TestCase):

    def test_all_deductions(self):
        _order(TODAY, total=Decimal('1000.00'))
        rec = _finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            additional_starting_cash=Decimal('50.00'),
            expenses=Decimal('100.00'),
            cash_advance=Decimal('200.00'),
            floating_cash=Decimal('300.00'),
            retained_coins=Decimal('150.00'),
        )
        self.assertEqual(rec.total_deductions, Decimal('750.00'))
        # 150 + 1000 - 100 - 200 - 300 - 150 - 50 = 350
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('350.00'))

    def test_floating_cash_does_not_carry_forward(self):
        _finance(TODAY, floating_cash=Decimal('100.00'),
                 retained_coins=Decimal('20.00'))
        tomorrow = TODAY + datetime.timedelta(days=1)
        rec2 = _finance(tomorrow, previous_retained_coins=Decimal('20.00'))
        self.assertEqual(rec2.opening_coh, Decimal('20.00'))


class ZeroValuesTest(TestCase):

    def test_zero_deductions(self):
        _order(TODAY, total=Decimal('200.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        self.assertEqual(rec.total_deductions, Decimal('0.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('250.00'))


class RetainedCoinsCarryTest(TestCase):

    def test_retained_coins_is_single_deduction_and_carry(self):
        rec = _finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            retained_coins=Decimal('30.00'),
        )
        self.assertEqual(rec.total_deductions, Decimal('30.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('70.00'))
        tomorrow = TODAY + datetime.timedelta(days=1)
        rec2 = _finance(
            tomorrow,
            previous_retained_coins=rec.retained_coins,
            additional_starting_cash=Decimal('15.00'),
        )
        self.assertEqual(rec2.opening_coh, Decimal('45.00'))


class NegativeValuesTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def _post(self, **overrides):
        data = {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '0.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        }
        data.update(overrides)
        return self.client.post(reverse('finance:index'), data)

    def test_each_deduction_rejects_negative(self):
        for field in ('expenses', 'cash_advance', 'floating_cash',
                      'retained_coins', 'additional_starting_cash',
                      'previous_retained_coins'):
            resp = self._post(**{field: '-1.00'})
            self.assertEqual(resp.status_code, 200, field)
            self.assertContains(resp, 'cannot be negative')

    def test_empty_fields_become_zero(self):
        resp = self._post(
            expenses='', cash_advance='', floating_cash='', retained_coins='',
            additional_starting_cash='',
        )
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.expenses, Decimal('0.00'))
        self.assertEqual(rec.cash_advance, Decimal('0.00'))
        self.assertEqual(rec.floating_cash, Decimal('0.00'))
        self.assertEqual(rec.retained_coins, Decimal('0.00'))
        self.assertTrue(rec.inputs_verified)


class AnnotationTest(TestCase):

    def test_annotation_matches_property(self):
        _order(TODAY, total=Decimal('400.00'))
        _finance(
            TODAY,
            previous_retained_coins=Decimal('100.00'),
            additional_starting_cash=Decimal('50.00'),
            expenses=Decimal('25.00'),
            cash_advance=Decimal('10.00'),
            floating_cash=Decimal('15.00'),
            retained_coins=Decimal('20.00'),
        )
        rec = _annotate_history_qs(DailyFinance.objects.all()).get(date=TODAY)
        self.assertEqual(rec.annotated_cash_remitted, rec.cash_remitted_to_owner)
        self.assertEqual(rec.annotated_total_deductions, rec.total_deductions)
