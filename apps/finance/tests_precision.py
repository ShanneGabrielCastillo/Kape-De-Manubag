"""Decimal precision tests for Finance figures."""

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


def _order(date, total, payment_method='cash'):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status='completed', is_paid=True, total=total, subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    return o


def _finance(**kwargs):
    defaults = dict(
        date=TODAY, previous_retained_coins=Decimal('0.00'),
        additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
        cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
        retained_coins=Decimal('0.00'),
    )
    defaults.update(kwargs)
    return DailyFinance.objects.create(**defaults)


class DecimalCentavoTest(TestCase):

    def test_centavo_totals_are_exact(self):
        _order(TODAY, Decimal('123.10'))
        _order(TODAY, Decimal('76.90'))
        rec = _finance(
            previous_retained_coins=Decimal('10.05'),
            additional_starting_cash=Decimal('5.05'),
            expenses=Decimal('15.15'),
            retained_coins=Decimal('10.10'),
        )
        self.assertEqual(rec.cash_sales, Decimal('200.00'))
        self.assertEqual(rec.opening_coh, Decimal('15.10'))
        self.assertEqual(rec.physical_cash_available, Decimal('215.10'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('184.80'))

    def test_field_types_are_decimal(self):
        rec = _finance(previous_retained_coins=Decimal('1.00'))
        for value in (rec.previous_retained_coins, rec.opening_coh,
                      rec.cash_remitted_to_owner, rec.cash_sales):
            self.assertIsInstance(value, Decimal)

    def test_gcash_precision_excluded_from_remittance(self):
        _order(TODAY, Decimal('333.33'), payment_method='gcash')
        _order(TODAY, Decimal('66.67'), payment_method='cash')
        rec = _finance(previous_retained_coins=Decimal('10.00'))
        self.assertEqual(rec.total_sales, Decimal('400.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('76.67'))

    def test_annotation_precision_matches(self):
        _order(TODAY, Decimal('123.10'))
        rec = _finance(
            previous_retained_coins=Decimal('5.55'),
            additional_starting_cash=Decimal('1.11'),
            expenses=Decimal('2.22'),
            retained_coins=Decimal('3.33'),
        )
        annotated = _annotate_history_qs(DailyFinance.objects.all()).get(pk=rec.pk)
        self.assertEqual(annotated.annotated_cash_remitted,
                         rec.cash_remitted_to_owner)
        self.assertEqual(annotated.annotated_cash_remitted, Decimal('123.10'))

    def test_api_uses_string_values(self):
        _order(TODAY, Decimal('123.10'))
        user = User.objects.create_user(username='cashier', password='pass123', email='cashier@example.com')
        user.role = 'cashier'
        user.save()
        client = Client()
        establish_otp_proof(client, user)
        resp = client.get(reverse('finance:api_cash_sales'),
                          {'date': TODAY.isoformat()})
        self.assertEqual(resp.json()['cash_sales'], '123.10')

    def test_many_tricky_orders_sum_exactly(self):
        amounts = [Decimal('0.10'), Decimal('0.20'), Decimal('0.30'),
                   Decimal('0.40'), Decimal('0.70'), Decimal('0.80'),
                   Decimal('0.90'), Decimal('123.10'), Decimal('99.90')]
        for amount in amounts:
            _order(TODAY, amount, payment_method='cash')
        for amount in amounts:
            _order(TODAY, amount, payment_method='gcash')
        rec = _finance(
            previous_retained_coins=Decimal('10.00'),
            expenses=Decimal('5.55'),
            retained_coins=Decimal('2.22'),
        )
        expected_cash = sum(amounts, Decimal('0.00'))
        self.assertEqual(rec.cash_sales, expected_cash)
        self.assertEqual(rec.gcash_sales, expected_cash)
        self.assertEqual(rec.total_sales, expected_cash * 2)
        self.assertEqual(
            rec.cash_remitted_to_owner,
            Decimal('10.00') + expected_cash - Decimal('5.55') - Decimal('2.22'),
        )
        annotated = _annotate_history_qs(DailyFinance.objects.all()).get(pk=rec.pk)
        self.assertEqual(annotated.annotated_cash_remitted,
                         rec.cash_remitted_to_owner)
