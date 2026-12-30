"""
Opening COH and retained-coins carry-over tests.

Covers:
  - Opening COH = Previous Retained Coins + Additional Starting Cash
  - Tomorrow's Opening COH = Today's Retained Coins + Tomorrow's Additional
    Starting Cash
  - First day has no prior record: Previous Retained Coins must be entered
  - Auto-generated records use NULL (unverified), never invented zeros
  - Unverified carry-over is not treated as confirmed cash
  - Mismatch warning appears without modifying stored snapshots
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance
from apps.finance.services import (
    fill_missing_finance_records,
    get_previous_retained_coins_info,
)
from apps.orders.models import Order

User = get_user_model()

TODAY = timezone.localdate()
YESTERDAY = TODAY - datetime.timedelta(days=1)
TWO_DAYS_AGO = TODAY - datetime.timedelta(days=2)


def _user(username='cashier', role='cashier'):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


def _order(date, total=Decimal('100.00'), payment_method='cash'):
    dt = timezone.make_aware(datetime.datetime.combine(date, datetime.time(12, 0)))
    o = Order.objects.create(
        customer_name='Test', payment_method=payment_method,
        status='completed', is_paid=True, total=total, subtotal=total,
    )
    Order.objects.filter(pk=o.pk).update(created_at=dt)
    return o


def _finance(date, previous_retained_coins=Decimal('0.00'),
             additional_starting_cash=Decimal('0.00'), **kwargs):
    return DailyFinance.objects.create(
        date=date,
        previous_retained_coins=previous_retained_coins,
        additional_starting_cash=additional_starting_cash,
        expenses=kwargs.pop('expenses', Decimal('0.00')),
        cash_advance=kwargs.pop('cash_advance', Decimal('0.00')),
        floating_cash=kwargs.pop('floating_cash', Decimal('0.00')),
        retained_coins=kwargs.pop('retained_coins', Decimal('0.00')),
        **kwargs
    )


class OpeningCOHFormulaTest(TestCase):

    def test_opening_is_previous_retained_plus_additional(self):
        rec = _finance(
            TODAY,
            previous_retained_coins=Decimal('150.00'),
            additional_starting_cash=Decimal('200.00'),
        )
        self.assertEqual(rec.opening_coh, Decimal('350.00'))

    def test_first_day_without_prior_record(self):
        rec = _finance(
            TODAY,
            previous_retained_coins=Decimal('0.00'),
            additional_starting_cash=Decimal('500.00'),
        )
        self.assertEqual(rec.opening_coh, Decimal('500.00'))
        self.assertEqual(rec.physical_cash_available, Decimal('500.00'))
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('0.00'))

    def test_previous_info_no_prior(self):
        info = get_previous_retained_coins_info(TODAY)
        self.assertIsNone(info['suggested'])
        self.assertFalse(info['is_verified'])
        self.assertIsNone(info['mismatch_message'])

    def test_previous_info_from_yesterday(self):
        _finance(YESTERDAY, retained_coins=Decimal('88.00'))
        info = get_previous_retained_coins_info(TODAY)
        self.assertEqual(info['suggested'], Decimal('88.00'))
        self.assertTrue(info['is_verified'])
        self.assertEqual(info['source'], f"From {YESTERDAY}")


class CarryOverChainTest(TestCase):

    def test_tomorrow_uses_today_retained_plus_tomorrow_additional(self):
        _order(YESTERDAY, total=Decimal('300.00'))
        day1 = _finance(
            YESTERDAY,
            previous_retained_coins=Decimal('50.00'),
            additional_starting_cash=Decimal('100.00'),
            expenses=Decimal('20.00'),
            retained_coins=Decimal('70.00'),
        )
        info = get_previous_retained_coins_info(TODAY)
        self.assertEqual(info['suggested'], day1.retained_coins)
        day2 = _finance(
            TODAY,
            previous_retained_coins=info['suggested'],
            additional_starting_cash=Decimal('30.00'),
        )
        self.assertEqual(day2.opening_coh, Decimal('100.00'))

    def test_additional_starting_cash_does_not_carry(self):
        _finance(
            YESTERDAY,
            additional_starting_cash=Decimal('500.00'),
            retained_coins=Decimal('25.00'),
        )
        info = get_previous_retained_coins_info(TODAY)
        self.assertEqual(info['suggested'], Decimal('25.00'))


class AutoFillTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_autofill_uses_null_inputs(self):
        _finance(TWO_DAYS_AGO, retained_coins=Decimal('40.00'))
        created = fill_missing_finance_records(up_to_date=YESTERDAY)
        self.assertEqual(created, [YESTERDAY])
        rec = DailyFinance.objects.get(date=YESTERDAY)
        self.assertTrue(rec.is_auto_generated)
        self.assertEqual(rec.previous_retained_coins, Decimal('40.00'))
        self.assertIsNone(rec.additional_starting_cash)
        self.assertIsNone(rec.expenses)
        self.assertIsNone(rec.cash_advance)
        self.assertIsNone(rec.floating_cash)
        self.assertIsNone(rec.retained_coins)
        self.assertIsNone(rec.cash_remitted_to_owner)

    def test_autofill_chain_after_unverified_day_stays_null(self):
        _finance(TWO_DAYS_AGO, retained_coins=Decimal('40.00'))
        fill_missing_finance_records(up_to_date=TODAY)
        rec = DailyFinance.objects.get(date=YESTERDAY)
        self.assertIsNone(rec.retained_coins)
        today_rec = DailyFinance.objects.get(date=TODAY)
        self.assertIsNone(today_rec.previous_retained_coins)
        self.assertIsNone(today_rec.opening_coh)

    def test_autofill_does_not_use_gcash_as_deduction(self):
        _finance(TWO_DAYS_AGO, retained_coins=Decimal('10.00'))
        _order(YESTERDAY, payment_method='gcash', total=Decimal('200.00'))
        fill_missing_finance_records(up_to_date=YESTERDAY)
        rec = DailyFinance.objects.get(date=YESTERDAY)
        self.assertIsNone(rec.expenses)
        self.assertEqual(rec.gcash_sales, Decimal('200.00'))
        self.assertEqual(rec.total_sales, Decimal('200.00'))
        self.assertIsNone(rec.cash_remitted_to_owner)

    def test_autofill_with_no_records_creates_nothing(self):
        self.assertEqual(fill_missing_finance_records(up_to_date=YESTERDAY), [])

    def test_autofill_does_not_store_warning_in_expense_notes(self):
        _finance(TWO_DAYS_AGO, retained_coins=Decimal('40.00'))
        fill_missing_finance_records(up_to_date=YESTERDAY)
        rec = DailyFinance.objects.get(date=YESTERDAY)
        self.assertEqual(rec.expenses_notes, '')


class VerificationDisplayTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_auto_record_with_known_previous_retained_shows_pending(self):
        _finance(TWO_DAYS_AGO, retained_coins=Decimal('80.00'))
        fill_missing_finance_records(up_to_date=YESTERDAY)
        rec = DailyFinance.objects.get(date=YESTERDAY)
        self.assertEqual(rec.previous_retained_coins, Decimal('80.00'))
        self.assertIsNone(rec.additional_starting_cash)
        self.assertIsNone(rec.expenses)
        self.assertIsNone(rec.cash_advance)
        self.assertIsNone(rec.floating_cash)
        self.assertIsNone(rec.retained_coins)

        resp = self.client.get(
            reverse('finance:index') + f'?date={YESTERDAY}')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['opening_coh'])
        self.assertIsNone(resp.context['physical_cash_available'])
        self.assertIsNone(resp.context['cash_remitted_to_owner'])
        self.assertContains(resp, 'id="sum-prev-retained">₱80.00')
        self.assertContains(resp, 'id="sum-opening">Pending verification')
        self.assertContains(resp, 'id="sum-physical">Pending verification')
        self.assertContains(resp, 'id="sum-remitted-value">Pending verification')
        self.assertContains(resp, 'id="sum-addl">Pending verification')
        self.assertContains(resp, 'id="sum-expenses">Pending verification')
        self.assertContains(resp, 'id="sum-ca">Pending verification')
        self.assertContains(resp, 'id="sum-floating">Pending verification')
        self.assertContains(resp, 'id="sum-retained">Pending verification')
        self.assertContains(resp, 'id="sum-addl-deduction">Pending verification')
        self.assertNotContains(resp, '✓ Saved')
        self.assertContains(resp, 'value="80.00"')
        # Live JS must not substitute zero for an empty (NULL) input.
        self.assertNotContains(resp, 'orZero')

    def test_verified_zero_displays_peso_zero(self):
        _finance(TODAY, previous_retained_coins=Decimal('0.00'),
                 additional_starting_cash=Decimal('0.00'),
                 expenses=Decimal('0.00'), cash_advance=Decimal('0.00'),
                 floating_cash=Decimal('0.00'), retained_coins=Decimal('0.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="sum-prev-retained">₱0.00')
        self.assertContains(resp, 'id="sum-addl">₱0.00')
        self.assertContains(resp, 'id="sum-opening">₱0.00')
        self.assertContains(resp, 'id="sum-physical">₱0.00')
        self.assertContains(resp, 'id="sum-expenses">₱0.00')
        self.assertContains(resp, 'id="sum-ca">₱0.00')
        self.assertContains(resp, 'id="sum-floating">₱0.00')
        self.assertContains(resp, 'id="sum-retained">₱0.00')
        self.assertContains(resp, 'id="sum-addl-deduction">₱0.00')
        self.assertContains(resp, 'id="sum-remitted-value">₱0.00')
        self.assertContains(resp, '✓ Saved')
        self.assertNotContains(resp, '₱Pending')

    def test_non_auto_record_with_null_inputs_is_unverified(self):
        rec = DailyFinance.objects.create(
            date=TODAY, is_auto_generated=False,
            previous_retained_coins=None, additional_starting_cash=None,
            expenses=None, cash_advance=None, floating_cash=None,
            retained_coins=None,
        )
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '✓ Saved')
        self.assertContains(resp, 'Unverified')
        self.assertContains(resp, 'This record has unverified amounts')

        hist = self.client.get(reverse('finance:history'))
        self.assertContains(hist, 'UNVERIFIED')

        pr = self.client.get(reverse('finance:print', args=[rec.pk]))
        self.assertContains(pr, 'UNVERIFIED RECORD')
        self.assertContains(pr, 'This record has one or more unverified amounts')


class UnverifiedCarryOverTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_index_shows_unverified_banner(self):
        _finance(YESTERDAY, previous_retained_coins=Decimal('0.00'),
                 retained_coins=None, is_auto_generated=True)
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Pending verification')

    def test_unverified_previous_requires_entered_value(self):
        _finance(
            YESTERDAY,
            previous_retained_coins=None,
            additional_starting_cash=None,
            expenses=None, cash_advance=None, floating_cash=None,
            retained_coins=None, is_auto_generated=True,
        )
        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyFinance.objects.filter(date=TODAY).exists())
        self.assertContains(resp, 'Enter the counted Previous Retained Coins')

    def test_unverified_previous_explicit_zero_is_saved(self):
        _finance(
            YESTERDAY,
            previous_retained_coins=None, additional_starting_cash=None,
            expenses=None, cash_advance=None, floating_cash=None,
            retained_coins=None, is_auto_generated=True,
        )
        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '0.00',
            'additional_starting_cash': '10.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.previous_retained_coins, Decimal('0.00'))
        self.assertEqual(rec.opening_coh, Decimal('10.00'))

    def test_editing_auto_record_clears_unverified_flag(self):
        _order(TODAY, total=Decimal('100.00'))
        rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)
        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '20.00',
            'additional_starting_cash': '0.00',
            'expenses': '5.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '10.00',
        })
        self.assertEqual(resp.status_code, 302)
        rec.refresh_from_db()
        self.assertFalse(rec.is_auto_generated)
        self.assertEqual(rec.cash_remitted_to_owner, Decimal('105.00'))

    def test_verifying_auto_record_preserves_existing_expense_notes(self):
        rec = DailyFinance.objects.create(
            date=TODAY, is_auto_generated=True,
            expenses_notes='Supplier delivery',
        )
        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '20.00',
            'additional_starting_cash': '0.00',
            'expenses': '5.00',
            'expenses_notes': 'Supplier delivery',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 302)
        rec.refresh_from_db()
        self.assertEqual(rec.expenses_notes, 'Supplier delivery')
        self.assertTrue(rec.inputs_verified)

    def test_first_day_requires_explicit_previous_retained(self):
        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyFinance.objects.filter(date=TODAY).exists())
        self.assertContains(resp, 'Enter the counted Previous Retained Coins')

        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '0.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(rec.previous_retained_coins, Decimal('0.00'))

    def test_new_day_previous_retained_suggestion_can_be_corrected(self):
        _finance(YESTERDAY, previous_retained_coins=Decimal('0.00'),
                 retained_coins=Decimal('80.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertContains(resp, 'name="previous_retained_coins"')
        self.assertContains(resp, 'value="80.00"')

        resp = self.client.post(reverse('finance:index'), {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '55.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        })
        self.assertEqual(resp.status_code, 302)
        today = DailyFinance.objects.get(date=TODAY)
        self.assertEqual(today.previous_retained_coins, Decimal('55.00'))
        yesterday = DailyFinance.objects.get(date=YESTERDAY)
        self.assertEqual(yesterday.retained_coins, Decimal('80.00'))


class MismatchWarningTest(TestCase):

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_mismatch_detected(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=Decimal('50.00'), has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIn('80.00', info['mismatch_message'])
        self.assertIn('50.00', info['mismatch_message'])

    def test_stored_numeric_with_unverified_prior_is_warning(self):
        _finance(YESTERDAY, retained_coins=None, is_auto_generated=True)
        info = get_previous_retained_coins_info(
            TODAY, stored_value=Decimal('50.00'), has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIsNotNone(info['mismatch_message'])
        self.assertIn('not verified', info['mismatch_message'])

    def test_stored_null_with_verified_prior_is_warning(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=None, has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIsNotNone(info['mismatch_message'])
        self.assertIn('80.00', info['mismatch_message'])

    def test_stored_null_with_unverified_prior_is_warning(self):
        _finance(YESTERDAY, retained_coins=None, is_auto_generated=True)
        info = get_previous_retained_coins_info(
            TODAY, stored_value=None, has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIsNotNone(info['mismatch_message'])
        self.assertIn('not verified', info['mismatch_message'])

    def test_no_mismatch_when_equal(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=Decimal('80.00'), has_existing_record=True
        )
        self.assertFalse(info['mismatch'])
        self.assertIsNone(info['mismatch_message'])

    def test_index_shows_mismatch_warning_and_keeps_snapshot(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['previous_mismatch'])
        self.assertContains(resp, 'differs from')
        rec.refresh_from_db()
        self.assertEqual(rec.previous_retained_coins, Decimal('50.00'))

    def test_saving_older_record_does_not_overwrite_later_snapshot(self):
        _finance(YESTERDAY, retained_coins=Decimal('20.00'))
        today_rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        # Cashier edits yesterday's retained coins to a new value.
        self.client.post(reverse('finance:index') + f'?date={YESTERDAY}', {
            'date': YESTERDAY.isoformat(),
            'previous_retained_coins': '0.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '80.00',
        })
        today_rec.refresh_from_db()
        self.assertEqual(today_rec.previous_retained_coins, Decimal('50.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=today_rec.previous_retained_coins,
            has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIsNotNone(info['mismatch_message'])


class NewRecordMismatchTest(TestCase):
    """New records never compare against a snapshot that does not exist."""

    def setUp(self):
        self.user = _user()
        self.client = Client()
        establish_otp_proof(self.client, User.objects.get(username='cashier'))

    def test_service_new_record_after_verified_prior_has_no_mismatch(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=None, has_existing_record=False
        )
        self.assertEqual(info['suggested'], Decimal('80.00'))
        self.assertTrue(info['is_verified'])
        self.assertFalse(info['has_existing_record'])
        self.assertFalse(info['mismatch'])
        self.assertIsNone(info['mismatch_message'])

    def test_service_existing_null_snapshot_keeps_warning(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=None, has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIn('not verified', info['mismatch_message'])
        self.assertIn('80.00', info['mismatch_message'])

    def test_service_existing_different_snapshot_has_mismatch(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=Decimal('50.00'), has_existing_record=True
        )
        self.assertTrue(info['mismatch'])
        self.assertIn('differs from', info['mismatch_message'])

    def test_service_existing_matching_snapshot_has_no_mismatch(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        info = get_previous_retained_coins_info(
            TODAY, stored_value=Decimal('80.00'), has_existing_record=True
        )
        self.assertFalse(info['mismatch'])
        self.assertIsNone(info['mismatch_message'])

    def test_view_new_record_no_false_mismatch_warning(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['previous_mismatch'])
        self.assertIsNone(resp.context['previous_mismatch_warning'])
        self.assertNotContains(resp, 'Mismatch detected')
        self.assertNotContains(resp, 'Previous Retained Coins needs attention')
        self.assertContains(resp, 'New record')
        self.assertContains(resp, 'name="previous_retained_coins"')
        self.assertContains(resp, 'value="80.00"')

    def test_view_existing_null_snapshot_shows_warning_and_keeps_null(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        rec = _finance(TODAY, previous_retained_coins=None)
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['previous_mismatch'])
        self.assertContains(resp, 'Previous Retained Coins needs attention')
        self.assertContains(resp, 'Stored Previous Retained Coins is not verified')
        rec.refresh_from_db()
        self.assertIsNone(rec.previous_retained_coins)

    def test_view_existing_different_snapshot_shows_warning_and_keeps_value(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('50.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['previous_mismatch'])
        self.assertContains(resp, 'differs from')
        rec.refresh_from_db()
        self.assertEqual(rec.previous_retained_coins, Decimal('50.00'))

    def test_view_existing_matching_snapshot_has_no_warning(self):
        _finance(YESTERDAY, retained_coins=Decimal('80.00'))
        rec = _finance(TODAY, previous_retained_coins=Decimal('80.00'))
        resp = self.client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['previous_mismatch'])
        self.assertIsNone(resp.context['previous_mismatch_warning'])
        self.assertNotContains(resp, 'Mismatch detected')
        self.assertNotContains(resp, 'Previous Retained Coins needs attention')
        rec.refresh_from_db()
        self.assertEqual(rec.previous_retained_coins, Decimal('80.00'))
