"""Stage 2 (dashboard) — poll-aware endpoints and page wiring.

Django cannot execute the browser's request guard (that is covered by
``static/js/tests/polling.test.js`` with ``node --test``). These tests prove
the server-side contract the page relies on and that the rendered page uses
it:

  * the dashboard summary and chart-data endpoints answer a marked poll with
    JSON 401/403 instead of an HTML login redirect;
  * their success and error responses are never cached;
  * ``?chart=0`` skips the chart computation, so a period switch does not
    compute (or ship) the same series twice;
  * the awaiting-payment badge count is never cached either;
  * the dashboard page marks its fetches as polls, uses the latest-wins
    guard, wires low-stock announcements, pauses its feed while hidden, and
    no longer writes a non-existent sidebar element;
  * the poll allowlist names the real dashboard routes.
"""

from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof
from apps.accounts.polling import POLLING_PATH_PREFIXES, is_poll_request

PASSWORD = 'stage2-dash-pass'
POLL = {'HTTP_X_KDM_POLL': '1'}


def _user(role, username):
    return get_user_model().objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=f'{username}@example.com',
    )


def _read_static(relative):
    return (Path(settings.BASE_DIR) / relative).read_text(encoding='utf-8')


class DashboardPollEndpointTests(TestCase):
    """Server contract: JSON auth failures and no-store on dashboard polls."""

    def setUp(self):
        self.admin = _user('admin', 'dash_poll_admin')
        self.kitchen = _user('kitchen', 'dash_poll_kitchen')

    def test_marked_summary_poll_gets_json_401_not_a_login_redirect(self):
        response = self.client.get(
            reverse('dashboard:summary'), {'period': 'week'}, **POLL,
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Content-Type'].split(';')[0], 'application/json')
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_marked_chart_poll_gets_json_401_not_a_login_redirect(self):
        response = self.client.get(
            reverse('dashboard:chart_data'), {'period': 'week'}, **POLL,
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_unmarked_request_keeps_the_normal_login_redirect(self):
        for name in ('dashboard:summary', 'dashboard:chart_data'):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn('/accounts/login/', response['Location'])

    def test_marked_poll_from_the_wrong_role_is_json_403(self):
        establish_otp_proof(self.client, self.kitchen)

        summary = self.client.get(reverse('dashboard:summary'), **POLL)
        chart = self.client.get(reverse('dashboard:chart_data'), **POLL)

        for response in (summary, chart):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()['error'], 'forbidden')

    def test_summary_and_chart_success_are_never_cached(self):
        establish_otp_proof(self.client, self.admin)

        summary = self.client.get(reverse('dashboard:summary'), **POLL)
        chart = self.client.get(reverse('dashboard:chart_data'), **POLL)

        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary['Cache-Control'], 'no-store')
        self.assertIn('ingredient_low_stock', summary.json())
        self.assertEqual(chart.status_code, 200)
        self.assertEqual(chart['Cache-Control'], 'no-store')
        self.assertIn('labels', chart.json())

    def test_summary_chart_zero_skips_the_chart_computation(self):
        establish_otp_proof(self.client, self.admin)

        with mock.patch(
            'apps.dashboard.views._chart_series',
            side_effect=AssertionError('chart must not be computed for chart=0'),
        ) as chart_series:
            response = self.client.get(
                reverse('dashboard:summary'), {'period': 'week', 'chart': '0'},
                **POLL,
            )

        self.assertEqual(response.status_code, 200)
        chart_series.assert_not_called()
        data = response.json()
        self.assertIsNone(data['chart_labels'])
        self.assertIsNone(data['chart_data'])
        # The other widgets are still present: only the chart was skipped.
        self.assertIn('ingredient_low_stock', data)
        self.assertIn('top_products', data)

    def test_load_widgets_include_chart_false_does_not_report_a_failure(self):
        from apps.dashboard.views import _load_widgets

        with mock.patch(
            'apps.dashboard.views._chart_series',
            side_effect=AssertionError('chart must not be computed'),
        ):
            widgets, failed = _load_widgets('week', include_chart=False)

        self.assertNotIn('chart', failed)
        self.assertIsNone(widgets['chart_labels'])
        self.assertIsNone(widgets['chart_data'])

    def test_awaiting_count_success_is_never_cached(self):
        establish_otp_proof(self.client, self.admin)

        response = self.client.get(reverse('orders:api_awaiting_count'), **POLL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertIn('count', response.json())


class DashboardPollPageTests(TestCase):
    """The rendered page uses the poll-aware, latest-wins contract."""

    def setUp(self):
        establish_otp_proof(self.client, _user('admin', 'dash_poll_page_admin'))
        self.html = self.client.get(reverse('dashboard:index')).content.decode()
        self.realtime_js = _read_static('static/js/realtime.js')

    def test_summary_and_chart_requests_are_marked_as_polls(self):
        self.assertIn("'X-KDM-Poll': '1'", self.html)
        self.assertIn(reverse('dashboard:summary'), self.html)
        self.assertIn(reverse('dashboard:chart_data'), self.html)

    def test_period_switch_does_not_fetch_the_chart_a_second_time(self):
        # The chart comes from /dashboard/chart-data/; the summary refresh is
        # asked to skip it (chart=0) instead of computing the series again.
        self.assertIn('fetchDashboardSummary({ skipChart: true })', self.html)
        self.assertIn("'&chart=0'", self.html)
        self.assertNotIn('fetchDashboardSummary();', self.html)
        self.assertIn('if (opts.skipChart) return;', self.html)

    def test_summary_uses_latest_wins_with_a_period_guard(self):
        self.assertIn('KDMPoll.latest', self.html)
        self.assertIn('function currentPeriod()', self.html)
        self.assertIn('if (!result) return;', self.html)
        self.assertIn('if (period !== currentPeriod()) return;', self.html)
        self.assertIn('function stopSummaryRefresh()', self.html)

    def test_low_stock_announcements_are_wired_into_the_summary(self):
        self.assertIn('announceNewLowStock(s.ingredient_low_stock)', self.html)
        self.assertIn('window.KDMPoll.addedIds', self.html)
        # No SSE listener may remain for ingredient low stock.
        self.assertNotIn("RealtimeConnection.on('ingredient_low'", self.html)

    def test_dashboard_feed_pauses_while_the_tab_is_hidden(self):
        self.assertIn('data-live-hidden="pause"', self.html)
        self.assertIn("body.liveHidden === 'pause'", self.realtime_js)
        self.assertIn(
            'hiddenInterval: pauseHiddenFeed ? null : 30000', self.realtime_js,
        )

    def test_dashboard_opts_into_reload_after_a_forced_resync(self):
        # Audit C3: a forced resync replaces the feed's position, so rows
        # changed in between are skipped. The dashboard can rebuild itself.
        self.assertIn('data-live-resync="reload"', self.html)
        self.assertIn("body.liveResync === 'reload'", self.realtime_js)
        self.assertIn('onResync:', self.realtime_js)

    def test_other_staff_pages_keep_the_slower_hidden_interval(self):
        html = self.client.get(reverse('orders:order_list')).content.decode()
        self.assertNotIn('data-live-hidden="pause"', html)

    def test_sidebar_badge_keeps_a_single_owner(self):
        # The dashboard must not write #sidebar-pending-count (no such
        # element); TopbarOrderBadge owns #sidebar-awaiting-badge.
        self.assertNotIn('sidebar-pending-count', self.html)
        self.assertIn("getElementById('sidebar-awaiting-badge')", self.realtime_js)


class PollingAllowlistTests(TestCase):
    """The allowlist must name the routes the browser actually polls."""

    def test_dashboard_routes_are_allowlisted(self):
        self.assertIn('/dashboard/summary/', POLLING_PATH_PREFIXES)
        self.assertIn('/dashboard/chart-data/', POLLING_PATH_PREFIXES)

    def test_dead_dashboard_prefix_is_gone(self):
        self.assertNotIn('/dashboard/api/', POLLING_PATH_PREFIXES)

    def test_is_poll_request_matches_a_marked_dashboard_summary(self):
        factory = RequestFactory()

        marked = factory.get('/dashboard/summary/', **POLL)
        unmarked = factory.get('/dashboard/summary/')

        self.assertTrue(is_poll_request(marked))
        self.assertFalse(is_poll_request(unmarked))
