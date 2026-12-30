"""Duplicate-date prevention and update behaviour tests."""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.forms import DailyFinanceForm
from apps.finance.models import DailyFinance

User = get_user_model()
TODAY = timezone.localdate()


def _user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


class UniqueDateTest(TestCase):

    def test_duplicate_date_raises_integrity_error(self):
        DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        with self.assertRaises(IntegrityError):
            DailyFinance.objects.create(date=TODAY, is_auto_generated=True)


class RapidSubmissionTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))
        self.data = {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '10.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        }

    def test_two_posts_same_date_leave_one_record(self):
        self.client.post(reverse('finance:index'), self.data)
        self.client.post(reverse('finance:index'), self.data)
        self.assertEqual(DailyFinance.objects.filter(date=TODAY).count(), 1)

    def test_update_does_not_change_date(self):
        DailyFinance.objects.create(
            date=TODAY, previous_retained_coins=Decimal('10.00'),
            additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
            cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
            retained_coins=Decimal('0.00'),
        )
        other = TODAY - datetime.timedelta(days=1)
        data = dict(self.data, date=other.isoformat(), expenses='5.00')
        self.client.post(reverse('finance:index') + f'?date={TODAY}', data)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.expenses, Decimal('5.00'))
        self.assertFalse(DailyFinance.objects.filter(date=other).exists())


class DateLockRegressionTest(TestCase):

    def test_update_form_has_no_date_field(self):
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        form = DailyFinanceForm(instance=rec)
        self.assertNotIn('date', form.fields)

    def test_create_form_has_date_field(self):
        form = DailyFinanceForm()
        self.assertIn('date', form.fields)


class EditExistingRecordTest(TestCase):

    def test_edit_preserves_prepared_by(self):
        user = _user()
        rec = DailyFinance.objects.create(
            date=TODAY, previous_retained_coins=Decimal('10.00'),
            additional_starting_cash=Decimal('0.00'), expenses=Decimal('0.00'),
            cash_advance=Decimal('0.00'), floating_cash=Decimal('0.00'),
            retained_coins=Decimal('0.00'), prepared_by=user,
        )
        client = Client()
        establish_otp_proof(client, User.objects.get(username='cashier'))
        client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '10.00',
            'additional_starting_cash': '0.00',
            'expenses': '1.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        rec.refresh_from_db()
        self.assertEqual(rec.prepared_by, user)
        self.assertEqual(rec.expenses, Decimal('1.00'))
