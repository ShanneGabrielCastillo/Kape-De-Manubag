"""Stage 2 regression tests — browser live updates use HTTP polling.

Django cannot execute the browser timing logic; that is covered by
``static/js/tests/polling.test.js`` (node --test). These tests prove the
server-rendered pages no longer reference EventSource, expose the Stage 1
polling contract they need, and that the new kitchen JSON endpoint is
role-gated, read-only, uncached and JSON-on-auth-failure for marked polls.
"""

import json
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.accounts.polling import is_poll_request
from apps.orders.models import Order, OrderItem
from apps.orders.views import api_awaiting_payment_count

PASSWORD = 'stage2-poll-pass'
POLL = {'HTTP_X_KDM_POLL': '1'}


# ── Fixtures ─────────────────────────────────────────────────────────────────

def _user(role, username):
    return get_user_model().objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=unique_email(),
    )


def _order(*, status='preparing', token='stage2-token-1', is_paid=True):
    return Order.objects.create(
        customer_name='Stage Two Customer',
        order_type='dine_in',
        status=status,
        is_paid=is_paid,
        total=Decimal('90.00'),
        tracking_token=token,
    )


def _item(order, *, name='Stage Latte'):
    return OrderItem.objects.create(
        order=order,
        product=None,
        product_name=name,
        size='large',
        quantity=2,
        unit_price=Decimal('45.00'),
        subtotal=Decimal('90.00'),
    )


# ── Staff pages ─────────────────────────────────────────────────────────────

class StaffPollingPageTests(TestCase):

    def setUp(self):
        self.admin = _user('admin', 'stage2_admin')
        establish_otp_proof(self.client, self.admin)

    def test_order_list_uses_polling_feed_not_sse(self):
        html = self.client.get(reverse('orders:order_list')).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertNotIn('realtimeStream', html)
        self.assertIn('data-page-max-order-id=', html)
        self.assertIn('data-page-rendered-at=', html)
        self.assertIn(reverse('orders:order_live_baseline'), html)
        self.assertIn(reverse('orders:order_live_feed'), html)
        self.assertIn('js/polling', html)
        self.assertIn('js/order_feed', html)

    def test_dashboard_polls_change_detection_and_announces_low_stock(self):
        html = self.client.get(reverse('dashboard:index')).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertIn('data-live-interval="30000"', html)
        self.assertIn('announceNewLowStock', html)
        self.assertIn(reverse('dashboard:summary'), html)

    def test_pos_polls_product_stock(self):
        html = self.client.get(reverse('orders:pos')).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertNotIn("RealtimeConnection.on('inventory_changed'", html)
        self.assertIn(reverse('menu:product_stock'), html)
        self.assertIn('If-None-Match', html)   # conditional GET preserved

        # D13: the POS supplies the same render-time polling boundary as the
        # order list and dashboard.
        self.assertIn('data-page-max-order-id=', html)
        self.assertIn('data-page-rendered-at=', html)

    def test_awaiting_count_badge_is_still_wired(self):
        from pathlib import Path

        from django.conf import settings

        html = self.client.get(reverse('orders:order_list')).content.decode()
        realtime_js = (
            Path(settings.BASE_DIR) / 'static' / 'js' / 'realtime.js'
        ).read_text(encoding='utf-8')

        self.assertIn(reverse('orders:api_awaiting_count'), html)
        self.assertIn('startBadgePolling', realtime_js)
        self.assertNotIn('new EventSource', realtime_js)


# ── Forced-resync recovery (audit C3) ──────────────────────────────────────

class ForcedResyncRecoveryPageTests(TestCase):
    """Only pages that can rebuild themselves opt into a resync reload.

    A forced resynchronisation replaces the feed's position with a newer
    baseline, which skips every order changed since the last delivered
    position; the feed cannot replay them. An opted-in page reloads to
    re-render from the database. The POS holds unsaved order state and must
    never opt in.
    """

    def setUp(self):
        establish_otp_proof(self.client, _user('admin', 'stage2_resync_admin'))

    def _html(self, url):
        return self.client.get(url).content.decode()

    def test_order_list_opts_into_reload_after_a_forced_resync(self):
        self.assertIn('data-live-resync="reload"', self._html(
            reverse('orders:order_list'),
        ))

    def test_pos_does_not_opt_in(self):
        html = self._html(reverse('orders:pos'))

        self.assertNotIn('data-live-resync', html)
        self.assertIn('data-realtime="true"', html)

    def test_realtime_gates_the_reload_on_the_opt_in_and_the_reason(self):
        realtime_js = (
            Path(settings.BASE_DIR) / 'static' / 'js' / 'realtime.js'
        ).read_text(encoding='utf-8')

        self.assertIn("body.liveResync === 'reload'", realtime_js)
        self.assertIn(
            "'invalid_cursor', 'resync_required', 'batch_budget'", realtime_js,
        )
        self.assertIn('onResync: (reason) => {', realtime_js)


# ── Customer pages ──────────────────────────────────────────────────────────

class CustomerPollingPageTests(TestCase):

    def test_waiting_page_polls_without_sse(self):
        order = _order(status='awaiting_payment', token='stage2-wait-1')
        _item(order)

        html = self.client.get(
            reverse('orders:payment_waiting', args=[order.tracking_token])
        ).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertNotIn('sseUrl', html)
        self.assertIn('every 5 seconds', html)
        self.assertIn('js/polling', html)
        self.assertIn(
            reverse('orders:api_payment_waiting_status',
                    args=[order.tracking_token]),
            html,
        )

    def test_tracker_polls_without_sse(self):
        order = _order(token='stage2-track-1')
        _item(order)

        html = self.client.get(
            reverse('orders:order_tracker', args=[order.tracking_token])
        ).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertNotIn('sseUrl', html)
        self.assertIn('every 10 seconds', html)
        self.assertIn('js/polling', html)
        self.assertIn(
            reverse('orders:api_track_order', args=[order.tracking_token]),
            html,
        )


# ── Kitchen board ───────────────────────────────────────────────────────────

class KitchenPollingPageTests(TestCase):

    def setUp(self):
        self.kitchen = _user('kitchen_staff', 'stage2_kitchen')
        establish_otp_proof(self.client, self.kitchen)

    def test_board_polls_json_not_sse(self):
        html = self.client.get(reverse('kitchen:orders')).content.decode()

        self.assertNotIn('new EventSource', html)
        self.assertIn('js/polling', html)
        self.assertIn(reverse('kitchen:api_orders'), html)
        self.assertIn('kitchenOrdersApi', html)


class KitchenOrdersApiTests(TestCase):

    def setUp(self):
        self.url = reverse('kitchen:api_orders')
        self.kitchen = _user('kitchen_staff', 'stage2_api_kitchen')

    def test_payload_lists_preparing_cards_and_ready_ids(self):
        preparing = _order(status='preparing', token='stage2-api-1')
        _item(preparing)
        ready = _order(status='ready', token='stage2-api-2')

        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()
        self.assertEqual([o['order_id'] for o in data['preparing']],
                         [preparing.pk])
        card = data['preparing'][0]
        self.assertEqual(card['order_number'], preparing.order_number)
        self.assertEqual(card['customer_name'], preparing.customer_name)
        self.assertTrue(card['created_at_display'])
        self.assertEqual(len(card['items']), 1)
        self.assertEqual(card['items'][0]['product_name'], 'Stage Latte')
        self.assertEqual(card['items'][0]['size_display'], 'Large')
        self.assertEqual([r['order_id'] for r in data['ready']], [ready.pk])

    def test_completed_orders_are_not_on_the_board(self):
        _order(status='completed', token='stage2-api-3')
        establish_otp_proof(self.client, self.kitchen)

        data = self.client.get(self.url).json()

        self.assertEqual(data['preparing'], [])
        self.assertEqual(data['ready'], [])

    def test_marked_poll_unauthenticated_gets_json_401(self):
        response = self.client.get(self.url, **POLL)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertIn('/accounts/login/', response.json()['redirect'])
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_marked_poll_wrong_role_gets_json_403(self):
        cashier = _user('cashier', 'stage2_api_cashier')
        establish_otp_proof(self.client, cashier)

        response = self.client.get(self.url, **POLL)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'forbidden')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_unmarked_requests_keep_normal_redirects(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

        establish_otp_proof(self.client, _user('cashier', 'stage2_api_cashier_2'))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

    def test_kitchen_api_is_an_approved_polling_path(self):
        request = RequestFactory().get(
            self.url, HTTP_X_KDM_POLL='1', HTTP_HOST='testserver',
        )

        self.assertTrue(is_poll_request(request))


# ── Awaiting-payment badge snapshot (audit C2) ─────────────────────────────

class AwaitingPaymentCountEndpointTests(TestCase):
    """The badge endpoint returns an authoritative awaiting-payment id list.

    The badge client replaces its membership set with this snapshot and
    replays local events on top, so the ids must be complete, consistent with
    ``count``, and free of order details.
    """

    def setUp(self):
        self.admin = _user('admin', 'stage2_badge_admin')
        self.kitchen = _user('kitchen_staff', 'stage2_badge_kitchen')
        establish_otp_proof(self.client, self.admin)

    def _get(self):
        return self.client.get(reverse('orders:api_awaiting_count'), **POLL)

    def test_ids_are_a_list_and_count_is_their_length(self):
        _order(status='awaiting_payment', token='badge-1')
        _order(status='awaiting_payment', token='badge-2')

        response = self._get()
        data = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(data['ids'], list)
        self.assertEqual(data['count'], len(data['ids']))
        self.assertEqual(data['count'], 2)

    def test_ids_are_sorted_primary_keys_without_duplicates(self):
        awaiting = [
            _order(status='awaiting_payment', token='badge-sort-1'),
            _order(status='awaiting_payment', token='badge-sort-2'),
        ]

        ids = self._get().json()['ids']

        self.assertEqual(ids, sorted(ids))
        self.assertEqual(ids, sorted(order.pk for order in awaiting))
        self.assertEqual(len(ids), len(set(ids)))

    def test_other_statuses_are_excluded(self):
        awaiting = _order(status='awaiting_payment', token='badge-only')
        for index, status in enumerate(
            ('preparing', 'ready', 'completed', 'cancelled')
        ):
            _order(status=status, token='badge-excluded-%d' % index)

        data = self._get().json()

        self.assertEqual(data['ids'], [awaiting.pk])
        self.assertEqual(data['count'], 1)

    def test_ids_are_opaque_primary_keys_only(self):
        _order(status='awaiting_payment', token='badge-minimal')

        ids = self._get().json()['ids']

        self.assertEqual(len(ids), 1)
        self.assertIsInstance(ids[0], int)

    def test_snapshot_costs_exactly_one_query(self):
        _order(status='awaiting_payment', token='badge-query')

        request = RequestFactory().get(reverse('orders:api_awaiting_count'))
        request.user = self.admin

        with self.assertNumQueries(1):
            response = api_awaiting_payment_count(request)

        data = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data['count'], 1)
        self.assertEqual(len(data['ids']), 1)

    def test_success_is_never_cached(self):
        _order(status='awaiting_payment', token='badge-cache')

        response = self._get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_only_get_is_allowed(self):
        """POST marked poll: HTTP 405."""
        response = self.client.post(
            reverse('orders:api_awaiting_count'), **POLL
        )

        self.assertEqual(response.status_code, 405)

    def test_anonymous_marked_poll_returns_json_401(self):
        """Anonymous marked poll: HTTP 401 JSON (not redirect)."""
        _order(status='awaiting_payment', token='badge-anon')
        self.client.logout()

        response = self._get()

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Content-Type'], 'application/json')
        data = response.json()
        self.assertEqual(data['error'], 'auth_required')
        self.assertIn('message', data)
        self.assertIn('redirect', data)  # login URL provided
        self.assertNotIn('ids', data)
        self.assertNotIn('count', data)

    def test_anonymous_unmarked_request_redirects_to_login(self):
        """Anonymous browser request: normal login redirect (not JSON)."""
        _order(status='awaiting_payment', token='badge-anon-browser')
        self.client.logout()

        response = self.client.get(reverse('orders:api_awaiting_count'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    def test_kitchen_staff_marked_poll_returns_json_403(self):
        """Kitchen staff marked poll: HTTP 403 JSON (not redirect)."""
        _order(status='awaiting_payment', token='badge-kitchen')
        establish_otp_proof(self.client, self.kitchen)

        response = self._get()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response['Content-Type'], 'application/json')
        data = response.json()
        self.assertEqual(data['error'], 'forbidden')
        self.assertIn('message', data)
        self.assertNotIn('redirect', data)  # 403 has no redirect
        self.assertNotIn('ids', data)
        self.assertNotIn('count', data)

    def test_kitchen_staff_unmarked_request_redirects_to_menu(self):
        """Kitchen staff browser request: normal access-denied redirect (not JSON)."""
        _order(status='awaiting_payment', token='badge-kitchen-browser')
        establish_otp_proof(self.client, self.kitchen)

        response = self.client.get(reverse('orders:api_awaiting_count'))

        self.assertEqual(response.status_code, 302)
        # poll_staff_required redirects to menu:index; the menu app is
        # mounted at the site root so it resolves to '/'
        self.assertEqual(response['Location'], '/')
