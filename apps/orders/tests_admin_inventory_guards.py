"""
Regression tests for audit finding C-4 — admin order mutation protection.

Two fields decide which inventory ledger settled an order and whether legacy
stock is currently deducted:

* ``OrderItem.inventory_mode`` — placement-time snapshot of the ledger used for
  the line. Cancellation and restoration select lines by this value.
* ``Order.stock_deducted`` — idempotency flag for legacy restoration.

Both are written only by the inventory services. These tests prove the Django
Admin cannot change them after order creation, while ordinary metadata and
status management still work, and the inline formset cannot add or remove
lines on a placed order.

All tests use Django's isolated test database.
"""

from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product
from apps.orders.admin import OrderAdmin, OrderItemInline
from apps.orders.models import Order, OrderItem

PASSWORD = 'order-inv-guard-pass'


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _superuser(username='order_inv_guard_root'):
    return get_user_model().objects.create_superuser(
        username=username, password=PASSWORD, role='admin',
        email=unique_email(),
    )


def _category(name='Order Guard Drinks'):
    return Category.objects.create(name=name, slug=name.lower().replace(' ', '-'))


def _product(category, *, name='Guard Latte', mode=Product.INVENTORY_TRACKING_LEGACY):
    return Product.objects.create(
        category=category,
        name=name,
        price=Decimal('60.00'),
        stock_quantity=100,
        inventory_tracking_mode=mode,
    )


def _order(*, status='preparing', stock_deducted=False, is_paid=True):
    order = Order.objects.create(
        customer_name='Guard Customer',
        order_type='dine_in',
        status=status,
        is_paid=is_paid,
        subtotal=Decimal('120.00'),
        total=Decimal('120.00'),
        amount_paid=Decimal('120.00'),
    )
    if stock_deducted:
        order.stock_deducted = True
        order.save(update_fields=['stock_deducted'])
    return order


def _item(order, product, *, mode=OrderItem.INVENTORY_MODE_LEGACY, quantity=2):
    return OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        category_name=product.category.name,
        packaging_eligible=False,
        size='none',
        quantity=quantity,
        unit_price=Decimal('60.00'),
        subtotal=Decimal('120.00'),
        inventory_mode=mode,
    )


def _order_payload(order, **overrides):
    """A complete, valid admin change-form payload for the given order."""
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
        'request_token': order.request_token or '',
        'tracking_token': order.tracking_token or '',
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
# 1. OrderItem.inventory_mode
# ═════════════════════════════════════════════════════════════════════════════

class OrderItemInventoryModeAdminTests(TestCase):
    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)
        self.category = _category()
        self.product = _product(self.category)
        self.order = _order(stock_deducted=True)
        self.item = _item(self.order, self.product)
        self.url = reverse('admin:orders_order_change', args=[self.order.pk])

    def test_inventory_mode_is_read_only_in_inline_form(self):
        inline = OrderItemInline(Order, AdminSite())
        request = _admin_request(self.root)

        self.assertIn(
            'inventory_mode',
            inline.get_readonly_fields(request, self.order),
        )
        formset = inline.get_formset(request, obj=self.order)
        self.assertNotIn('inventory_mode', formset.form.base_fields)

    def test_crafted_inline_post_cannot_change_inventory_mode(self):
        response = self.client.post(
            self.url,
            _order_payload(
                self.order,
                customer_name='Guard Customer Renamed',
            ) | _inline_payload(
                self.order,
                [self.item],
                **{'items-0-inventory_mode': 'ingredient'},
            ),
        )

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(
            self.item.inventory_mode, OrderItem.INVENTORY_MODE_LEGACY)
        self.order.refresh_from_db()
        # The parent form did save, proving the POST was accepted.
        self.assertEqual(self.order.customer_name, 'Guard Customer Renamed')
        self.assertTrue(self.order.stock_deducted)

    def test_crafted_inline_post_cannot_delete_a_line(self):
        response = self.client.post(
            self.url,
            _order_payload(self.order) | _inline_payload(
                self.order, [self.item], **{'items-0-DELETE': 'on'},
            ),
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(OrderItem.objects.filter(order=self.order).count(), 1)

    def test_crafted_inline_post_cannot_add_a_line(self):
        extra = _inline_payload(
            self.order,
            [self.item],
            **{
                'items-TOTAL_FORMS': '2',
                'items-1-id': '',
                'items-1-order': str(self.order.pk),
                'items-1-inventory_mode': 'legacy',
            },
        )
        response = self.client.post(self.url, _order_payload(self.order) | extra)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(OrderItem.objects.filter(order=self.order).count(), 1)

    def test_terminal_order_post_cannot_change_inventory_mode(self):
        terminal = _order(status='completed', stock_deducted=True)
        terminal_item = _item(terminal, self.product)
        url = reverse('admin:orders_order_change', args=[terminal.pk])

        response = self.client.post(
            url,
            _order_payload(
                terminal,
                customer_name='Should Not Change',
            ) | _inline_payload(
                terminal,
                [terminal_item],
                **{'items-0-inventory_mode': 'ingredient'},
            ),
        )

        self.assertEqual(response.status_code, 302)
        terminal_item.refresh_from_db()
        terminal.refresh_from_db()
        self.assertEqual(
            terminal_item.inventory_mode, OrderItem.INVENTORY_MODE_LEGACY)
        self.assertEqual(terminal.customer_name, 'Guard Customer')
        self.assertTrue(terminal.stock_deducted)


# ═════════════════════════════════════════════════════════════════════════════
# 2. Order.stock_deducted
# ═════════════════════════════════════════════════════════════════════════════

class OrderStockDeductedAdminTests(TestCase):
    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)
        self.category = _category('Order Guard Stock')

    def _change_url(self, order):
        return reverse('admin:orders_order_change', args=[order.pk])

    def test_stock_deducted_is_read_only_in_admin_form(self):
        order = _order(stock_deducted=True)
        model_admin = OrderAdmin(Order, AdminSite())
        request = _admin_request(self.root)

        self.assertIn(
            'stock_deducted',
            model_admin.get_readonly_fields(request, order),
        )
        form_class = model_admin.get_form(request, obj=order)
        self.assertNotIn('stock_deducted', form_class.base_fields)

    def test_crafted_post_cannot_clear_stock_deducted(self):
        order = _order(stock_deducted=True)
        product = _product(self.category)
        item = _item(order, product)

        response = self.client.post(
            self._change_url(order),
            _order_payload(
                order,
                customer_name='Stock Guard Renamed',
            ) | _inline_payload(order, [item]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertTrue(order.stock_deducted)
        self.assertEqual(order.customer_name, 'Stock Guard Renamed')

    def test_crafted_post_cannot_set_stock_deducted(self):
        order = _order(stock_deducted=False)
        product = _product(self.category, name='Guard Ingredient Latte',
                           mode=Product.INVENTORY_TRACKING_INGREDIENT)
        item = _item(order, product, mode=OrderItem.INVENTORY_MODE_INGREDIENT)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, stock_deducted='on')
            | _inline_payload(order, [item]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertFalse(order.stock_deducted)

    def test_permitted_metadata_still_saves(self):
        order = _order(status='preparing', stock_deducted=True)
        product = _product(self.category, name='Guard Metadata Latte')
        item = _item(order, product)

        response = self.client.post(
            self._change_url(order),
            _order_payload(
                order,
                customer_name='Metadata Customer',
                notes='Allergy note.',
                table_number='12',
            ) | _inline_payload(order, [item]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.customer_name, 'Metadata Customer')
        self.assertEqual(order.notes, 'Allergy note.')
        self.assertEqual(order.table_number, '12')
        self.assertEqual(order.status, 'preparing')
        self.assertTrue(order.stock_deducted)

    def test_legitimate_status_transition_still_works(self):
        order = _order(status='awaiting_payment', is_paid=True)
        product = _product(self.category, name='Guard Status Latte')
        item = _item(order, product)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='preparing')
            | _inline_payload(order, [item]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertFalse(order.stock_deducted)
        self.assertEqual(
            item.inventory_mode, OrderItem.INVENTORY_MODE_LEGACY)

    def test_direct_cancellation_is_still_blocked(self):
        order = _order(status='preparing', stock_deducted=True)
        product = _product(self.category, name='Guard Cancel Latte')
        item = _item(order, product)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='cancelled')
            | _inline_payload(order, [item]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        self.assertTrue(order.stock_deducted)

    def test_admin_delete_paths_cannot_remove_orders(self):
        order = _order()

        delete_response = self.client.post(
            reverse('admin:orders_order_delete', args=[order.pk]),
            {'post': 'yes'},
        )
        self.assertEqual(delete_response.status_code, 403)

        bulk_response = self.client.post(
            reverse('admin:orders_order_changelist'),
            {
                'action': 'delete_selected',
                '_selected_action': [str(order.pk)],
            },
        )
        self.assertIn(bulk_response.status_code, (200, 302))
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_admin_exposes_no_custom_actions(self):
        # The only mutating custom admin path is the intermediate cancellation
        # view, which calls on_status_changed(); it is not a bulk action.
        self.assertFalse(OrderAdmin.actions)


# ═════════════════════════════════════════════════════════════════════════════
# 3. Admin order creation — disabled
# ═════════════════════════════════════════════════════════════════════════════

class OrderAdminCreationDisabledTests(TestCase):
    """Orders must be created through checkout/POS, not the Admin add form.

    The add view is the only Admin path that can insert a new Order.  It must
    reject both GET and crafted POST requests, while existing change pages
    remain fully accessible.
    """

    def setUp(self):
        self.root = _superuser('order_create_guard_root')
        establish_otp_proof(self.client, self.root)

    def test_add_page_is_forbidden(self):
        response = self.client.get(reverse('admin:orders_order_add'))

        self.assertEqual(response.status_code, 403)

    def test_crafted_add_post_creates_no_order(self):
        count_before = Order.objects.count()

        response = self.client.post(
            reverse('admin:orders_order_add'),
            {
                'customer_name': 'Crafted Admin Order',
                'order_type': 'dine_in',
                'status': 'awaiting_payment',
                'subtotal': '0.00',
                'discount': '0.00',
                'packaging_fee': '0.00',
                'total': '0.00',
                'amount_paid': '0.00',
                'change_amount': '0.00',
                'gcash_status': 'none',
                'gcash_reference': '',
                'gcash_notes': '',
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Order.objects.count(), count_before)
        self.assertFalse(Order.objects.filter(customer_name='Crafted Admin Order').exists())

    def test_change_page_remains_accessible(self):
        order = _order(status='preparing')

        response = self.client.get(
            reverse('admin:orders_order_change', args=[order.pk]))

        self.assertEqual(response.status_code, 200)

    def test_changelist_has_no_add_control(self):
        response = self.client.get(reverse('admin:orders_order_changelist'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, reverse('admin:orders_order_add'))


# ═════════════════════════════════════════════════════════════════════════════
# 4. Order tokens — read-only in Admin
# ═════════════════════════════════════════════════════════════════════════════

class OrderAdminTokenProtectionTests(TestCase):
    """request_token and tracking_token must never be altered through Admin.

    request_token is the idempotency key for order placement; tracking_token is
    the customer's bearer credential for tracking, payment, and receipts.
    """

    def setUp(self):
        self.root = _superuser('order_token_guard_root')
        establish_otp_proof(self.client, self.root)

    def _token_order(self, status='preparing', is_paid=True):
        order = _order(status=status, is_paid=is_paid)
        order.request_token = f'guard-request-token-{order.pk}'
        order.save(update_fields=['request_token'])
        order.refresh_from_db()
        return order

    def test_tokens_are_read_only_in_active_order_form(self):
        order = self._token_order()
        model_admin = OrderAdmin(Order, AdminSite())
        request = _admin_request(self.root)

        readonly = model_admin.get_readonly_fields(request, order)
        self.assertIn('request_token', readonly)
        self.assertIn('tracking_token', readonly)

        form_class = model_admin.get_form(request, obj=order)
        self.assertNotIn('request_token', form_class.base_fields)
        self.assertNotIn('tracking_token', form_class.base_fields)

    def test_crafted_post_cannot_change_active_order_tokens(self):
        order = self._token_order(status='preparing')
        original_request_token = order.request_token
        original_tracking_token = order.tracking_token

        response = self.client.post(
            reverse('admin:orders_order_change', args=[order.pk]),
            _order_payload(
                order,
                customer_name='Token Guard Renamed',
                request_token='forged-request-token',
                tracking_token='forged-tracking-token',
            ) | _inline_payload(order, []),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.request_token, original_request_token)
        self.assertEqual(order.tracking_token, original_tracking_token)
        # A permitted descriptive edit in the same POST still saved.
        self.assertEqual(order.customer_name, 'Token Guard Renamed')

    def test_crafted_post_cannot_change_terminal_order_tracking_token(self):
        for status in ('completed', 'cancelled'):
            with self.subTest(status=status):
                order = self._token_order(
                    status=status, is_paid=(status == 'completed'))
                original_request_token = order.request_token
                original_tracking_token = order.tracking_token

                response = self.client.post(
                    reverse('admin:orders_order_change', args=[order.pk]),
                    _order_payload(
                        order,
                        request_token='forged-request-token',
                        tracking_token='forged-tracking-token',
                    ) | _inline_payload(order, []),
                )

                self.assertEqual(response.status_code, 302)
                order.refresh_from_db()
                self.assertEqual(order.tracking_token, original_tracking_token)
                self.assertEqual(order.request_token, original_request_token)


# ═════════════════════════════════════════════════════════════════════════════
# 5. Task 1 — save_model error-message visibility
#
# Before the fix, blocked branches (direct cancellation, invalid transition)
# set error_message but returned before message_user() was called.  These
# tests verify the error message is now surfaced in the admin response.
# ═════════════════════════════════════════════════════════════════════════════

class SaveModelErrorMessagingTests(TestCase):
    """Admin error messages must appear when status transitions are blocked.

    Django's test client exposes admin messages through response.context or
    via the follow=True redirect chain.  We follow the redirect so the message
    store is flushed and verifiable in the final response.
    """

    def setUp(self):
        self.root = _superuser('save_model_msg_root')
        establish_otp_proof(self.client, self.root)
        self.category = _category('Save Model Msg Drinks')

    def _change_url(self, order):
        return reverse('admin:orders_order_change', args=[order.pk])

    def _product(self, name='Msg Latte'):
        return _product(self.category, name=name)

    # ── Direct cancellation ───────────────────────────────────────────────────

    def test_blocked_cancellation_shows_admin_error_message(self):
        """Attempting to cancel via the change form must display an error."""
        order = _order(status='preparing', stock_deducted=True)
        prod = self._product('Cancel Msg Latte')
        item = _item(order, prod)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='cancelled')
            | _inline_payload(order, [item]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        messages = list(response.context['messages'])
        error_texts = [str(m) for m in messages if m.level_tag == 'error']
        self.assertTrue(
            any('cancellation' in t.lower() or 'cancel' in t.lower()
                for t in error_texts),
            f'Expected a cancellation error message, got: {error_texts}',
        )

    def test_blocked_cancellation_does_not_persist(self):
        """Status must remain unchanged when direct cancellation is blocked."""
        order = _order(status='preparing', stock_deducted=True)
        prod = self._product('Cancel No Persist Latte')
        item = _item(order, prod)

        self.client.post(
            self._change_url(order),
            _order_payload(order, status='cancelled')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')

    # ── Invalid (non-cancel) status transition ────────────────────────────────

    def test_invalid_transition_shows_admin_error_message(self):
        """An invalid status jump (ready → awaiting_payment) must show an error."""
        order = _order(status='ready', is_paid=True)
        prod = self._product('Invalid Trans Latte')
        item = _item(order, prod)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='awaiting_payment')
            | _inline_payload(order, [item]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        messages = list(response.context['messages'])
        error_texts = [str(m) for m in messages if m.level_tag == 'error']
        self.assertTrue(
            any('status' in t.lower() or 'blocked' in t.lower() or 'transition' in t.lower()
                for t in error_texts),
            f'Expected a transition-blocked error message, got: {error_texts}',
        )

    def test_invalid_transition_does_not_persist(self):
        """Status must remain unchanged when an invalid transition is blocked."""
        order = _order(status='ready', is_paid=True)
        prod = self._product('Invalid Trans No Persist Latte')
        item = _item(order, prod)

        self.client.post(
            self._change_url(order),
            _order_payload(order, status='awaiting_payment')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')

    # ── Valid transitions still work ──────────────────────────────────────────

    def test_valid_transition_awaiting_to_preparing_succeeds(self):
        """awaiting_payment → preparing is valid and must save without error."""
        order = _order(status='awaiting_payment', is_paid=True)
        prod = self._product('Valid Trans Latte')
        item = _item(order, prod)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='preparing')
            | _inline_payload(order, [item]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')
        messages = list(response.context['messages'])
        error_texts = [str(m) for m in messages if m.level_tag == 'error']
        self.assertEqual(error_texts, [],
                         f'No error expected for valid transition, got: {error_texts}')

    def test_valid_transition_preparing_to_ready_succeeds(self):
        """preparing → ready is valid and must save without error."""
        order = _order(status='preparing', is_paid=True)
        prod = self._product('Valid Trans Ready Latte')
        item = _item(order, prod)

        response = self.client.post(
            self._change_url(order),
            _order_payload(order, status='ready')
            | _inline_payload(order, [item]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')
        messages = list(response.context['messages'])
        error_texts = [str(m) for m in messages if m.level_tag == 'error']
        self.assertEqual(error_texts, [],
                         f'No error expected for valid transition, got: {error_texts}')

    # ── Existing inventory behaviour ──────────────────────────────────────────

    def test_stock_deducted_unchanged_after_blocked_cancel(self):
        """Blocking a cancellation must not alter stock_deducted."""
        order = _order(status='preparing', stock_deducted=True)
        prod = self._product('Stock Deducted Latte')
        item = _item(order, prod)

        self.client.post(
            self._change_url(order),
            _order_payload(order, status='cancelled')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertTrue(order.stock_deducted)

    def test_stock_deducted_unchanged_after_invalid_transition(self):
        """Blocking an invalid transition must not alter stock_deducted."""
        order = _order(status='ready', stock_deducted=True, is_paid=True)
        prod = self._product('Stock Deducted Invalid Latte')
        item = _item(order, prod)

        self.client.post(
            self._change_url(order),
            _order_payload(order, status='awaiting_payment')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertTrue(order.stock_deducted)


# ═════════════════════════════════════════════════════════════════════════════
# 6. Task 2 — Terminal read-only field coverage
#
# Every editable Order field must appear in _ORDER_READONLY_TERMINAL so that
# completed and cancelled orders are fully locked in Django Admin.
# ═════════════════════════════════════════════════════════════════════════════

class TerminalReadonlyFieldCoverageTests(TestCase):
    """_ORDER_READONLY_TERMINAL must cover all editable Order model fields.

    This test class verifies:
    - Completed and cancelled orders expose _ORDER_READONLY_TERMINAL as their
      readonly_fields list.
    - Each field that was added in the Task 2 fix (paid_at, gcash_status,
      gcash_reference, gcash_notes, gcash_submitted_at, gcash_verified_at,
      gcash_verified_by) is present and read-only on terminal orders.
    - Active orders are unaffected.
    - GCash proof remains read-only on all orders.
    - Existing inline restrictions remain intact.
    """

    def setUp(self):
        from django.contrib.admin.sites import AdminSite
        self.site = AdminSite()
        self.root = _superuser('terminal_ro_root')
        establish_otp_proof(self.client, self.root)
        self.category = _category('Terminal RO Drinks')

    def _model_admin(self):
        return OrderAdmin(Order, self.site)

    def _request(self):
        return _admin_request(self.root)

    # ── New fields are present in _ORDER_READONLY_TERMINAL ────────────────────

    def test_paid_at_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('paid_at', _ORDER_READONLY_TERMINAL)

    def test_gcash_status_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_status', _ORDER_READONLY_TERMINAL)

    def test_gcash_reference_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_reference', _ORDER_READONLY_TERMINAL)

    def test_gcash_notes_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_notes', _ORDER_READONLY_TERMINAL)

    def test_gcash_submitted_at_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_submitted_at', _ORDER_READONLY_TERMINAL)

    def test_gcash_verified_at_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_verified_at', _ORDER_READONLY_TERMINAL)

    def test_gcash_verified_by_in_terminal_readonly(self):
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertIn('gcash_verified_by', _ORDER_READONLY_TERMINAL)

    # ── Completed order: get_readonly_fields returns _ORDER_READONLY_TERMINAL ─

    def test_completed_order_gets_terminal_readonly_list(self):
        order = _order(status='completed')
        ma = self._model_admin()
        req = self._request()
        readonly = ma.get_readonly_fields(req, order)
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertEqual(list(readonly), _ORDER_READONLY_TERMINAL)

    def test_completed_order_gcash_fields_are_readonly(self):
        order = _order(status='completed')
        ma = self._model_admin()
        req = self._request()
        readonly = ma.get_readonly_fields(req, order)
        for field in ('paid_at', 'gcash_status', 'gcash_reference', 'gcash_notes',
                      'gcash_submitted_at', 'gcash_verified_at', 'gcash_verified_by'):
            self.assertIn(field, readonly,
                          f'Expected {field!r} to be read-only on completed order')

    # ── Cancelled order: get_readonly_fields returns _ORDER_READONLY_TERMINAL ─

    def test_cancelled_order_gets_terminal_readonly_list(self):
        order = _order(status='cancelled')
        ma = self._model_admin()
        req = self._request()
        readonly = ma.get_readonly_fields(req, order)
        from apps.orders.admin import _ORDER_READONLY_TERMINAL
        self.assertEqual(list(readonly), _ORDER_READONLY_TERMINAL)

    def test_cancelled_order_gcash_fields_are_readonly(self):
        order = _order(status='cancelled')
        ma = self._model_admin()
        req = self._request()
        readonly = ma.get_readonly_fields(req, order)
        for field in ('paid_at', 'gcash_status', 'gcash_reference', 'gcash_notes',
                      'gcash_submitted_at', 'gcash_verified_at', 'gcash_verified_by'):
            self.assertIn(field, readonly,
                          f'Expected {field!r} to be read-only on cancelled order')

    # ── Active order: not locked down to terminal list ────────────────────────

    def test_active_order_does_not_use_terminal_readonly_list(self):
        """Preparing orders must not be over-locked — they need editable status."""
        order = _order(status='preparing')
        ma = self._model_admin()
        req = self._request()
        readonly = ma.get_readonly_fields(req, order)
        from apps.orders.admin import _ORDER_READONLY_TERMINAL, _ORDER_READONLY_BASE
        self.assertEqual(list(readonly), _ORDER_READONLY_BASE)
        self.assertNotEqual(list(readonly), _ORDER_READONLY_TERMINAL)

    # ── GCash proof always read-only ──────────────────────────────────────────

    def test_gcash_proof_read_only_on_active_order(self):
        order = _order(status='preparing')
        ma = self._model_admin()
        req = self._request()
        self.assertIn('gcash_proof', ma.get_readonly_fields(req, order))

    def test_gcash_proof_read_only_on_terminal_order(self):
        for status in ('completed', 'cancelled'):
            with self.subTest(status=status):
                order = _order(status=status)
                ma = self._model_admin()
                req = self._request()
                self.assertIn('gcash_proof', ma.get_readonly_fields(req, order))

    # ── Crafted POST cannot change GCash fields on a terminal order ───────────

    def test_crafted_post_cannot_change_gcash_status_on_completed_order(self):
        prod = _product(self.category, name='Terminal GCash Latte')
        order = _order(status='completed', is_paid=True)
        item = _item(order, prod)
        url = reverse('admin:orders_order_change', args=[order.pk])

        self.client.post(
            url,
            _order_payload(order, gcash_status='verified')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'none')

    def test_crafted_post_cannot_change_gcash_reference_on_cancelled_order(self):
        prod = _product(self.category, name='Terminal GCash Ref Latte')
        order = _order(status='cancelled')
        item = _item(order, prod)
        url = reverse('admin:orders_order_change', args=[order.pk])

        self.client.post(
            url,
            _order_payload(order, gcash_reference='FORGED-REF')
            | _inline_payload(order, [item]),
        )

        order.refresh_from_db()
        self.assertEqual(order.gcash_reference, '')

    # ── Existing inline restrictions intact ───────────────────────────────────

    def test_terminal_order_inline_has_no_change_permission(self):
        order = _order(status='completed')
        inline = OrderItemInline(Order, self.site)
        req = self._request()
        self.assertFalse(inline.has_change_permission(req, order))

    def test_active_order_inline_has_change_permission(self):
        order = _order(status='preparing')
        inline = OrderItemInline(Order, self.site)
        req = self._request()
        self.assertTrue(inline.has_change_permission(req, order))
