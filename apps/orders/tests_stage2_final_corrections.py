"""Regression tests for the Stage 2 final release-blocker corrections.

Covers the server-side corrections:

* token-bearing customer endpoints (tracker page, tracker polling API,
  payment-waiting page and polling API, receipt page and receipt PDF) must
  never be cached — ``Cache-Control: no-store`` on success and on the
  relevant error responses;
* the public packaging-fee preview validates the decoded JSON shape instead of
  iterating it blindly, and rejects anything that is not a JSON array without
  mutating orders, stock, or settings.
"""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from apps.menu.models import Category, Product
from apps.orders.models import Order, OrderItem


def _order(*, status='preparing', is_paid=False, token='final-token-1',
           payment_method='cash', order_type='dine_in'):
    return Order.objects.create(
        customer_name='Stage Two Customer',
        order_type=order_type,
        status=status,
        is_paid=is_paid,
        payment_method=payment_method,
        total=Decimal('90.00'),
        subtotal=Decimal('90.00'),
        tracking_token=token,
    )


class TokenEndpointCacheHeaderTests(TestCase):
    """Bearer-token URLs are uncacheable on success and on handled errors."""

    def setUp(self):
        self.order = _order(status='preparing', token='ch-token-order')
        OrderItem.objects.create(
            order=self.order,
            product=None,
            product_name='Stage Latte',
            size='large',
            quantity=1,
            unit_price=Decimal('90.00'),
            subtotal=Decimal('90.00'),
        )

    def _assert_no_store(self, response):
        self.assertEqual(response['Cache-Control'], 'no-store')

    # ── polling API: tracker ─────────────────────────────────────────────
    def test_api_track_order_success_is_no_store(self):
        response = self.client.get(
            reverse('orders:api_track_order', args=[self.order.tracking_token])
        )

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        self.assertEqual(response.json()['order_number'],
                         self.order.order_number)

    def test_api_track_order_invalid_token_is_no_store(self):
        response = self.client.get(
            reverse('orders:api_track_order', args=['no-such-token'])
        )

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)
        self.assertEqual(response.json()['error'], 'Order not found')
        self.assertNotIn('no-such-token', response.content.decode())

    # ── polling API: payment waiting ─────────────────────────────────────
    def test_api_payment_waiting_status_success_is_no_store(self):
        response = self.client.get(reverse(
            'orders:api_payment_waiting_status',
            args=[self.order.tracking_token],
        ))

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        self.assertEqual(response.json()['status'], 'preparing')

    def test_api_payment_waiting_status_invalid_token_is_no_store(self):
        response = self.client.get(reverse(
            'orders:api_payment_waiting_status', args=['no-such-token'],
        ))

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)
        self.assertEqual(response.json()['error'], 'Order not found')

    # ── tracker page ─────────────────────────────────────────────────────
    def test_order_tracker_page_is_no_store(self):
        response = self.client.get(
            reverse('orders:order_tracker', args=[self.order.tracking_token])
        )

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        self.assertContains(response, self.order.order_number)

    def test_order_tracker_invalid_token_404_is_no_store(self):
        response = self.client.get(
            reverse('orders:order_tracker', args=['no-such-token'])
        )

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)

    def test_order_tracker_rejects_order_number_as_token(self):
        response = self.client.get(
            reverse('orders:order_tracker', args=[self.order.order_number])
        )

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)

    # ── receipt page ─────────────────────────────────────────────────────
    def test_customer_receipt_page_is_no_store(self):
        paid = _order(status='completed', is_paid=True, token='ch-receipt-1')

        response = self.client.get(
            reverse('orders:customer_receipt', args=[paid.tracking_token])
        )

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        self.assertContains(response, paid.order_number)

    def test_customer_receipt_unpaid_403_is_no_store(self):
        unpaid = _order(status='awaiting_payment', is_paid=False,
                        token='ch-receipt-unpaid')

        response = self.client.get(
            reverse('orders:customer_receipt', args=[unpaid.tracking_token])
        )

        self.assertEqual(response.status_code, 403)
        self._assert_no_store(response)

    def test_customer_receipt_invalid_token_404_is_no_store(self):
        response = self.client.get(
            reverse('orders:customer_receipt', args=['no-such-token'])
        )

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)

    def test_receipt_responses_do_not_expose_other_customers(self):
        """The 404 body must not name any order or echo the token."""
        response = self.client.get(
            reverse('orders:customer_receipt', args=['secret-bad-token'])
        )

        body = response.content.decode()
        self.assertNotIn('secret-bad-token', body)
        self.assertNotIn(self.order.order_number, body)


class RemainingTokenEndpointCacheHeaderTests(TestCase):
    """The payment-waiting page and the receipt PDF are also token URLs.

    Both carry a customer's bearer tracking token in the URL, so every
    response path (success, forbidden, generation failure, unknown token)
    must be marked ``Cache-Control: no-store``.
    """

    def setUp(self):
        self.order = _order(
            status='awaiting_payment', is_paid=False,
            token='ch-waiting-page', payment_method='gcash',
        )

    def _assert_no_store(self, response):
        self.assertIn('no-store', response['Cache-Control'])

    # ── payment_waiting page ─────────────────────────────────────────────
    def test_payment_waiting_success_is_no_store(self):
        response = self.client.get(
            reverse('orders:payment_waiting', args=[self.order.tracking_token])
        )

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        self.assertContains(response, self.order.order_number)

    def test_payment_waiting_invalid_token_404_is_no_store(self):
        response = self.client.get(
            reverse('orders:payment_waiting', args=['no-such-token'])
        )

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)
        self.assertNotIn('no-such-token', response.content.decode())

    # ── customer_receipt_pdf ─────────────────────────────────────────────
    def _paid_order(self):
        return _order(status='completed', is_paid=True, token='ch-pdf-1')

    def _pdf_url(self, token):
        return reverse('orders:customer_receipt_pdf', args=[token])

    def test_receipt_pdf_success_is_no_store(self):
        order = self._paid_order()

        response = self.client.get(self._pdf_url(order.tracking_token))

        self.assertEqual(response.status_code, 200)
        self._assert_no_store(response)
        # Existing PDF behaviour is unchanged.
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn(
            f'receipt-{order.order_number.replace("/", "-")}.pdf',
            response['Content-Disposition'],
        )
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_receipt_pdf_unpaid_403_is_no_store(self):
        unpaid = _order(
            status='awaiting_payment', is_paid=False, token='ch-pdf-unpaid',
        )

        response = self.client.get(self._pdf_url(unpaid.tracking_token))

        self.assertEqual(response.status_code, 403)
        self._assert_no_store(response)

    def test_receipt_pdf_generation_failure_500_is_no_store(self):
        order = self._paid_order()
        failing = SimpleNamespace(err='simulated pdf failure')

        with mock.patch('xhtml2pdf.pisa.CreatePDF', return_value=failing):
            response = self.client.get(self._pdf_url(order.tracking_token))

        self.assertEqual(response.status_code, 500)
        self._assert_no_store(response)
        self.assertIn(b'PDF could not be generated', response.content)
        # The bearer token never appears in the error response.
        self.assertNotIn(order.tracking_token, response.content.decode())

    def test_receipt_pdf_invalid_token_404_is_no_store(self):
        response = self.client.get(self._pdf_url('no-such-token'))

        self.assertEqual(response.status_code, 404)
        self._assert_no_store(response)
        self.assertNotIn('no-such-token', response.content.decode())


class PackagingFeePreviewStructureTests(TestCase):
    """The preview API requires a JSON array and never iterates other shapes."""

    def setUp(self):
        self.url = reverse('orders:packaging_fee_preview')
        category = Category.objects.create(
            name='Meals', slug='final-corrections-meals',
        )
        self.product = Product.objects.create(
            category=category, name='Combo Meal', price='70.00',
            stock_quantity=25, inventory_tracking_mode='legacy',
            takeout_packaging_fee='6.00',
        )

    def _get(self, items):
        return self.client.get(
            self.url,
            {'order_type': 'takeout', 'items': items},
        )

    def _assert_rejected(self, response):
        self.assertEqual(response.status_code, 400)
        self.assertIn('error', response.json())
        # Nothing was created or mutated by the rejected request.
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 25)

    def test_json_object_is_rejected(self):
        self._assert_rejected(self._get(
            json.dumps({'product_id': self.product.pk, 'quantity': 1})
        ))

    def test_json_string_is_rejected(self):
        self._assert_rejected(self._get(json.dumps('product_id')))

    def test_json_number_is_rejected(self):
        self._assert_rejected(self._get(json.dumps(5)))

    def test_json_null_is_rejected(self):
        self._assert_rejected(self._get(json.dumps(None)))

    def test_json_true_is_rejected(self):
        self._assert_rejected(self._get(json.dumps(True)))

    def test_malformed_json_is_rejected(self):
        self._assert_rejected(self._get('[{'))

    def test_empty_array_is_accepted_with_zero_fee(self):
        response = self._get('[]')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['packaging_fee'], 0.0)
        self.assertEqual(response.json()['eligible_item_count'], 0)

    def test_valid_array_entries_are_still_previewed(self):
        response = self._get(json.dumps([
            {'product_id': self.product.pk, 'quantity': 2},
        ]))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['eligible_item_count'], 2)
        self.assertEqual(body['packaging_fee'], 12.0)
        self.assertEqual(body['fee_per_item'], 6.0)
        # Preview only — no order, no stock movement.
        self.assertEqual(Order.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 25)

    def test_non_object_array_entries_are_skipped(self):
        response = self._get(json.dumps([
            'not-an-object',
            7,
            None,
            ['nested'],
            {'product_id': self.product.pk, 'quantity': 1},
        ]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['eligible_item_count'], 1)

    def test_non_integer_quantity_does_not_raise(self):
        response = self._get(json.dumps([
            {'product_id': self.product.pk, 'quantity': None},
        ]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['eligible_item_count'], 0)

    def test_dine_in_ignores_items(self):
        response = self.client.get(
            self.url, {'order_type': 'dine_in', 'items': json.dumps({})},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['packaging_fee'], 0.0)
