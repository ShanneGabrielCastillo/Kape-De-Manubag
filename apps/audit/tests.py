"""
Tests for the audit trail (apps.audit).

Verifies that every significant administrative action is recorded with the
authenticated user, timestamp, action and affected object, and that:

* normal operational flows (placing orders, browsing the menu, cart
  updates) are NOT logged -- only the chosen core admin actions are,
* sensitive data (passwords) is never stored in the audit trail,
* logging failures can never break the business action (best-effort).
"""

import json
from unittest import mock

from django.db import DatabaseError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.admin import AuditLogAdmin
from apps.audit.models import AuditLog
from apps.audit.services import log_action
from apps.dashboard.models import SystemSetting
from apps.menu.models import Category, Product

PASSWORD = 'kdm-audit-pass-123'


def _create_user(username, role='admin'):
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=f'{username}@example.com',
    )


class AuditServiceTests(TestCase):
    """The log_action() service itself."""

    def test_log_action_records_user_action_timestamp_and_object(self):
        admin = _create_user('audit_svc')
        category = Category.objects.create(name='Coffee', slug='coffee')
        log_action(admin, 'category.create', category)
        entry = AuditLog.objects.get()
        self.assertEqual(entry.user, admin)
        self.assertEqual(entry.action, 'category.create')
        self.assertEqual(entry.object_type, 'category')
        self.assertEqual(entry.object_id, str(category.pk))
        self.assertIn('Coffee', entry.object_repr)
        self.assertIsNotNone(entry.created_at)

    def test_log_action_without_object_uses_explicit_values(self):
        admin = _create_user('audit_svc')
        log_action(admin, 'settings.update',
                   object_type='SystemSetting', object_repr='System Settings')
        entry = AuditLog.objects.get()
        self.assertEqual(entry.object_type, 'SystemSetting')
        self.assertEqual(entry.object_id, '')
        self.assertEqual(entry.object_repr, 'System Settings')

    def test_log_action_with_anonymous_user_stores_null_user(self):
        log_action(None, 'test.action', object_repr='x')
        entry = AuditLog.objects.get()
        self.assertIsNone(entry.user)

    def test_log_action_never_raises_when_database_fails(self):
        with mock.patch.object(
            AuditLog.objects, 'create', side_effect=DatabaseError('db down'),
        ), self.assertLogs('apps.audit', level='ERROR'):
            log_action(None, 'test.action')  # must not raise


class AuditAdminReadOnlyTests(TestCase):
    """The audit trail is append-only: the admin site cannot alter it."""

    def test_admin_permissions_are_all_read_only(self):
        from django.contrib.admin.sites import AdminSite

        admin_user = _create_user('audit_admin', 'admin')
        request = RequestFactory().get('/admin/apps/audit/auditlog/')
        request.user = admin_user
        model_admin = AuditLogAdmin(AuditLog, AdminSite())

        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(
            model_admin.has_change_permission(request, obj=AuditLog())
        )
        self.assertFalse(
            model_admin.has_delete_permission(request, obj=AuditLog())
        )


class StaffAuditTests(TestCase):
    """Staff account management is logged."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)

    def test_staff_create_is_logged_and_never_stores_password(self):
        response = self.client.post('/accounts/staff/create/', {
            'username': 'new_cashier', 'first_name': 'New', 'last_name': 'Cashier',
            'email': 'cashier@example.com', 'phone': '', 'role': 'cashier',
            'password1': 'cashier-secret-123', 'password2': 'cashier-secret-123',
        })
        self.assertEqual(response.status_code, 302)
        entry = AuditLog.objects.get(action='staff.create')
        self.assertEqual(entry.user, self.admin)
        self.assertEqual(entry.object_type, 'customuser')
        self.assertIn('cashier', entry.detail)
        # Sensitive data must never end up in the trail.
        self.assertNotIn('cashier-secret-123', entry.object_repr)
        self.assertNotIn('cashier-secret-123', entry.detail)

    def test_staff_toggle_is_logged(self):
        cashier = _create_user('toggle_cashier', 'cashier')
        self.client.post(f'/accounts/staff/{cashier.pk}/toggle/')
        deactivate = AuditLog.objects.get(action='staff.deactivate')
        self.assertEqual(deactivate.user, self.admin)
        self.assertEqual(deactivate.object_id, str(cashier.pk))
        self.client.post(f'/accounts/staff/{cashier.pk}/toggle/')
        self.assertTrue(
            AuditLog.objects.filter(
                action='staff.activate', object_id=str(cashier.pk),
            ).exists()
        )


class MenuAuditTests(TestCase):
    """Product and category management is logged."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)
        self.category = Category.objects.create(name='Drinks', slug='drinks')

    def _product_data(self, **overrides):
        data = {
            'category': self.category.pk, 'name': 'Iced Coffee', 'description': '',
            'price': '60.00', 'price_medium': '', 'price_large': '', 'price_hot': '',
            'has_sizes': '', 'is_available': 'on', 'is_featured': '',
            'stock_quantity': '50', 'low_stock_threshold': '10',
        }
        data.update(overrides)
        return data

    def test_product_create_is_logged(self):
        response = self.client.post('/manage/products/create/', self._product_data())
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name='Iced Coffee')
        entry = AuditLog.objects.get(action='product.create')
        self.assertEqual(entry.user, self.admin)
        self.assertEqual(entry.object_type, 'product')
        self.assertEqual(entry.object_id, str(product.pk))
        self.assertIn('Iced Coffee', entry.object_repr)

    def test_product_update_is_logged(self):
        product = Product.objects.create(
            category=self.category, name='Hot Coffee', price='50.00',
        )
        response = self.client.post(
            f'/manage/products/{product.pk}/edit/',
            self._product_data(name='Hot Coffee', price='55.00'),
        )
        self.assertEqual(response.status_code, 302)
        entry = AuditLog.objects.get(action='product.update')
        self.assertEqual(entry.object_id, str(product.pk))
        self.assertEqual(entry.user, self.admin)

    def test_product_deactivate_reactivate_are_logged(self):
        product = Product.objects.create(
            category=self.category, name='To Deactivate', price='10.00',
        )
        response = self.client.post(
            f'/manage/products/{product.pk}/toggle-active/',
        )
        self.assertEqual(response.status_code, 200)
        entry = AuditLog.objects.get(action='product.deactivate')
        self.assertEqual(entry.object_id, str(product.pk))
        self.assertEqual(entry.user, self.admin)
        product.refresh_from_db()
        self.assertFalse(product.is_active)

        response = self.client.post(
            f'/manage/products/{product.pk}/toggle-active/',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(
            action='product.reactivate', object_id=str(product.pk),
        ).exists())
        product.refresh_from_db()
        self.assertTrue(product.is_active)

    def test_product_availability_toggle_is_logged(self):
        product = Product.objects.create(
            category=self.category, name='To Toggle', price='10.00',
        )
        response = self.client.post(f'/manage/products/{product.pk}/toggle/')
        self.assertEqual(response.status_code, 200)
        entry = AuditLog.objects.get(action='product.availability')
        self.assertEqual(entry.object_id, str(product.pk))

    def test_category_create_edit_delete_are_logged(self):
        # Create
        response = self.client.post('/manage/categories/create/', {
            'name': 'Snacks', 'icon': 'fries', 'description': '',
            'category_type': 'other',
            'is_active': 'on', 'order': '3',
        })
        self.assertEqual(response.status_code, 302)
        category = Category.objects.get(name='Snacks')
        self.assertTrue(AuditLog.objects.filter(
            action='category.create', object_id=str(category.pk),
        ).exists())

        # Edit
        response = self.client.post(f'/manage/categories/{category.pk}/edit/', {
            'name': 'Snacks', 'icon': 'fries', 'description': 'Crispy!',
            'category_type': 'other',
            'is_active': 'on', 'order': '3',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(
            action='category.update', object_id=str(category.pk),
        ).exists())

        # Delete
        response = self.client.post(f'/manage/categories/{category.pk}/delete/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AuditLog.objects.filter(
            action='category.delete', object_id=str(category.pk),
        ).exists())


class InventoryAuditTests(TestCase):
    """Phase 7B-3A: legacy restocking is RETIRED — the endpoint must never
    write an audit entry or an InventoryLog row (410 Gone, non-mutating)."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)
        self.category = Category.objects.create(name='Drinks', slug='drinks')
        self.product = Product.objects.create(
            category=self.category, name='Milk Tea', price='70.00',
            stock_quantity=10, inventory_tracking_mode='legacy',
        )

    def test_restock_is_logged_with_before_after_quantities(self):
        from apps.inventory.models import InventoryLog
        response = self.client.post(
            f'/inventory/{self.product.pk}/restock/',
            {'quantity': '15', 'notes': 'delivery'},
        )
        # Retired: explicit non-success, nothing recorded anywhere.
        self.assertEqual(response.status_code, 410)
        self.assertFalse(response.json()['success'])
        self.assertFalse(
            AuditLog.objects.filter(action='inventory.restock').exists())
        self.assertFalse(InventoryLog.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)


class FinanceAuditTests(TestCase):
    """Daily finance record creation and updates are logged."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)

    def _finance_data(self, **overrides):
        data = {
            'date': timezone.now().date().isoformat(),
            'previous_retained_coins': '1000.00',
            'additional_starting_cash': '0.00',
            'expenses': '0.00', 'expenses_notes': '',
            'cash_advance': '0.00', 'floating_cash': '0.00',
            'retained_coins': '0.00',
        }
        data.update(overrides)
        return data

    def test_finance_create_is_logged(self):
        response = self.client.post('/finance/', self._finance_data())
        self.assertEqual(response.status_code, 302)
        entry = AuditLog.objects.get(action='finance.create')
        self.assertEqual(entry.user, self.admin)
        self.assertEqual(entry.object_type, 'dailyfinance')

    def test_finance_update_is_logged(self):
        self.client.post('/finance/', self._finance_data())
        response = self.client.post('/finance/', self._finance_data(expenses='50.00'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(AuditLog.objects.filter(action='finance.update').exists())
        # One create + one update -- no duplicates.
        self.assertEqual(
            AuditLog.objects.filter(action='finance.create').count(), 1,
        )


class SettingsAuditTests(TestCase):
    """The removed System Settings page is no longer reachable."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)

    def test_removed_settings_page_is_not_rendered(self):
        response = self.client.get('/dashboard/settings/')
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(
            response, 'PACKAGING_FEE_PER_ITEM', status_code=404,
        )

    def test_posting_the_removed_setting_does_not_recreate_it(self):
        response = self.client.post(
            '/dashboard/settings/', {'value_PACKAGING_FEE_PER_ITEM': '7.50'},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            SystemSetting.objects.filter(key='PACKAGING_FEE_PER_ITEM').exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(action='settings.update').exists()
        )


class ScopeBoundaryTests(TestCase):
    """Normal operational flows must not pollute the audit trail."""

    def setUp(self):
        self.admin = _create_user('audit_admin', 'admin')
        establish_otp_proof(self.client, self.admin)
        self.category = Category.objects.create(name='Drinks', slug='drinks')
        self.product = Product.objects.create(
            category=self.category, name='Americano', price='50.00',
            stock_quantity=100, inventory_tracking_mode='legacy',
        )

    def test_pos_order_creation_is_not_logged(self):
        response = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in Customer',
                'items': [{'product_id': self.product.pk, 'quantity': 1, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_public_menu_and_cart_flows_are_not_logged(self):
        self.client.get('/')
        self.client.post(f'/orders/cart/add/{self.product.pk}/', {
            'quantity': '1', 'size': 'none',
        })
        self.assertEqual(AuditLog.objects.count(), 0)


# ── Order Audit Tests ─────────────────────────────────────────────────────────


class OrderAuditTests(TestCase):
    """Order payment, cancellation and status changes are logged."""

    def setUp(self):
        self.admin = _create_user('order_audit_admin', 'admin')
        self.cashier = _create_user('order_audit_cashier', 'cashier')
        establish_otp_proof(self.client, self.cashier)
        self.category = Category.objects.create(name='Drinks', slug='drinks-oa')
        self.product = Product.objects.create(
            category=self.category, name='Latte', price='60.00',
            stock_quantity=50, inventory_tracking_mode='legacy',
        )

    def _create_order(self):
        """Create a minimal pending POS order for the cashier."""
        response = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in Customer',
                'items': [{'product_id': self.product.pk, 'quantity': 1, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        self.assertTrue(response.json()['success'])
        from apps.orders.models import Order
        return Order.objects.get(pk=response.json()['order_id'])

    def test_payment_creates_exactly_one_audit_entry(self):
        order = self._create_order()
        AuditLog.objects.all().delete()  # clear order-creation entries
        response = self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        self.assertTrue(response.json()['success'])
        # Phase 7B-3A.2: payment intentionally records two distinct events —
        # the payment itself, plus the auto-accept that moves the order to
        # Preparing. Assert each type once, and assert no duplicates of either.
        payment_entries = AuditLog.objects.filter(action='order.payment')
        accepted_entries = AuditLog.objects.filter(action='order.accepted')
        self.assertEqual(payment_entries.count(), 1)
        self.assertEqual(accepted_entries.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(
                action__in=['order.payment', 'order.accepted'],
            ).count(),
            2,
        )
        # No duplicate entries from signals or other paths.
        self.assertEqual(AuditLog.objects.count(), 2)
        for entry in (payment_entries.get(), accepted_entries.get()):
            self.assertEqual(entry.object_id, str(order.pk))

    def test_payment_audit_detail_contains_method_and_amounts(self):
        order = self._create_order()
        AuditLog.objects.all().delete()
        self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        entry = AuditLog.objects.get(action='order.payment')
        self.assertIn('Cash', entry.detail)
        self.assertIn('₱', entry.detail)

    def test_payment_audit_detail_contains_no_sensitive_data(self):
        order = self._create_order()
        AuditLog.objects.all().delete()
        self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        entry = AuditLog.objects.get(action='order.payment')
        # Passwords and tokens must never appear in audit entries.
        self.assertNotIn('password', entry.detail.lower())
        self.assertNotIn('token', entry.detail.lower())
        self.assertNotIn('secret', entry.detail.lower())

    def test_failed_payment_insufficient_amount_creates_no_audit_entry(self):
        order = self._create_order()
        AuditLog.objects.all().delete()
        response = self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '1.00', 'payment_method': 'cash'},
        )
        self.assertFalse(response.json()['success'])
        self.assertEqual(AuditLog.objects.filter(action='order.payment').count(), 0)

    def test_status_change_creates_exactly_one_audit_entry(self):
        order = self._create_order()
        # Phase 7B-3A.2: awaiting_payment → preparing requires payment first,
        # so pay the order and then exercise the next transition.
        payment = self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        self.assertTrue(payment.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')

        # Clear the payment + auto-accept entries so only the transition under
        # test is measured.
        AuditLog.objects.all().delete()

        response = self.client.post(
            f'/orders/manage/{order.pk}/status/',
            {'status': 'ready'},
        )
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            AuditLog.objects.filter(action='order.status_changed').count(), 1,
        )
        entry = AuditLog.objects.get(action='order.status_changed')
        self.assertIn('preparing', entry.detail)
        self.assertIn('ready', entry.detail)
        self.assertEqual(entry.object_id, str(order.pk))
        self.assertEqual(entry.user, self.cashier)

    def test_cancel_creates_order_cancel_not_order_status_changed(self):
        order = self._create_order()
        AuditLog.objects.all().delete()
        response = self.client.post(
            f'/orders/manage/{order.pk}/status/',
            {'status': 'cancelled'},
        )
        self.assertTrue(response.json()['success'])
        self.assertEqual(AuditLog.objects.filter(action='order.cancel').count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(action='order.status_changed').count(), 0,
        )

    def test_invalid_status_transition_creates_no_audit_entry(self):
        order = self._create_order()
        AuditLog.objects.all().delete()
        # pending → completed is not a valid transition.
        response = self.client.post(
            f'/orders/manage/{order.pk}/status/',
            {'status': 'completed'},
        )
        self.assertFalse(response.json()['success'])
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_quick_advance_creates_one_status_changed_entry(self):
        order = self._create_order()
        # Phase 7B-3A.2: the quick-advance flow only moves preparing → ready and
        # ready → completed, and only a paid order may reach preparing.
        payment = self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        self.assertTrue(payment.json()['success'])
        order.refresh_from_db()
        self.assertEqual(order.status, 'preparing')

        # Clear the payment + auto-accept entries so only the advance is measured.
        AuditLog.objects.all().delete()

        response = self.client.post(f'/orders/manage/{order.pk}/advance/')
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            AuditLog.objects.filter(action='order.status_changed').count(), 1,
        )
        entry = AuditLog.objects.get(action='order.status_changed')
        self.assertIn('preparing', entry.detail)
        self.assertIn('ready', entry.detail)
        self.assertEqual(entry.object_id, str(order.pk))
        self.assertEqual(entry.user, self.cashier)
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready')


# ── Activity Log View Tests ───────────────────────────────────────────────────


class ActivityLogViewTests(TestCase):
    """The /audit/ Activity Log page — access control and UI behavior."""

    def setUp(self):
        self.admin = _create_user('view_admin', 'admin')
        self.cashier = _create_user('view_cashier', 'cashier')
        self.category = Category.objects.create(name='Coffee', slug='coffee-vt')

    def test_admin_can_access_activity_log(self):
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)

    def test_cashier_cannot_access_activity_log(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/audit/')
        # @admin_required redirects non-admin to dashboard.
        self.assertIn(response.status_code, [302, 403])

    def test_unauthenticated_redirected_to_login(self):
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    def test_page_shows_entries_newest_first(self):
        establish_otp_proof(self.client, self.admin)
        cat = Category.objects.get(slug='coffee-vt')
        log_action(self.admin, 'category.create', cat, detail='first')
        log_action(self.admin, 'category.update', cat, detail='second')
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertEqual(logs[0].detail, 'second')
        self.assertEqual(logs[1].detail, 'first')

    def test_search_filters_by_username(self):
        establish_otp_proof(self.client, self.admin)
        cat = Category.objects.get(slug='coffee-vt')
        log_action(self.admin, 'category.create', cat)
        log_action(self.cashier, 'category.update', cat)
        response = self.client.get('/audit/', {'q': 'view_admin'})
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertTrue(all(e.user == self.admin for e in logs))

    def test_search_filters_by_detail(self):
        establish_otp_proof(self.client, self.admin)
        log_action(self.admin, 'settings.update', detail='unique_detail_xyz')
        log_action(self.admin, 'settings.update', detail='other_detail')
        response = self.client.get('/audit/', {'q': 'unique_detail_xyz'})
        logs = list(response.context['logs'])
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].detail, 'unique_detail_xyz')

    def test_category_filter_shows_only_matching_actions(self):
        establish_otp_proof(self.client, self.admin)
        cat = Category.objects.get(slug='coffee-vt')
        log_action(self.admin, 'order.payment', object_repr='Order #001')
        log_action(self.admin, 'category.create', cat)
        response = self.client.get('/audit/', {'category': 'orders'})
        logs = list(response.context['logs'])
        self.assertTrue(all(e.action.startswith('order.') for e in logs))

    def test_user_filter_works(self):
        establish_otp_proof(self.client, self.admin)
        cat = Category.objects.get(slug='coffee-vt')
        log_action(self.admin, 'category.create', cat)
        log_action(self.cashier, 'category.update', cat)
        response = self.client.get('/audit/', {'user': str(self.cashier.pk)})
        logs = list(response.context['logs'])
        self.assertTrue(all(e.user == self.cashier for e in logs))

    def test_date_filter_works(self):
        establish_otp_proof(self.client, self.admin)
        from django.utils import timezone as tz
        today_str = tz.localdate().isoformat()
        log_action(self.admin, 'settings.update', detail='today_entry')
        response = self.client.get('/audit/', {
            'date_from': today_str, 'date_to': today_str,
        })
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertTrue(len(logs) >= 1)

    def test_pagination_10_per_page(self):
        # The view uses Paginator(qs, 10) — 10 entries per page.
        # (Renamed from test_pagination_50_per_page which had incorrect assertions.)
        establish_otp_proof(self.client, self.admin)
        # Create 15 entries so page 2 has exactly 5.
        for i in range(15):
            log_action(self.admin, 'settings.update', detail=f'entry {i}')
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['logs']), 10)
        response2 = self.client.get('/audit/', {'page': '2'})
        self.assertEqual(response2.status_code, 200)
        self.assertEqual(len(response2.context['logs']), 5)

    def test_empty_state_renders(self):
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No activity logs')

    def test_category_label_attached_to_entries(self):
        """Each log entry should have category_label set by the view."""
        establish_otp_proof(self.client, self.admin)
        log_action(self.admin, 'order.payment', object_repr='Order #001')
        response = self.client.get('/audit/')
        logs = list(response.context['logs'])
        payment_entry = next(e for e in logs if e.action == 'order.payment')
        self.assertEqual(payment_entry.category_label, 'orders')


# ── Regression Tests ──────────────────────────────────────────────────────────


class RegressionTests(TestCase):
    """Existing functionality is not broken by the Activity Log feature."""

    def setUp(self):
        self.admin = _create_user('regression_admin', 'admin')
        self.cashier = _create_user('regression_cashier', 'cashier')
        self.category = Category.objects.create(name='Drinks', slug='drinks-rt')
        self.product = Product.objects.create(
            category=self.category, name='Americano', price='55.00',
            stock_quantity=100, inventory_tracking_mode='legacy',
        )

    def test_existing_inventory_log_still_works_after_restock(self):
        # Phase 7B-3A: restocking is retired — the endpoint answers 410 and
        # writes NO InventoryLog / AuditLog rows; the historical log itself
        # remains viewable and recordable via InventoryLog.record().
        from apps.inventory.models import InventoryLog
        establish_otp_proof(self.client, self.admin)
        response = self.client.post(
            f'/inventory/{self.product.pk}/restock/',
            {'quantity': '10', 'notes': 'test restock'},
        )
        self.assertEqual(response.status_code, 410)
        self.assertFalse(response.json()['success'])
        self.assertFalse(InventoryLog.objects.filter(action='restock').exists())
        self.assertFalse(AuditLog.objects.filter(action='inventory.restock').exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 100)
        # The historical log page is still up and can render a manual record.
        InventoryLog.record(
            product=self.product, action='restock', source='manual_adjustment',
            reason='Phase 7B-3A', quantity_change=1,
            quantity_before=100, quantity_after=101, performed_by=self.admin,
        )
        page = self.client.get('/inventory/log/')
        self.assertEqual(page.status_code, 200)

    def test_customer_order_stock_deduction_creates_no_order_audit_entries(self):
        """POS order creation is intentionally not logged per scope."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        response = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in',
                'items': [{'product_id': self.product.pk, 'quantity': 1, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            AuditLog.objects.filter(action__startswith='order.').count(), 0,
        )

    def test_payment_processing_still_works_functionally(self):
        establish_otp_proof(self.client, self.cashier)
        r = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in',
                'items': [{'product_id': self.product.pk, 'quantity': 1, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        from apps.orders.models import Order
        order = Order.objects.get(pk=r.json()['order_id'])
        response = self.client.post(
            f'/orders/manage/{order.pk}/payment/',
            {'amount_paid': '100.00', 'payment_method': 'cash'},
        )
        self.assertTrue(response.json()['success'])
        order.refresh_from_db()
        self.assertTrue(order.is_paid)
        # Phase 7B-3A.2: payment confirms the order and moves it to Preparing.
        # Completion is a later lifecycle step (ready → completed), not part of
        # payment processing.
        self.assertEqual(order.status, 'preparing')

    def test_cancel_order_restores_inventory_and_creates_cancel_audit(self):
        establish_otp_proof(self.client, self.cashier)
        original_stock = self.product.stock_quantity
        r = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in',
                'items': [{'product_id': self.product.pk, 'quantity': 2, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        from apps.orders.models import Order
        order = Order.objects.get(pk=r.json()['order_id'])
        AuditLog.objects.all().delete()
        self.client.post(
            f'/orders/manage/{order.pk}/status/',
            {'status': 'cancelled'},
        )
        # Stock must be restored.
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, original_stock)
        # Exactly one order.cancel audit entry.
        self.assertEqual(AuditLog.objects.filter(action='order.cancel').count(), 1)

    def test_inventory_stock_movements_not_duplicated_in_audit_log(self):
        """InventoryLog records stock movements; AuditLog only records restock actions."""
        from apps.inventory.models import InventoryLog
        establish_otp_proof(self.client, self.cashier)
        initial_stock = self.product.stock_quantity
        # Place an order — deducts stock.
        r = self.client.post(
            '/orders/pos/create/',
            json.dumps({
                'customer_name': 'Walk-in',
                'items': [{'product_id': self.product.pk, 'quantity': 3, 'size': 'none'}],
                'order_type': 'dine_in', 'table_number': '', 'notes': '',
            }),
            content_type='application/json',
        )
        self.assertTrue(r.json()['success'])
        # InventoryLog has the sale deduction — AuditLog does NOT.
        self.assertTrue(
            InventoryLog.objects.filter(action='sale').exists()
        )
        self.assertEqual(
            AuditLog.objects.filter(action__startswith='order.').count(), 0,
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, initial_stock - 3)


# ── Activity Log Filter Tests ─────────────────────────────────────────────────


class ActivityLogFilterTests(TestCase):
    """
    Regression tests for the automatic search and filter improvements added in
    Phase 4.  Covers cases not already exercised by ActivityLogViewTests.
    """

    def setUp(self):
        import datetime as dt
        self.admin   = _create_user('flt_admin',   'admin')
        self.cashier = _create_user('flt_cashier', 'cashier')
        self.category_obj = Category.objects.create(name='Drinks', slug='drinks-flt')
        # Two distinct AuditLog entries used across several tests.
        log_action(self.admin,   'settings.update', detail='alpha_entry',
                   object_type='SystemSetting', object_repr='System Settings')
        log_action(self.cashier, 'category.create', self.category_obj,
                   detail='bravo_entry')

    # ── date-only combinations ────────────────────────────────────────────────

    def test_date_from_only(self):
        """date_from with no date_to returns entries on or after that date."""
        establish_otp_proof(self.client, self.admin)
        from django.utils import timezone as tz
        today = tz.localdate().isoformat()
        response = self.client.get('/audit/', {'date_from': today})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get('date_error'))
        # Both entries were just created so they must appear.
        self.assertGreaterEqual(len(response.context['logs']), 2)

    def test_date_to_only(self):
        """date_to with no date_from returns entries on or before that date."""
        establish_otp_proof(self.client, self.admin)
        from django.utils import timezone as tz
        today = tz.localdate().isoformat()
        response = self.client.get('/audit/', {'date_to': today})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get('date_error'))
        self.assertGreaterEqual(len(response.context['logs']), 2)

    # ── combined filters ──────────────────────────────────────────────────────

    def test_multiple_filters_combined(self):
        """q + category + user together narrow the result to the correct entry."""
        establish_otp_proof(self.client, self.admin)
        # Only the cashier's entry matches category=categories AND user=cashier pk.
        response = self.client.get('/audit/', {
            'q': 'bravo_entry',
            'category': 'categories',
            'user': str(self.cashier.pk),
        })
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].user, self.cashier)
        self.assertEqual(logs[0].detail, 'bravo_entry')

    # ── whitespace search ─────────────────────────────────────────────────────

    def test_whitespace_only_search(self):
        """A query consisting only of whitespace is treated as no search."""
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/', {'q': '   '})
        self.assertEqual(response.status_code, 200)
        # The view strips whitespace → empty → no search filter applied.
        self.assertGreaterEqual(len(response.context['logs']), 2)

    # ── invalid / inverted date ranges ───────────────────────────────────────

    def test_invalid_date_value(self):
        """A non-date string in date_from returns 200 and surfaces date_error."""
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/', {'date_from': 'not-a-date'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get('date_error'))

    def test_start_date_later_than_end_date(self):
        """date_from > date_to returns 200 and surfaces date_error."""
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/', {
            'date_from': '2099-12-31',
            'date_to':   '2000-01-01',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get('date_error'))

    # ── clear / empty filters ─────────────────────────────────────────────────

    def test_empty_filters_return_all(self):
        """No params → all AuditLog entries returned (up to page size)."""
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.context['logs']), 2)
        self.assertFalse(response.context.get('date_error'))

    def test_clear_link_resets_to_all(self):
        """GET bare /audit/ after filters returns full result and no error."""
        establish_otp_proof(self.client, self.admin)
        # First load with filters.
        self.client.get('/audit/', {'q': 'alpha_entry', 'category': 'system'})
        # Then the Clear link — bare URL.
        response = self.client.get('/audit/')
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.context['logs']), 2)
        self.assertFalse(response.context.get('date_error'))

    # ── pagination filter preservation ───────────────────────────────────────

    def _create_bulk_entries(self, action, count, user=None):
        u = user or self.admin
        for i in range(count):
            log_action(u, action, detail=f'bulk entry {i}',
                       object_type='SystemSetting', object_repr='System Settings')

    def test_pagination_preserves_text_filter(self):
        """Page 2 with q=<term> still returns only matching entries."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        # Create 15 entries matching 'pag_text'.
        for i in range(15):
            log_action(self.admin, 'settings.update', detail=f'pag_text entry {i}',
                       object_type='SystemSetting', object_repr='System Settings')
        response = self.client.get('/audit/', {'q': 'pag_text', 'page': '2'})
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertTrue(all('pag_text' in e.detail for e in logs))

    def test_pagination_preserves_category_filter(self):
        """Page 2 with category=system still returns only system entries."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        self._create_bulk_entries('settings.update', 15)
        response = self.client.get('/audit/', {'category': 'system', 'page': '2'})
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertTrue(all(e.action == 'settings.update' for e in logs))

    def test_pagination_preserves_user_filter(self):
        """Page 2 with user=<pk> still returns only that user's entries."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        self._create_bulk_entries('settings.update', 15)
        response = self.client.get('/audit/', {
            'user': str(self.admin.pk), 'page': '2',
        })
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertTrue(all(e.user == self.admin for e in logs))

    def test_pagination_preserves_date_filter(self):
        """Page 2 with date_from/date_to still returns in-range entries."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        self._create_bulk_entries('settings.update', 15)
        from django.utils import timezone as tz
        today = tz.localdate().isoformat()
        response = self.client.get('/audit/', {
            'date_from': today, 'date_to': today, 'page': '2',
        })
        self.assertEqual(response.status_code, 200)
        # All entries were created today; page 2 should exist and have entries.
        logs = list(response.context['logs'])
        self.assertGreater(len(logs), 0)

    def test_filter_resets_pagination(self):
        """A filter URL without a page param defaults to page 1."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        self._create_bulk_entries('settings.update', 15)
        response = self.client.get('/audit/', {'category': 'system'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['logs'].number, 1)

    def test_pagination_links_contain_filter_params(self):
        """When paginated, the rendered HTML contains filter params in page links."""
        establish_otp_proof(self.client, self.admin)
        AuditLog.objects.all().delete()
        self._create_bulk_entries('settings.update', 15)
        response = self.client.get('/audit/', {'category': 'system'})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # The pagination links should carry the category param.
        self.assertIn('category=system', content)

    # ── URL encoding ─────────────────────────────────────────────────────────

    def test_url_encoding_space_in_search(self):
        """A search term with a space is correctly decoded by the view."""
        establish_otp_proof(self.client, self.admin)
        # Django test client encodes params automatically.
        response = self.client.get('/audit/', {'q': 'alpha entry'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['q'], 'alpha entry')

    def test_url_encoding_special_chars(self):
        """Special chars in search do not crash the view."""
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/', {'q': 'order&cancel=1'})
        self.assertEqual(response.status_code, 200)

    # ── record immutability ───────────────────────────────────────────────────

    def test_filter_does_not_create_audit_records(self):
        """Applying filters must not change AuditLog.objects.count()."""
        establish_otp_proof(self.client, self.admin)
        before = AuditLog.objects.count()
        self.client.get('/audit/', {'q': 'alpha_entry', 'category': 'system'})
        after = AuditLog.objects.count()
        self.assertEqual(before, after)

    # ── access control under filter params ───────────────────────────────────

    def test_cashier_filter_request_still_denied(self):
        """A cashier GET /audit/?q=x must be denied (302 or 403)."""
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/audit/', {'q': 'x'})
        self.assertIn(response.status_code, [302, 403])


# ── Activity Log AJAX Tests ───────────────────────────────────────────────────


class ActivityLogAjaxTests(TestCase):
    """Confirm id="results-region" is present in the Activity Log page responses."""

    def setUp(self):
        self.admin = _create_user('ajax_admin_al', 'admin')
        establish_otp_proof(self.client, self.admin)

    def test_activity_log_results_region_present(self):
        response = self.client.get(reverse('audit:activity_log'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="results-region"')

    def test_activity_log_search_inside_results_region(self):
        response = self.client.get(reverse('audit:activity_log'), {'q': 'test'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="results-region"')

    def test_activity_log_date_filter_inside_results_region(self):
        response = self.client.get(
            reverse('audit:activity_log'),
            {'date_from': '2024-01-01', 'date_to': '2024-12-31'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="results-region"')


# ── Phase 6 Step 2 correction: the 'messaging' audit category ─────────────────
class MessagingCategoryAuditTests(TestCase):
    """The messaging audit actions form their own Activity Log category.

    Covers three narrow claims: the four messaging action strings map to the
    'messaging' category in the reverse map, selecting that category in the
    Activity Log returns the messaging audit rows (and only those), and every
    pre-existing category and its filtering behaviour is unchanged.
    """

    def setUp(self):
        self.admin = _create_user('msgcat_admin', 'admin')

    def test_all_messaging_actions_map_to_messaging_category(self):
        from apps.audit.views import ACTION_CATEGORIES, ACTION_TO_CATEGORY
        self.assertEqual(
            sorted(ACTION_CATEGORIES['messaging']),
            sorted([
                'messaging.conversation_created',
                'messaging.customer_message_sent',
                'messaging.staff_message_sent',
                'messaging.staff_read',
                'messaging.conversation_closed',
                'messaging.conversation_reopened',
            ]),
        )
        for action in ACTION_CATEGORIES['messaging']:
            self.assertEqual(ACTION_TO_CATEGORY[action], 'messaging')

    def test_activity_log_category_filter_returns_messaging_records(self):
        log_action(
            self.admin, 'messaging.staff_message_sent',
            object_type='message', object_id='7',
            object_repr='Message #7 (cashier)',
            detail='conversation=3',
        )
        log_action(self.admin, 'order.payment', object_repr='Order #001')
        log_action(self.admin, 'settings.update', detail='unrelated')
        establish_otp_proof(self.client, self.admin)
        response = self.client.get('/audit/', {'category': 'messaging'})
        self.assertEqual(response.status_code, 200)
        logs = list(response.context['logs'])
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].action, 'messaging.staff_message_sent')
        self.assertEqual(logs[0].category_label, 'messaging')
        # The messaging option is offered by the category filter UI.
        self.assertIn('messaging', response.context['categories'])

    def test_existing_categories_and_filtering_are_unchanged(self):
        from apps.audit.views import ACTION_CATEGORIES, ACTION_TO_CATEGORY
        expected_keys = {
            'authentication', 'orders', 'products', 'categories',
            'staff', 'finance', 'inventory', 'system', 'messaging',
        }
        self.assertEqual(set(ACTION_CATEGORIES), expected_keys)
        self.assertEqual(ACTION_TO_CATEGORY['order.payment'], 'orders')
        self.assertEqual(ACTION_TO_CATEGORY['settings.update'], 'system')
        self.assertEqual(ACTION_TO_CATEGORY['staff.create'], 'staff')

        # View-level: filtering untouched categories still isolates their rows.
        log_action(self.admin, 'order.payment', object_repr='Order #002')
        log_action(self.admin, 'settings.update', detail='sys entry')
        establish_otp_proof(self.client, self.admin)
        orders = self.client.get('/audit/', {'category': 'orders'})
        self.assertEqual(orders.status_code, 200)
        order_logs = list(orders.context['logs'])
        self.assertTrue(order_logs)
        self.assertTrue(all(e.action == 'order.payment' for e in order_logs))
        system = self.client.get('/audit/', {'category': 'system'})
        self.assertEqual(system.status_code, 200)
        self.assertTrue(all(
            e.action == 'settings.update' for e in system.context['logs']
        ))
