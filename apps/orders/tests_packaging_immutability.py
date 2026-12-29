"""Regression tests: historical packaging fees are immutable.

The takeout packaging fee is charged from a per-line snapshot
(``OrderItem.packaging_fee_unit``). These tests pin the rules that keep an
order's historical charge stable:

1. New lines snapshot the product's current fee.
2. Changing a product's fee never changes a placed line's snapshot.
3. Saving an existing legacy line (NULL snapshot) never writes today's fee.
4. Recalculating a legacy order never reads the current product fee.
5. Recalculating a legacy order never reads PACKAGING_FEE_PER_ITEM.
6. An admin inline save cannot alter a historical fee.
7. A legacy line whose product was deleted keeps the order's stored charge.
8. Mixed legacy + new lines keep the stored order-level fee.
9. New orders still calculate fees from snapshots.
10. Receipts render the stored fee after a product fee change.

"Legacy" means a row saved before the product-level fee existed: it has a
NULL ``packaging_fee_unit``. A plain ``objects.create`` now stamps a
snapshot, so these tests reproduce the NULL state with a queryset update,
which is exactly the state migration 0029 left real historical rows in.

All tests use Django's isolated test database.
"""

import itertools
from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.dashboard.models import SystemSetting
from apps.menu.models import Category, Product
from apps.orders.admin import OrderItemInline
from apps.orders.models import Order, OrderItem
from apps.orders.services import (
    calculate_packaging_fee,
    create_order_item,
)

FEE = Decimal('6.00')
NEW_FEE = Decimal('10.00')
ZERO = Decimal('0.00')
PASSWORD = 'packaging-immutability-pass'

_counter = itertools.count(1)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _category():
    label = f'Pack Fee Cat {next(_counter)}'
    return Category.objects.create(
        name=label, slug=label.lower().replace(' ', '-'),
    )


def _product(name='Pack Fee Item', fee=FEE, price=Decimal('50.00')):
    return Product.objects.create(
        category=_category(),
        name=name,
        price=price,
        stock_quantity=100,
        takeout_packaging_fee=fee,
    )


def _order(order_type='takeout', stored_fee=ZERO):
    return Order.objects.create(
        customer_name='Pack Fee Customer',
        order_type=order_type,
        packaging_fee=stored_fee,
        subtotal=Decimal('100.00'),
        total=Decimal('100.00') + stored_fee,
    )


def _legacy_line(order, product, quantity=2):
    """Create a line, then force it into the pre-snapshot legacy state."""
    item = OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        category_name=product.category.name,
        packaging_eligible=True,
        size='none',
        quantity=quantity,
        unit_price=Decimal('50.00'),
        subtotal=Decimal('50.00') * quantity,
    )
    OrderItem.objects.filter(pk=item.pk).update(
        packaging_fee_unit=None, packaging_eligible=True,
    )
    item.refresh_from_db()
    return item


def _superuser(username='pack_fee_root'):
    return get_user_model().objects.create_superuser(
        username=username, password=PASSWORD, role='admin',
        email=unique_email(),
    )


def _order_payload(order, **overrides):
    data = {
        'customer_name': order.customer_name,
        'customer_phone': order.customer_phone,
        'table_number': order.table_number,
        'order_type': order.order_type,
        'status': order.status,
        'notes': order.notes,
        'subtotal': str(order.subtotal),
        'discount': str(order.discount),
        'packaging_fee': str(order.packaging_fee),
        'total': str(order.total),
        'payment_method': order.payment_method,
        'amount_paid': str(order.amount_paid),
        'change_amount': str(order.change_amount),
        'gcash_status': order.gcash_status,
        'gcash_reference': order.gcash_reference,
        'gcash_notes': order.gcash_notes,
        'queue_number': order.queue_number if order.queue_number is not None else '',
    }
    if order.is_paid:
        data['is_paid'] = 'on'
    data.update(overrides)
    return data


def _inline_payload(order, items, **overrides):
    data = {
        'items-TOTAL_FORMS': str(len(items)),
        'items-INITIAL_FORMS': str(len(items)),
        'items-MIN_NUM_FORMS': '0',
        'items-MAX_NUM_FORMS': '1000',
    }
    for index, item in enumerate(items):
        data[f'items-{index}-id'] = str(item.pk)
        data[f'items-{index}-order'] = str(order.pk)
    data.update(overrides)
    return data


def _admin_request(user):
    request = RequestFactory().get('/admin/orders/order/')
    request.user = user
    return request


# ═════════════════════════════════════════════════════════════════════════════
# 1 & 2. Snapshot on creation, stable afterwards
# ═════════════════════════════════════════════════════════════════════════════

class NewLineSnapshotTests(TestCase):
    def test_new_line_snapshots_the_product_fee(self):
        product = _product(fee=FEE)
        order = _order()
        item = create_order_item(order, product, 'none', 3)
        self.assertEqual(item.packaging_fee_unit, FEE)
        self.assertTrue(item.packaging_eligible)

    def test_new_line_with_zero_fee_snapshots_zero(self):
        product = _product(fee=ZERO)
        order = _order()
        item = create_order_item(order, product, 'none', 1)
        self.assertEqual(item.packaging_fee_unit, ZERO)
        self.assertFalse(item.packaging_eligible)

    def test_product_fee_change_does_not_change_existing_snapshot(self):
        product = _product(fee=FEE)
        order = _order()
        item = create_order_item(order, product, 'none', 1)
        order.calculate_total()

        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])

        item.refresh_from_db()
        self.assertEqual(item.packaging_fee_unit, FEE)
        self.assertEqual(calculate_packaging_fee(order), FEE)

    def test_editing_quantity_keeps_the_fee_snapshot(self):
        product = _product(fee=FEE)
        order = _order()
        item = create_order_item(order, product, 'none', 1)

        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])

        item.quantity = 4
        item.save(update_fields=['quantity'])

        item.refresh_from_db()
        self.assertEqual(item.packaging_fee_unit, FEE)


# ═════════════════════════════════════════════════════════════════════════════
# 3. Saving a legacy line must not stamp today's fee
# ═════════════════════════════════════════════════════════════════════════════

class LegacyLineSaveTests(TestCase):
    def test_save_does_not_assign_todays_product_fee(self):
        product = _product(fee=FEE)
        order = _order(stored_fee=Decimal('12.00'))
        item = _legacy_line(order, product)
        self.assertIsNone(item.packaging_fee_unit)

        # A product fee change after placement must not reach the line.
        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])

        item.quantity = 3
        item.save()

        item.refresh_from_db()
        self.assertIsNone(
            item.packaging_fee_unit,
            'Saving a legacy line must not write the current product fee',
        )

    def test_save_does_not_backfill_blank_category_on_legacy_row(self):
        product = _product(fee=FEE)
        order = _order(stored_fee=Decimal('6.00'))
        item = _legacy_line(order, product)
        OrderItem.objects.filter(pk=item.pk).update(category_name='')

        item.refresh_from_db()
        item.notes = 'edited'
        item.save()

        item.refresh_from_db()
        self.assertEqual(item.category_name, '')
        self.assertIsNone(item.packaging_fee_unit)

    def test_existing_snapshot_is_never_overwritten_by_save(self):
        product = _product(fee=FEE)
        order = _order()
        item = create_order_item(order, product, 'none', 1)

        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])
        item.packaging_fee_unit = NEW_FEE  # deliberate in-memory change
        item.save()

        item.refresh_from_db()
        self.assertEqual(
            item.packaging_fee_unit, NEW_FEE,
            'save() must not itself rewrite the snapshot value',
        )


# ═════════════════════════════════════════════════════════════════════════════
# 4 & 5. Recalculation never reads live pricing data
# ═════════════════════════════════════════════════════════════════════════════

class LegacyRecalculationTests(TestCase):
    def test_recalculation_ignores_current_product_fee(self):
        product = _product(fee=FEE)
        order = _order(stored_fee=Decimal('12.00'))
        _legacy_line(order, product, quantity=2)

        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, Decimal('12.00'))

    def test_recalculation_ignores_current_global_setting(self):
        product = _product(fee=FEE)
        order = _order(stored_fee=Decimal('12.00'))
        _legacy_line(order, product, quantity=2)

        SystemSetting.objects.update_or_create(
            key='PACKAGING_FEE_PER_ITEM', defaults={'value': '99.00'},
        )

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, Decimal('12.00'))

    def test_recalculation_keeps_dine_in_at_zero(self):
        product = _product(fee=FEE)
        order = _order(order_type='dine_in', stored_fee=ZERO)
        _legacy_line(order, product, quantity=1)

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, ZERO)

    def test_recalculation_does_not_use_product_fee_when_product_is_deleted(self):
        product = _product(fee=FEE)
        order = _order(stored_fee=Decimal('12.00'))
        item = _legacy_line(order, product, quantity=2)

        # Simulate a deleted product (FK is SET_NULL) without touching
        # unrelated history.
        OrderItem.objects.filter(pk=item.pk).update(product=None)

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(
            order.packaging_fee, Decimal('12.00'),
            'A deleted product must not make an old packaging fee disappear',
        )


# ═════════════════════════════════════════════════════════════════════════════
# 8. Mixed legacy + new lines
# ═════════════════════════════════════════════════════════════════════════════

class MixedLineOrderTests(TestCase):
    def test_mixed_order_keeps_stored_fee(self):
        legacy_product = _product(fee=FEE, name='Legacy Item')
        new_product = _product(fee=FEE, name='New Item')

        order = _order(stored_fee=Decimal('18.00'))
        _legacy_line(order, legacy_product, quantity=2)
        create_order_item(order, new_product, 'none', 1)

        new_product.takeout_packaging_fee = NEW_FEE
        new_product.save(update_fields=['takeout_packaging_fee'])

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, Decimal('18.00'))

    def test_snapshot_only_order_uses_all_snapshots(self):
        first = _product(fee=FEE, name='Meal A')
        second = _product(fee=Decimal('2.00'), name='Drink B')
        order = _order(stored_fee=ZERO)
        create_order_item(order, first, 'none', 2)
        create_order_item(order, second, 'none', 1)

        order.calculate_total()
        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, Decimal('14.00'))
        self.assertEqual(order.total, order.subtotal + Decimal('14.00'))


# ═════════════════════════════════════════════════════════════════════════════
# 6. Admin inline save
# ═════════════════════════════════════════════════════════════════════════════

class AdminInlineProtectionTests(TestCase):
    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)
        self.product = _product(fee=FEE)
        self.order = _order(order_type='takeout', stored_fee=Decimal('12.00'))
        self.order.status = 'preparing'
        self.order.save(update_fields=['status'])
        self.item = _legacy_line(self.order, self.product, quantity=2)
        self.url = reverse('admin:orders_order_change', args=[self.order.pk])

    def test_fee_snapshot_is_read_only_in_inline_form(self):
        inline = OrderItemInline(Order, AdminSite())
        request = _admin_request(self.root)
        self.assertIn(
            'packaging_fee_unit',
            inline.get_readonly_fields(request, self.order),
        )
        formset = inline.get_formset(request, obj=self.order)
        self.assertNotIn('packaging_fee_unit', formset.form.base_fields)

    def test_inline_post_cannot_change_a_legacy_fee(self):
        response = self.client.post(
            self.url,
            _order_payload(
                self.order, customer_name='Pack Fee Renamed',
            ) | _inline_payload(
                self.order,
                [self.item],
                **{'items-0-packaging_fee_unit': '99.00'},
            ),
        )

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.packaging_fee_unit)
        self.order.refresh_from_db()
        self.assertEqual(self.order.packaging_fee, Decimal('12.00'))
        # The parent form still saved, proving the POST was accepted.
        self.assertEqual(self.order.customer_name, 'Pack Fee Renamed')

    def test_inline_post_cannot_change_a_snapshot_fee(self):
        new_product = _product(fee=FEE, name='Snapshot Item')
        snap_item = create_order_item(self.order, new_product, 'none', 1)
        self.order.refresh_from_db()

        response = self.client.post(
            self.url,
            _order_payload(self.order) | _inline_payload(
                self.order,
                [self.item, snap_item],
                **{'items-1-packaging_fee_unit': '99.00'},
            ),
        )

        self.assertEqual(response.status_code, 302)
        snap_item.refresh_from_db()
        self.assertEqual(snap_item.packaging_fee_unit, FEE)


# ═════════════════════════════════════════════════════════════════════════════
# 10. Receipt uses stored data
# ═════════════════════════════════════════════════════════════════════════════

class ReceiptStabilityTests(TestCase):
    def test_receipt_shows_the_charged_fee_after_a_fee_change(self):
        product = _product(fee=FEE)
        order = _order(order_type='takeout', stored_fee=ZERO)
        create_order_item(order, product, 'none', 2)
        order.calculate_total()
        order.is_paid = True
        order.save(update_fields=['is_paid'])

        product.takeout_packaging_fee = NEW_FEE
        product.save(update_fields=['takeout_packaging_fee'])

        response = self.client.get(
            reverse('orders:customer_receipt', args=[order.tracking_token]),
        )
        self.assertEqual(response.status_code, 200)
        # ₱6.00 x 2 units = ₱12.00, the amount actually charged.
        self.assertContains(response, '12.00')
