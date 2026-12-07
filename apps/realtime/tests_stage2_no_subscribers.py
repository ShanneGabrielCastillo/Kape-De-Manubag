"""Stage 2 correction: signals must do no realtime work without subscribers.

Polling is the production delivery path and no runtime consumer subscribes to
the in-memory broker, so the receivers short-circuit before building payloads
or running availability queries. These tests pin both halves of that contract:

* no subscriber -> no payload computation, no publish;
* subscriber present -> the previous publish-after-commit behaviour is kept.
"""
from decimal import Decimal
from queue import Empty
from unittest import mock

from django.db import transaction
from django.test import TestCase

from apps.inventory.models import IngredientMovementLog, InventoryItem
from apps.menu.models import Category, Product
from apps.orders.models import Order
from apps.realtime import broker


class ProductSaveCommitTests(TestCase):
    """Product events are published only after the save transaction commits."""

    def setUp(self):
        self.assertEqual(broker.subscriber_count(), 0)
        self.category = Category.objects.create(
            name='Drinks', slug='drinks-product-commit',
        )
        self.product = Product.objects.create(
            category=self.category, name='Latte', price='60.00',
            stock_quantity=5, inventory_tracking_mode='legacy',
        )
        self.q = broker.subscribe()

    def tearDown(self):
        broker.unsubscribe(self.q)

    def _drain_inventory_events(self):
        events = []
        while True:
            try:
                event = self.q.get_nowait()
            except Empty:
                break
            if event['event'] == 'inventory_changed':
                events.append(event)
        return events

    def test_committed_product_save_publishes_expected_event(self):
        self.product.name = 'Latte Updated'
        with self.captureOnCommitCallbacks(execute=True):
            self.product.save(update_fields=['name'])

        events = self._drain_inventory_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['data']['product_id'], self.product.pk)
        self.assertEqual(events[0]['data']['product_name'], 'Latte Updated')

    def test_rolled_back_product_save_publishes_nothing(self):
        self.product.name = 'Never Committed'
        with self.captureOnCommitCallbacks(execute=False):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    self.product.save(update_fields=['name'])
                    raise RuntimeError('force rollback')

        self.assertEqual(self._drain_inventory_events(), [])


class IngredientNoSubscriberShortCircuitTests(TestCase):
    """A ledger write with no subscriber does no payload/publish work."""

    def test_ingredient_movement_skips_lookups_and_publish(self):
        self.assertEqual(broker.subscriber_count(), 0)
        item = InventoryItem.objects.create(
            name='No Subscriber Beans', item_type='ingredient', base_unit='g',
            on_hand_quantity=Decimal('10.000'),
        )
        with mock.patch(
            'apps.realtime.signals._ingredient_products_using',
        ) as affected, mock.patch(
            'apps.realtime.signals.publish',
        ) as publish:
            IngredientMovementLog.record(
                inventory_item=item,
                movement_type=IngredientMovementLog.MOVEMENT_WASTAGE,
                on_hand_delta=Decimal('-1.000'),
                reserved_delta=Decimal('0.000'),
                on_hand_before=item.on_hand_quantity,
                reserved_before=item.reserved_quantity,
                note='no-subscriber regression',
            )
        affected.assert_not_called()
        publish.assert_not_called()


class NoSubscriberShortCircuitTests(TestCase):
    def setUp(self):
        # These tests rely on the real broker having no subscribers; every
        # test module that subscribes also unsubscribes in tearDown.
        self.assertEqual(broker.subscriber_count(), 0)
        self.category = Category.objects.create(
            name='Drinks', slug='drinks-no-subscribers',
        )
        self.product = Product.objects.create(
            category=self.category, name='Americano', price='50.00',
            stock_quantity=5, inventory_tracking_mode='legacy',
        )

    def test_product_save_skips_the_availability_payload_without_subscribers(self):
        self.product.name = 'Americano Updated'
        with mock.patch(
            'apps.realtime.signals._inventory_changed_payload',
        ) as payload, mock.patch('apps.realtime.signals.publish') as publish:
            self.product.save(update_fields=['name'])
        payload.assert_not_called()
        publish.assert_not_called()

    def test_order_save_registers_no_publish_without_subscribers(self):
        order = Order.objects.create(
            customer_name='No Subscriber',
            order_type='dine_in',
            status='awaiting_payment',
        )
        order.notes = 'changed'
        with mock.patch('apps.realtime.signals.publish') as publish:
            order.save(update_fields=['notes'])
        publish.assert_not_called()

    def test_order_save_still_publishes_after_commit_with_a_subscriber(self):
        order = Order.objects.create(
            customer_name='With Subscriber',
            order_type='dine_in',
            status='awaiting_payment',
        )
        q = broker.subscribe()
        try:
            order.notes = 'changed'
            with mock.patch('apps.realtime.signals.publish') as publish:
                with self.captureOnCommitCallbacks(execute=True):
                    order.save(update_fields=['notes'])
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[0], 'status_changed')
        finally:
            broker.unsubscribe(q)
