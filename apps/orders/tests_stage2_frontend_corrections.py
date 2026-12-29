"""Regression tests for the Stage 2 final frontend correction round.

Covers the backend side of the authorized corrections:

* the public queue board/API returns only a display-safe customer label and
  marks the polling response no-store;
* the payment-waiting polling response carries the customer-visible GCash
  rejection note only when it is safe to expose;
* POS create rejects unsupported/malformed sizes and malformed/overlong
  customer names without creating an order.
"""

import json
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product
from apps.orders.models import Order, OrderItem

PASSWORD = 'kdm-frontend-corrections-pass-1'
POS_URL = reverse('orders:create_pos_order')


class QueueBoardExposureTests(TestCase):
    """The intentionally public board must not disclose full customer names."""

    def _order(self, *, name, status, token):
        return Order.objects.create(
            customer_name=name,
            order_type='dine_in',
            status=status,
            total=Decimal('50.00'),
            tracking_token=token,
        )

    def test_public_api_returns_display_safe_name_and_no_store(self):
        full_name = 'Maria Alexandra Santos'
        self._order(name=full_name, status='preparing', token='queue-token-long')

        response = self.client.get(reverse('orders:api_queue_board'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')

        body = response.json()
        self.assertEqual(len(body['preparing']), 1)
        displayed = body['preparing'][0]['customer_name']
        self.assertEqual(displayed, full_name[:12])
        self.assertNotEqual(displayed, full_name)
        self.assertNotIn(full_name, response.content.decode())

    def test_short_name_is_returned_unchanged(self):
        self._order(name='Juan', status='ready', token='queue-token-short')

        body = self.client.get(reverse('orders:api_queue_board')).json()
        self.assertEqual(body['ready'][0]['customer_name'], 'Juan')

    def test_queue_fields_still_present(self):
        order = self._order(
            name='Ana', status='preparing', token='queue-token-fields',
        )

        body = self.client.get(reverse('orders:api_queue_board')).json()
        row = body['preparing'][0]
        self.assertEqual(row['order_number'], order.order_number)
        self.assertEqual(row['queue_number'], order.queue_number)
        self.assertEqual(row['order_type'], 'dine_in')
        self.assertIn('last_updated', body)
        self.assertIn('waiting_count', body)

    def test_server_rendered_board_does_not_contain_full_name(self):
        full_name = 'Maria Alexandra Santos'
        self._order(name=full_name, status='preparing', token='queue-token-html')

        response = self.client.get(reverse('orders:queue_board'))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(full_name, response.content.decode())
        self.assertIn(full_name[:12], response.content.decode())


class PaymentWaitingRejectionNoteTests(TestCase):
    """Polling exposes the rejection reason only for a rejected GCash order."""

    def _order(self, **overrides):
        data = {
            'customer_name': 'GCash Customer',
            'order_type': 'dine_in',
            'status': 'awaiting_payment',
            'payment_method': 'gcash',
            'gcash_status': 'rejected',
            'gcash_notes': 'Reference number not found.',
            'total': Decimal('75.00'),
            'tracking_token': 'waiting-note-token',
        }
        data.update(overrides)
        return Order.objects.create(**data)

    def _get(self, order):
        return self.client.get(
            reverse(
                'orders:api_payment_waiting_status',
                kwargs={'tracking_token': order.tracking_token},
            )
        )

    def test_rejected_gcash_returns_customer_visible_reason(self):
        order = self._order()
        response = self._get(order)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['gcash_status'], 'rejected')
        self.assertEqual(body['gcash_notes'], 'Reference number not found.')
        # Existing fields are unchanged.
        self.assertEqual(body['order_number'], order.order_number)
        self.assertFalse(body['is_paid'])
        self.assertFalse(body['is_cancelled'])

    def test_note_is_not_exposed_for_pending_gcash(self):
        order = self._order(
            gcash_status='pending',
            gcash_notes='Internal staff note: verify with owner first.',
        )
        body = self._get(order).json()
        self.assertEqual(body['gcash_notes'], '')
        self.assertNotIn('Internal staff note', json.dumps(body))

    def test_note_is_not_exposed_for_a_paid_rejected_order(self):
        order = self._order(is_paid=True, gcash_notes='Private staff note')
        body = self._get(order).json()
        self.assertEqual(body['gcash_notes'], '')

    def test_note_is_not_exposed_for_cash_orders(self):
        order = self._order(
            payment_method='cash',
            gcash_status='none',
            gcash_notes='Private staff note',
        )
        body = self._get(order).json()
        self.assertEqual(body['gcash_notes'], '')


class PosSizeAndCustomerNameValidationTests(TestCase):
    """POS payload validation is strict and leaves no partial order behind."""

    def setUp(self):
        self.cashier = CustomUser.objects.create_user(
            username='pos_frontend_cashier', password=PASSWORD, role='cashier',
            email=unique_email(),
        )
        establish_otp_proof(self.client, self.cashier)
        self.category = Category.objects.create(
            name='Drinks', slug='drinks-frontend-corrections',
        )
        self.plain = Product.objects.create(
            category=self.category, name='Brewed Coffee', price='60.00',
            stock_quantity=50, inventory_tracking_mode='legacy',
        )
        self.sized = Product.objects.create(
            category=self.category, name='Sized Latte', price='70.00',
            has_sizes=True, price_medium='80.00', price_large='90.00',
            stock_quantity=50, inventory_tracking_mode='legacy',
        )

    def _post(self, *, items=None, **overrides):
        payload = {
            'customer_name': 'Walk-in Customer',
            'order_type': 'dine_in',
            'items': items if items is not None else [{
                'product_id': self.plain.pk,
                'size': 'none',
                'quantity': 1,
            }],
        }
        payload.update(overrides)
        return self.client.post(
            POS_URL, json.dumps(payload), content_type='application/json',
        )

    def _assert_rejected_without_order(self, response):
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertFalse(body['success'])
        self.assertIn('error', body)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        return body

    def test_valid_configured_sizes_are_accepted(self):
        for size, expected_price in (
            ('none', Decimal('70.00')),
            ('medium', Decimal('80.00')),
            ('large', Decimal('90.00')),
        ):
            with self.subTest(size=size):
                response = self._post(items=[{
                    'product_id': self.sized.pk,
                    'size': size,
                    'quantity': 1,
                }])
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertTrue(body['success'])
                order = Order.objects.get(pk=body['order_id'])
                item = order.items.get()
                self.assertEqual(item.size, size)
                self.assertEqual(item.unit_price, expected_price)

    def test_unsupported_size_is_rejected(self):
        body = self._assert_rejected_without_order(self._post(items=[{
            'product_id': self.plain.pk,
            'size': 'large',
            'quantity': 1,
        }]))
        self.assertIn('unsupported size', body['error'])

    def test_invalid_size_types_are_rejected(self):
        for value in ([], {}, 1, 1.5, True, None):
            with self.subTest(value=repr(value)):
                response = self._post(items=[{
                    'product_id': self.plain.pk,
                    'size': value,
                    'quantity': 1,
                }])
                body = self._assert_rejected_without_order(response)
                self.assertIn('invalid size', body['error'])

        # Stock was never touched by any rejected request.
        self.plain.refresh_from_db()
        self.assertEqual(self.plain.stock_quantity, 50)

    def test_unknown_product_is_rejected(self):
        response = self._post(items=[{
            'product_id': 999999,
            'size': 'none',
            'quantity': 1,
        }])
        body = self._assert_rejected_without_order(response)
        self.assertIn('unknown product_id', body['error'])

    def test_valid_customer_names_are_accepted(self):
        response = self._post(customer_name='Maria Santos')
        self.assertEqual(response.status_code, 200)
        order = Order.objects.get()
        self.assertEqual(order.customer_name, 'Maria Santos')

    def test_missing_customer_name_uses_existing_default(self):
        response = self.client.post(
            POS_URL,
            json.dumps({
                'order_type': 'dine_in',
                'items': [{
                    'product_id': self.plain.pk,
                    'size': 'none',
                    'quantity': 1,
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Order.objects.get().customer_name, 'Walk-in Customer')

    def test_blank_customer_name_keeps_existing_blank_behavior(self):
        response = self._post(customer_name='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Order.objects.get().customer_name, '')

    def test_non_string_customer_names_are_rejected(self):
        for value in (None, 123, 1.5, True, [], {}):
            with self.subTest(value=repr(value)):
                response = self._post(customer_name=value)
                body = self._assert_rejected_without_order(response)
                self.assertIn('must be a string', body['error'])

    def test_overlong_customer_name_is_rejected_not_truncated(self):
        max_length = Order._meta.get_field('customer_name').max_length
        response = self._post(customer_name='A' * (max_length + 1))
        body = self._assert_rejected_without_order(response)
        self.assertIn(str(max_length), body['error'])

    def test_customer_name_at_model_limit_is_accepted(self):
        max_length = Order._meta.get_field('customer_name').max_length
        response = self._post(customer_name='A' * max_length)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(Order.objects.get().customer_name), max_length)

    def test_rejected_size_does_not_consume_the_idempotency_token(self):
        token = 'rejected-size-token'
        rejected = self._post(
            request_token=token,
            items=[{
                'product_id': self.plain.pk,
                'size': 'large',
                'quantity': 1,
            }],
        )
        self._assert_rejected_without_order(rejected)

        accepted = self._post(
            request_token=token,
            items=[{
                'product_id': self.plain.pk,
                'size': 'none',
                'quantity': 1,
            }],
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.json()['success'])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderItem.objects.count(), 1)
