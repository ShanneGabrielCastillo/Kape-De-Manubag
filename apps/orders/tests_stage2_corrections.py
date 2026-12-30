"""Regression tests for the Stage 2 backend corrections.

Covers:

* POS payload validation (malformed JSON, wrong structure, invalid fields,
  zero/negative quantities, and preservation of the idempotent replay).
* The locked GCash submission guard (cancelled / paid / payment-method
  changes are rejected after the row lock is acquired).
* The PDF failure log never contains the order's tracking token.
"""
import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product
from apps.orders.models import Order, OrderItem
from apps.orders.views import _gcash_submission_unavailable_reason
from kape_de_manubag.logging_filters import (
    REDACTED,
    RedactTrackingTokenFilter,
    redact_tracking_token,
)

PASSWORD = 'kdm-corrections-pass-1'
POS_URL = reverse('orders:create_pos_order')


class PosPayloadValidationTests(TestCase):
    """``create_pos_order`` rejects malformed payloads with HTTP 400 JSON."""

    def setUp(self):
        self.cashier = CustomUser.objects.create_user(
            username='pos_payload_cashier', password=PASSWORD, role='cashier',
            email=unique_email(),
        )
        establish_otp_proof(self.client, self.cashier)
        self.category = Category.objects.create(
            name='Drinks', slug='drinks-pos-payload',
        )
        self.product = Product.objects.create(
            category=self.category, name='Iced Coffee', price='60.00',
            stock_quantity=10, inventory_tracking_mode='legacy',
        )

    def _valid_item(self, **overrides):
        item = {
            'product_id': self.product.pk,
            'quantity': 2,
            'size': 'none',
        }
        item.update(overrides)
        return item

    def _post(self, payload):
        return self.client.post(
            POS_URL, json.dumps(payload), content_type='application/json',
        )

    def _assert_rejected(self, response):
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertFalse(body['success'])
        self.assertIn('error', body)
        self.assertEqual(Order.objects.count(), 0)
        # No Python exception text or stack detail is exposed.
        self.assertNotIn('Traceback', body['error'])
        self.assertNotIn('int()', body['error'])
        self.assertNotIn('KeyError', body['error'])

    def test_malformed_json_is_rejected(self):
        response = self.client.post(
            POS_URL, '{not valid json', content_type='application/json',
        )
        self._assert_rejected(response)
        self.assertEqual(response.json()['error'], 'Invalid JSON payload.')

    def test_non_object_payload_is_rejected(self):
        self._assert_rejected(self._post([self._valid_item()]))
        self._assert_rejected(self._post('not-an-object'))
        self._assert_rejected(self._post(42))

    def test_missing_or_empty_items_are_rejected(self):
        self._assert_rejected(self._post({}))
        self._assert_rejected(self._post({'items': []}))
        self._assert_rejected(self._post({'items': 'not-a-list'}))
        self._assert_rejected(self._post({'items': {}}))

    def test_order_line_must_be_an_object(self):
        self._assert_rejected(self._post({'items': [1]}))
        self._assert_rejected(self._post({'items': ['abc']}))
        self._assert_rejected(self._post({'items': [None]}))

    def test_missing_product_id_is_rejected(self):
        item = self._valid_item()
        item.pop('product_id')
        self._assert_rejected(self._post({'items': [item]}))

    def test_invalid_product_id_types_are_rejected(self):
        for value in ('1', 1.0, True, None, [], {}):
            with self.subTest(value=repr(value)):
                self._assert_rejected(
                    self._post({'items': [self._valid_item(product_id=value)]})
                )

    def test_missing_quantity_is_rejected(self):
        item = self._valid_item()
        item.pop('quantity')
        self._assert_rejected(self._post({'items': [item]}))

    def test_invalid_quantity_types_are_rejected(self):
        for value in ('2', 2.0, True, None, [], {}):
            with self.subTest(value=repr(value)):
                self._assert_rejected(
                    self._post({'items': [self._valid_item(quantity=value)]})
                )

    def test_zero_and_negative_quantities_are_rejected(self):
        for value in (0, -1, -5):
            with self.subTest(quantity=value):
                self._assert_rejected(
                    self._post({'items': [self._valid_item(quantity=value)]})
                )

    def test_valid_payload_still_creates_the_order(self):
        response = self._post({
            'customer_name': 'Walk-in Customer',
            'items': [self._valid_item(quantity=3)],
            'order_type': 'dine_in',
        })
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['success'])
        order = Order.objects.get(pk=body['order_id'])
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(order.items.get().quantity, 3)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 7)

    def test_valid_idempotent_replay_still_returns_the_original_order(self):
        payload = {
            'customer_name': 'Walk-in Customer',
            'items': [self._valid_item()],
            'order_type': 'dine_in',
            'request_token': 'corrections-replay-token',
        }
        first = self._post(payload)
        second = self._post(payload)
        self.assertTrue(first.json()['success'])
        self.assertTrue(second.json()['success'])
        self.assertTrue(second.json()['duplicate'])
        self.assertEqual(
            second.json()['order_id'], first.json()['order_id'],
        )
        self.assertEqual(Order.objects.count(), 1)


class GcashSubmissionLockedGuardTests(TestCase):
    """The guard re-checked under ``select_for_update()`` rejects stale orders."""

    def _order(self, **overrides):
        values = {
            'customer_name': 'GCash Guard',
            'order_type': 'dine_in',
            'status': 'awaiting_payment',
            'payment_method': 'gcash',
            'gcash_status': 'none',
        }
        values.update(overrides)
        return Order.objects.create(**values)

    def test_awaiting_gcash_order_may_submit(self):
        self.assertIsNone(
            _gcash_submission_unavailable_reason(self._order())
        )

    def test_cancelled_order_is_rejected(self):
        reason = _gcash_submission_unavailable_reason(
            self._order(status='cancelled')
        )
        self.assertIn('cancelled', reason)

    def test_preparing_order_is_rejected(self):
        reason = _gcash_submission_unavailable_reason(
            self._order(status='preparing')
        )
        self.assertIn('preparing', reason)

    def test_completed_order_is_rejected(self):
        reason = _gcash_submission_unavailable_reason(
            self._order(status='completed', is_paid=True)
        )
        self.assertIn('paid', reason)

    def test_paid_order_is_rejected(self):
        reason = _gcash_submission_unavailable_reason(
            self._order(is_paid=True)
        )
        self.assertIn('paid', reason)

    def test_payment_method_changed_to_cash_is_rejected(self):
        reason = _gcash_submission_unavailable_reason(
            self._order(payment_method='cash')
        )
        self.assertIn('not a GCash order', reason)


class ReceiptPdfFailureLoggingTests(TestCase):
    """A failed PDF render logs safe identifiers, never the tracking token."""

    def setUp(self):
        self.category = Category.objects.create(
            name='Drinks', slug='drinks-receipt-log',
        )
        self.product = Product.objects.create(
            category=self.category, name='Iced Latte', price='75.00',
            stock_quantity=10, inventory_tracking_mode='legacy',
        )
        self.order = Order.objects.create(
            customer_name='Log Test',
            order_type='dine_in',
            status='preparing',
            payment_method='cash',
            is_paid=True,
            subtotal=Decimal('75.00'),
            total=Decimal('75.00'),
        )
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name='Iced Latte',
            category_name=self.category.name,
            packaging_eligible=False,
            size='none',
            quantity=1,
            unit_price=Decimal('75.00'),
            subtotal=Decimal('75.00'),
        )

    def test_pdf_failure_log_does_not_include_tracking_token(self):
        token = self.order.tracking_token
        self.assertTrue(token)
        failing = SimpleNamespace(err='simulated pdf failure')
        with mock.patch(
            'xhtml2pdf.pisa.CreatePDF', return_value=failing,
        ), self.assertLogs('apps.orders.views', level='ERROR') as captured:
            response = self.client.get(
                reverse('orders:customer_receipt_pdf', args=[token])
            )

        self.assertEqual(response.status_code, 500)
        logged = '\n'.join(captured.output)
        self.assertNotIn(token, logged)
        self.assertIn(f'pk={self.order.pk}', logged)
        self.assertIn(self.order.order_number, logged)

    def test_django_request_log_redacts_pdf_failure_path(self):
        token = self.order.tracking_token
        failing = SimpleNamespace(err='simulated pdf failure')
        with mock.patch(
            'xhtml2pdf.pisa.CreatePDF', return_value=failing,
        ), self.assertLogs('django.request', level='ERROR') as captured:
            response = self.client.get(
                reverse('orders:customer_receipt_pdf', args=[token])
            )

        self.assertEqual(response.status_code, 500)
        logged = '\n'.join(captured.output)
        self.assertNotIn(token, logged)
        self.assertIn(REDACTED, logged)
        self.assertIn('receipt/pdf', logged)
        self.assertIn('Internal Server Error', logged)

    def test_tracking_page_still_works(self):
        response = self.client.get(
            reverse('orders:order_tracker', args=[self.order.tracking_token])
        )
        self.assertEqual(response.status_code, 200)


class TrackingTokenLogFilterTests(TestCase):
    """The logging filter redacts path tokens without hiding diagnostics."""

    def test_filter_redacts_tuple_args_and_keeps_diagnostic_text(self):
        record = logging.LogRecord(
            'django.request', logging.ERROR, __file__, 1,
            'Internal Server Error: %s',
            ('/orders/track/abcDEF1234567890abcDEF1234567890abcDEF1/receipt/pdf/',),
            None,
        )
        self.assertTrue(RedactTrackingTokenFilter().filter(record))
        message = record.getMessage()
        self.assertNotIn('abcDEF1234567890abcDEF1234567890abcDEF1', message)
        self.assertIn('/orders/track/[REDACTED]/receipt/pdf/', message)
        self.assertIn('Internal Server Error', message)

    def test_filter_redacts_structured_args(self):
        record = logging.LogRecord(
            'django.request', logging.WARNING, __file__, 1,
            'Bad request: %(path)s',
            ({'path': '/orders/api/waiting/abcDEF1234567890abcDEF1234567890abcDEF1/'},),
            None,
        )
        RedactTrackingTokenFilter().filter(record)
        message = record.getMessage()
        self.assertNotIn('abcDEF1234567890abcDEF1234567890abcDEF1', message)
        self.assertIn('/orders/api/waiting/[REDACTED]/', message)

    def test_redactor_leaves_normal_paths_untouched(self):
        self.assertEqual(
            redact_tracking_token('/orders/manage/?page=2'),
            '/orders/manage/?page=2',
        )
