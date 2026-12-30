"""Finance permission and access-control tests."""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof
from apps.finance.models import DailyFinance

User = get_user_model()
TODAY = timezone.localdate()


def _user(username, role):
    u = User.objects.create_user(username=username, password='pass123', email=f'{username}@example.com')
    u.role = role
    u.save()
    return u


class AccessControlTest(TestCase):

    def setUp(self):
        self.rec = DailyFinance.objects.create(date=TODAY, is_auto_generated=True)

    def _urls(self):
        return [
            reverse('finance:index'),
            reverse('finance:history'),
            reverse('finance:print', args=[self.rec.pk]),
            reverse('finance:api_cash_sales') + f'?date={TODAY.isoformat()}',
        ]

    def test_anonymous_redirected_to_login(self):
        client = Client()
        for url in self._urls():
            resp = client.get(url)
            self.assertEqual(resp.status_code, 302, url)
            self.assertIn('login', resp['Location'])

    def test_customer_denied(self):
        _user('customer1', 'customer')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='customer1'))
        for url in self._urls():
            resp = client.get(url)
            self.assertEqual(resp.status_code, 302, url)

    def test_kitchen_staff_denied(self):
        _user('kitchen1', 'kitchen_staff')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='kitchen1'))
        resp = client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 302)

    def test_cashier_allowed(self):
        _user('cashier1', 'cashier')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='cashier1'))
        resp = client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)

    def test_admin_allowed(self):
        _user('admin1', 'admin')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='admin1'))
        resp = client.get(reverse('finance:index'))
        self.assertEqual(resp.status_code, 200)

    def test_customer_cannot_post(self):
        _user('customer2', 'customer')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='customer2'))
        resp = client.post(reverse('finance:index'), {'date': TODAY.isoformat()})
        self.assertEqual(resp.status_code, 302)
        rec = DailyFinance.objects.get(date=TODAY)
        self.assertTrue(rec.is_auto_generated)

    def test_cashier_allowed_all_finance_urls(self):
        _user('cashier2', 'cashier')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='cashier2'))
        for url in self._urls():
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200, url)

    def test_admin_allowed_all_finance_urls(self):
        _user('admin2', 'admin')
        client = Client()
        establish_otp_proof(client, User.objects.get(username='admin2'))
        for url in self._urls():
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200, url)

    def test_anonymous_post_does_not_edit_existing_record(self):
        data = {
            'date': TODAY.isoformat(),
            'previous_retained_coins': '5.00',
            'additional_starting_cash': '0.00',
            'expenses': '5.00',
            'expenses_notes': '',
            'cash_advance': '0.00',
            'floating_cash': '0.00',
            'retained_coins': '0.00',
        }
        resp = Client().post(reverse('finance:index'), data)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('login', resp['Location'])
        self.rec.refresh_from_db()
        self.assertIsNone(self.rec.expenses)
        self.assertTrue(self.rec.is_auto_generated)
