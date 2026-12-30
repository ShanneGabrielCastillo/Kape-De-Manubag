"""Expense entry and calculation tests."""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.orders.models import Order

User = get_user_model()
TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def _user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


def _order(date, total=Decimal('500.00')):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method='cash', status='completed',
        is_paid=True, total=total, subtotal=total,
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


class NormalExpenseTest(TestCase):

    def test_expense_deducted(self):
        _order(TODAY, total=Decimal('500.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('100.00'),
                       expenses=Decimal('75.50'))
        self.assertEqual(rec.total_deductions, Decimal('75.50'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('524.50'))

    def test_large_expense_can_make_remitted_negative(self):
        rec = _finance(TODAY, previous_retained_coins=Decimal('10.00'),
                       expenses=Decimal('100.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('-90.00'))


class ZeroExpenseTest(TestCase):

    def test_zero_expense_is_verified(self):
        rec = _finance(TODAY, previous_retained_coins=Decimal('0.00'),
                       expenses=Decimal('0.00'))
        self.assertTrue(rec.inputs_verified)
        self.assertEqual(rec.total_deductions, Decimal('0.00'))


class ExpenseViewTest(TestCase):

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

    def test_negative_expense_rejected(self):
        resp = self._post(expenses='-10.00')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'cannot be negative')

    def test_expense_notes_saved(self):
        resp = self._post(expenses='25.00', expenses_notes='Ice delivery')
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.expenses, Decimal('25.00'))
        self.assertEqual(rec.expenses_notes, 'Ice delivery')

    def test_edit_expense(self):
        _finance(TODAY, expenses=Decimal('10.00'))
        self._post(expenses='35.00')
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.expenses, Decimal('35.00'))

    def test_expense_isolated_by_date(self):
        _finance(YESTERDAY, expenses=Decimal('99.00'))
        self._post(expenses='10.00')
        self.assertEqual(DailyFinance.objects.get(date=YESTERDAY).expenses,
                         Decimal('99.00'))
        self.assertEqual(DailyFinance.objects.get(date=TODAY).expenses,
                         Decimal('10.00'))

    def test_delete_guard_on_expense_record(self):
        from django.core.exceptions import ValidationError
        rec = _finance(TODAY, expenses=Decimal('10.00'))
        with self.assertRaises(ValidationError):
            rec.delete()
