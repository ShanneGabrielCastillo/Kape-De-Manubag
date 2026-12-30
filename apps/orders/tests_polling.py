"""Tests for the read-only order polling backend (Stage 1).

Covers the baseline contract (page-render boundaries, fallback, clamping),
the signed cursor/watermark protocol, the updated_at write paths the feed
depends on, and the page-render boundary exposed by the order list.

The PostgreSQL-only commit-visibility race lives in
``apps/orders/tests_polling_pg.py`` — SQLite cannot demonstrate MVCC
invisibility, so it must not pretend to.
"""

import re
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.core.files.uploadedfile import InMemoryUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.accounts.otp_test_support import establish_otp_proof, make_user
from apps.dashboard.views import _load_widgets
from apps.orders import polling
from apps.orders.models import Order, OrderItem


BASELINE_URL = '/orders/api/live/baseline/'
FEED_URL = '/orders/api/live/'
POLL_HEADER = {'HTTP_X_KDM_POLL': '1'}


def _make_order(**overrides):
    data = {
        'customer_name': 'Polling Test',
        'order_type': 'dine_in',
        'status': 'awaiting_payment',
        'subtotal': Decimal('10.00'),
        'total': Decimal('10.00'),
    }
    data.update(overrides)
    return Order.objects.create(**data)


def _make_item(order, name='Test Item', quantity=1,
               unit_price=Decimal('10.00')):
    """Create one OrderItem without requiring a Product (FK is nullable)."""
    return OrderItem.objects.create(
        order=order, product=None, product_name=name,
        unit_price=unit_price, quantity=quantity,
    )


def _fake_screenshot(name='proof.jpg'):
    """A real 1x1 JPEG so the proof-image validator passes."""
    from PIL import Image

    buf = BytesIO()
    Image.new('RGB', (1, 1), color=(200, 100, 50)).save(buf, format='JPEG')
    buf.seek(0)
    return InMemoryUploadedFile(
        buf, 'gcash_proof', name, 'image/jpeg', buf.getbuffer().nbytes, None,
    )


class PollingTestBase(TestCase):
    def setUp(self):
        self.admin = make_user(
            username='poll_admin', password='x', role='admin',
        )
        establish_otp_proof(self.client, self.admin)

    def _baseline(self, **params):
        return self.client.get(BASELINE_URL, params)

    def _feed(self, **params):
        return self.client.get(FEED_URL, params)


# ── Baseline contract ──────────────────────────────────────────────────────

class OrderLiveBaselineTests(PollingTestBase):

    def test_page_max_is_echoed_instead_of_endpoint_max(self):
        orders = [_make_order() for _ in range(3)]
        boundary = orders[1].pk

        data = self._baseline(page_max_order_id=boundary).json()

        self.assertEqual(data['baseline_max_order_id'], boundary)
        self.assertLess(boundary, orders[2].pk)

    def test_page_max_is_clamped_to_current_max(self):
        order = _make_order()

        data = self._baseline(page_max_order_id=order.pk + 500).json()

        self.assertEqual(data['baseline_max_order_id'], order.pk)

    def test_zero_page_max_is_a_valid_boundary(self):
        """An empty rendered page sends 0; that must not mean "absent"."""
        _make_order()

        data = self._baseline(page_max_order_id=0).json()

        self.assertEqual(data['baseline_max_order_id'], 0)

    def test_order_visible_during_page_load_with_zero_boundary_is_new(self):
        """Page rendered empty, order committed before the baseline."""
        rendered_at = timezone.now()

        committed_during_load = _make_order()

        data = self._baseline(
            page_max_order_id=0,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        self.assertEqual(data['baseline_max_order_id'], 0)
        self.assertGreater(
            committed_during_load.pk, data['baseline_max_order_id'],
        )

    def test_fallback_without_page_parameters(self):
        orders = [_make_order() for _ in range(2)]

        data = self._baseline().json()

        self.assertEqual(data['baseline_max_order_id'], orders[-1].pk)
        self.assertLess(
            abs(data['baseline_ts'] - timezone.now().timestamp()), 5,
        )

    def test_iso_page_timestamp_is_echoed(self):
        rendered_at = timezone.now() - timedelta(minutes=2)

        data = self._baseline(
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        self.assertLess(abs(data['baseline_ts'] - rendered_at.timestamp()), 1)

    def test_epoch_page_timestamp_is_accepted(self):
        rendered_at = timezone.now() - timedelta(seconds=30)

        data = self._baseline(
            page_rendered_at=str(rendered_at.timestamp()),
        ).json()

        self.assertLess(abs(data['baseline_ts'] - rendered_at.timestamp()), 1)

    def test_future_page_timestamp_is_clamped_to_now(self):
        data = self._baseline(
            page_rendered_at=(timezone.now() + timedelta(minutes=5)).isoformat(),
        ).json()

        self.assertLessEqual(
            data['baseline_ts'], timezone.now().timestamp() + 1,
        )

    def test_old_page_timestamp_is_clamped_to_the_window(self):
        data = self._baseline(
            page_rendered_at=(timezone.now() - timedelta(minutes=30)).isoformat(),
        ).json()

        expected = timezone.now().timestamp() - polling.PAGE_RENDER_WINDOW_SECONDS
        self.assertLess(abs(data['baseline_ts'] - expected), 10)

    def test_invalid_page_timestamp_falls_back_to_now(self):
        data = self._baseline(page_rendered_at='not-a-timestamp').json()

        self.assertLess(
            abs(data['baseline_ts'] - timezone.now().timestamp()), 5,
        )

    def test_sections_carry_order_counts(self):
        _make_order(status='awaiting_payment')
        _make_order(status='preparing')

        data = self._baseline().json()

        self.assertEqual(
            data['sections']['orders'], {'pending': 1, 'preparing': 1},
        )

    def test_order_committed_after_page_render_before_baseline_is_new(self):
        """Mirror race: visible at baseline, absent from the rendered page."""
        rendered = _make_order()
        page_max = rendered.pk
        rendered_at = timezone.now()

        # Commits after the page's max was computed but before the baseline.
        committed_during_load = _make_order()

        data = self._baseline(
            page_max_order_id=page_max,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        self.assertEqual(data['baseline_max_order_id'], page_max)
        self.assertGreater(
            committed_during_load.pk, data['baseline_max_order_id'],
        )

    def test_large_baseline_set_marks_no_existing_order_new(self):
        orders = [_make_order() for _ in range(250)]

        data = self._baseline().json()

        boundary = data['baseline_max_order_id']
        self.assertEqual(boundary, max(order.pk for order in orders))
        self.assertEqual(
            [order.pk for order in orders if order.pk > boundary], [],
        )

    # --- C8: watermark components must come from the same row ---

    def _diverged_orders(self):
        """MAX(updated_at) and MAX(pk) on different rows, deterministic.

        Returns (anchor_order, max_pk_order) where anchor_order holds the
        greatest (updated_at, pk) pair and max_pk_order holds the greatest
        pk but an older updated_at.

        Both objects are refreshed from the database so their updated_at
        fields reflect the values actually written.
        """
        base = timezone.now() - timedelta(hours=1)

        low = _make_order()                       # low pk, newest updated_at
        high = _make_order()                      # high pk, older updated_at
        Order.objects.filter(pk=low.pk).update(
            updated_at=base + timedelta(seconds=30),
        )
        Order.objects.filter(pk=high.pk).update(
            updated_at=base + timedelta(seconds=10),
        )
        low.refresh_from_db()
        high.refresh_from_db()
        return low, high

    def test_watermark_components_come_from_the_same_row(self):
        """C8: MAX(updated_at) and MAX(pk) can belong to different orders.

        The watermark must encode the actual row with the greatest
        (updated_at, pk) pair, not a component-wise mix of two rows.
        """
        low, high = self._diverged_orders()

        data = self._baseline().json()

        watermark_ts, watermark_pk = polling.decode_cursor(
            data['watermark'], polling.KIND_WATERMARK,
        )

        # `low` has the newest updated_at; `high` has the higher pk but an
        # older timestamp, so the anchor must be `low`.
        self.assertEqual(watermark_pk, low.pk)
        self.assertEqual(watermark_ts, low.updated_at)

    def test_watermark_pk_is_not_max_pk_when_rows_diverge(self):
        """C8: the mismatched pair must never leak into the watermark."""
        low, high = self._diverged_orders()

        data = self._baseline().json()

        watermark_ts, watermark_pk = polling.decode_cursor(
            data['watermark'], polling.KIND_WATERMARK,
        )

        self.assertNotEqual(watermark_pk, high.pk,
                            'the watermark pk must not be MAX(pk) when the '
                            'max-pk row has an older updated_at')
        self.assertLess(watermark_pk, high.pk)
        self.assertEqual(watermark_pk, low.pk)

    def test_baseline_max_order_id_still_uses_max_pk(self):
        """C8 must not change the new-order classification boundary."""
        low, high = self._diverged_orders()

        data = self._baseline().json()

        # baseline_max_order_id is independent of the watermark: it is the
        # highest pk across all orders (used to classify new rows).
        self.assertEqual(data['baseline_max_order_id'], high.pk)

    def test_watermark_advances_from_a_matched_position(self):
        """C8: with a real-row watermark, a quiet cycle can advance past it.

        Before the fix, a watermark of (MAX(updated_at), MAX(pk)) could not
        be advanced by any row (no row had that pk at that timestamp), so
        the position froze and every cycle re-scanned the same overlap.
        With the anchor row's real pair, a cycle that reaches a row at a
        later position advances the watermark.
        """
        low, high = self._diverged_orders()

        baseline = self._baseline(page_max_order_id=high.pk).json()
        wm_ts, wm_pk = polling.decode_cursor(
            baseline['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(wm_pk, low.pk)

        # An order arrives after the baseline, at a later position.
        newer = _make_order()
        Order.objects.filter(pk=newer.pk).update(
            updated_at=low.updated_at + timedelta(seconds=60),
        )
        newer.refresh_from_db()

        cycle = self._feed(watermark=baseline['watermark']).json()
        next_ts, next_pk = polling.decode_cursor(
            cycle['watermark'], polling.KIND_WATERMARK,
        )

        # The completed cycle advanced to the newest row's real position.
        self.assertEqual(next_pk, newer.pk)
        self.assertEqual(next_ts, newer.updated_at)

    def test_empty_table_falls_back_to_overlap_watermark(self):
        """No orders at all: the fallback watermark must remain intact."""
        data = self._baseline().json()

        self.assertEqual(data['baseline_max_order_id'], 0)
        self.assertEqual(data['sections']['orders']['pending'], 0)
        self.assertEqual(data['sections']['orders']['preparing'], 0)

        # The watermark is (now - OVERLAP_SECONDS, pk 0), and the feed
        # accepts it.
        wm_ts, wm_pk = polling.decode_cursor(
            data['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(wm_pk, 0)
        self.assertAlmostEqual(
            (timezone.now() - wm_ts).total_seconds(),
            polling.OVERLAP_SECONDS,
            delta=5,
        )
        feed = self._feed(watermark=data['watermark'])
        self.assertEqual(feed.status_code, 200)


# ── Feed / cursor protocol ─────────────────────────────────────────────────

class OrderLiveFeedTests(PollingTestBase):

    def test_new_order_after_baseline_is_returned_and_new(self):
        first = _make_order()
        baseline = self._baseline(page_max_order_id=first.pk).json()

        new_order = _make_order()
        data = self._feed(watermark=baseline['watermark']).json()

        row = next(
            r for r in data['orders'] if r['order_id'] == new_order.pk
        )
        self.assertGreater(row['order_id'], baseline['baseline_max_order_id'])

    # --- C9: queue_number and item_count in the feed payload ---

    def test_feed_row_includes_queue_number(self):
        """C9: a polled row carries the short queue number (Stage 1 parity).

        The new-order toast reads ``queue_number || order_number``; without
        the field every staff page showed the long KDM order number.
        """
        first = _make_order()
        baseline = self._baseline(page_max_order_id=first.pk).json()

        new_order = _make_order()
        data = self._feed(watermark=baseline['watermark']).json()

        row = next(r for r in data['orders'] if r['order_id'] == new_order.pk)

        self.assertEqual(row['queue_number'], new_order.queue_number)
        self.assertIsInstance(row['queue_number'], int)
        self.assertGreater(row['queue_number'], 0)

    def test_feed_row_includes_item_count(self):
        """C9: the Items column of a live-inserted row needs the count.

        Server-rendered rows show ``N items``; polled rows previously
        showed a dash because the field was never sent.
        """
        first = _make_order()
        baseline = self._baseline(page_max_order_id=first.pk).json()

        with_items = _make_order()
        for index in range(3):
            _make_item(with_items, name='Item %d' % index)
        without_items = _make_order()

        data = self._feed(watermark=baseline['watermark']).json()

        row_with = next(
            r for r in data['orders'] if r['order_id'] == with_items.pk
        )
        row_without = next(
            r for r in data['orders'] if r['order_id'] == without_items.pk
        )

        self.assertEqual(row_with['item_count'], 3)
        self.assertIsInstance(row_with['item_count'], int)
        self.assertEqual(row_without['item_count'], 0)

    def test_legacy_null_queue_number_is_serialized_as_null(self):
        """C9: rows predating the queue_number field serialize as null.

        The client falls back to order_number for those — the same contract
        the Stage 1 broadcast had.
        """
        first = _make_order()
        baseline = self._baseline(page_max_order_id=first.pk).json()

        legacy = _make_order()
        # Bypass save(): a queryset update simulates a legacy row that
        # never had a queue number.
        Order.objects.filter(pk=legacy.pk).update(queue_number=None)

        data = self._feed(watermark=baseline['watermark']).json()
        row = next(r for r in data['orders'] if r['order_id'] == legacy.pk)

        self.assertIsNone(row['queue_number'])

    def test_item_count_annotation_preserves_pagination(self):
        """C9: the group-by annotation must not duplicate or reorder rows.

        Multiple batches, every order carrying items: each order is
        delivered exactly once and its count is correct.
        """
        baseline = self._baseline().json()
        orders = self._five_orders()
        counts = {}
        for index, order in enumerate(orders):
            count = (index % 3) + 1        # 1, 2, 3, 1, 2
            for item_index in range(count):
                _make_item(order, name='Item %d' % item_index)
            counts[order.pk] = count

        seen = []
        cursor = None
        watermark = baseline['watermark']
        for _ in range(10):
            params = {'watermark': watermark, 'limit': 2}
            if cursor:
                params['cursor'] = cursor
            data = self._feed(**params).json()
            seen.extend(data['orders'])
            if not data['has_more']:
                break
            cursor = data['next_cursor']
        else:
            self.fail('pagination did not terminate')

        ids = [row['order_id'] for row in seen]
        self.assertEqual(len(ids), len(set(ids)),
                         'an order must never appear twice across batches')
        self.assertEqual(len(ids), len(orders))

        by_id = {row['order_id']: row for row in seen}
        self.assertEqual(set(by_id), {order.pk for order in orders})
        for order in orders:
            self.assertEqual(by_id[order.pk]['item_count'], counts[order.pk])

    def test_backdated_created_at_is_still_classified_new(self):
        """The race case: created_at predates the baseline, id does not."""
        first = _make_order()
        baseline = self._baseline(page_max_order_id=first.pk).json()

        late = _make_order()
        # Simulate the insert having happened before the baseline, while its
        # commit (and therefore visibility) came afterwards.
        Order.objects.filter(pk=late.pk).update(
            created_at=timezone.now() - timedelta(minutes=5),
        )

        data = self._feed(watermark=baseline['watermark']).json()
        row = next(r for r in data['orders'] if r['order_id'] == late.pk)

        self.assertLess(row['created_at_ts'], baseline['baseline_ts'])
        self.assertGreater(row['order_id'], baseline['baseline_max_order_id'])

    def test_existing_order_update_is_status_not_new(self):
        order = _make_order()
        baseline = self._baseline(page_max_order_id=order.pk).json()

        Order.objects.filter(pk=order.pk).update(
            status='preparing',
            updated_at=timezone.now() + timedelta(seconds=1),
        )

        data = self._feed(watermark=baseline['watermark']).json()
        row = next(r for r in data['orders'] if r['order_id'] == order.pk)

        self.assertLessEqual(
            row['order_id'], baseline['baseline_max_order_id'],
        )
        self.assertGreaterEqual(row['updated_at_ts'], baseline['baseline_ts'])

    def _five_orders(self):
        orders = [_make_order() for _ in range(5)]
        base = timezone.now()
        for index, order in enumerate(orders):
            Order.objects.filter(pk=order.pk).update(
                updated_at=base + timedelta(seconds=index),
            )
        return orders

    def test_pagination_returns_each_row_exactly_once(self):
        baseline = self._baseline().json()
        orders = self._five_orders()

        seen = []
        cursor = None
        watermark = baseline['watermark']
        for _ in range(10):
            params = {'watermark': watermark, 'limit': 2}
            if cursor:
                params['cursor'] = cursor
            data = self._feed(**params).json()
            seen.extend(row['order_id'] for row in data['orders'])
            if not data['has_more']:
                break
            cursor = data['next_cursor']
        else:
            self.fail('pagination did not terminate')

        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), {order.pk for order in orders})

    def test_watermark_is_not_advanced_mid_cycle(self):
        baseline = self._baseline().json()
        self._five_orders()
        watermark = baseline['watermark']

        first_page = self._feed(watermark=watermark, limit=2).json()
        self.assertTrue(first_page['has_more'])
        self.assertEqual(first_page['watermark'], watermark)

        second_page = self._feed(
            watermark=watermark, cursor=first_page['next_cursor'], limit=2,
        ).json()
        self.assertTrue(second_page['has_more'])
        self.assertEqual(second_page['watermark'], watermark)

        last_page = self._feed(
            watermark=watermark, cursor=second_page['next_cursor'], limit=2,
        ).json()
        self.assertFalse(last_page['has_more'])
        self.assertIsNone(last_page['next_cursor'])
        self.assertNotEqual(last_page['watermark'], watermark)

    def test_new_cycle_rescans_the_overlap(self):
        order = _make_order()
        baseline = self._baseline().json()

        first_cycle = self._feed(watermark=baseline['watermark']).json()
        self.assertFalse(first_cycle['has_more'])

        second_cycle = self._feed(
            watermark=first_cycle['watermark'],
        ).json()
        self.assertIn(
            order.pk, [row['order_id'] for row in second_cycle['orders']],
        )

    # ── D8: the five-minute overlap ────────────────────────────────────

    def _anchored_watermark(self):
        """Baseline on a single committed row and return (baseline, W).

        W is the watermark's actual timestamp, so every boundary below is
        derived from the real position the endpoint will use — never from a
        hard-coded clock value.
        """
        anchor = _make_order()
        baseline = self._baseline().json()
        wm_ts, wm_pk = polling.decode_cursor(
            baseline['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(wm_pk, anchor.pk)
        return baseline, wm_ts

    def test_overlap_window_is_300_seconds(self):
        self.assertEqual(polling.OVERLAP_SECONDS, 300)

    def test_row_inside_the_overlap_is_returned(self):
        baseline, wm_ts = self._anchored_watermark()
        inside = _make_order()
        Order.objects.filter(pk=inside.pk).update(
            updated_at=wm_ts - timedelta(seconds=299),
        )

        data = self._feed(watermark=baseline['watermark']).json()
        self.assertIn(
            inside.pk, [row['order_id'] for row in data['orders']],
        )

    def test_row_exactly_at_the_overlap_floor_is_returned(self):
        """The floor timestamp is inclusive because start_pk is 0."""
        baseline, wm_ts = self._anchored_watermark()
        floor = wm_ts - timedelta(seconds=polling.OVERLAP_SECONDS)
        at_floor = _make_order()
        Order.objects.filter(pk=at_floor.pk).update(updated_at=floor)

        data = self._feed(watermark=baseline['watermark']).json()
        self.assertIn(
            at_floor.pk, [row['order_id'] for row in data['orders']],
            'updated_at == watermark - OVERLAP_SECONDS must be included: '
            'the keyset predicate accepts pk > 0 on the boundary timestamp',
        )

    def test_row_one_microsecond_before_the_floor_is_excluded(self):
        baseline, wm_ts = self._anchored_watermark()
        floor = wm_ts - timedelta(seconds=polling.OVERLAP_SECONDS)
        outside = _make_order()
        Order.objects.filter(pk=outside.pk).update(
            updated_at=floor - timedelta(microseconds=1),
        )

        data = self._feed(watermark=baseline['watermark']).json()
        self.assertNotIn(
            outside.pk, [row['order_id'] for row in data['orders']],
            'a row one microsecond older than the overlap floor is outside '
            'the scan window',
        )

    def test_baseline_with_stale_order_yields_a_usable_watermark(self):
        """A quiet day: newest order is >24h old, polling must still start."""
        stale = _make_order()
        Order.objects.filter(pk=stale.pk).update(
            updated_at=timezone.now() - timedelta(hours=30),
        )

        baseline = self._baseline(page_max_order_id=stale.pk).json()

        first = self._feed(watermark=baseline['watermark'])
        self.assertEqual(first.status_code, 200)
        self.assertIn(
            stale.pk, [row['order_id'] for row in first.json()['orders']],
        )

        second = self._feed(watermark=first.json()['watermark'])
        self.assertEqual(second.status_code, 200)

        # Neither quiet cycle regresses (or advances past) the position.
        self.assertEqual(
            polling.decode_cursor(
                first.json()['watermark'], polling.KIND_WATERMARK,
            ),
            polling.decode_cursor(
                second.json()['watermark'], polling.KIND_WATERMARK,
            ),
        )

    def test_quiet_cycles_keep_the_same_watermark_position(self):
        baseline = self._baseline().json()

        first = self._feed(watermark=baseline['watermark']).json()
        second = self._feed(watermark=first['watermark']).json()

        self.assertEqual(first['orders'], [])
        self.assertEqual(second['orders'], [])
        self.assertEqual(
            polling.decode_cursor(first['watermark'], polling.KIND_WATERMARK),
            polling.decode_cursor(second['watermark'], polling.KIND_WATERMARK),
        )

    def test_polling_responses_are_never_cached(self):
        baseline = self._baseline()
        self.assertEqual(baseline['Cache-Control'], 'no-store')

        feed = self._feed(watermark=baseline.json()['watermark'])
        self.assertEqual(feed['Cache-Control'], 'no-store')

    def test_polling_error_responses_are_never_cached(self):
        watermark = self._baseline().json()['watermark']
        responses = [
            self._feed(),                       # watermark_required
            self._feed(watermark='not-a-token'),  # invalid_cursor
            self._feed(watermark=watermark, batch='x'),  # invalid_parameter
        ]

        for response in responses:
            with self.subTest(status=response.status_code):
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Cache-Control'], 'no-store')

    def test_batch_budget_exhausted_requests_resync(self):
        baseline = self._baseline().json()

        data = self._feed(
            watermark=baseline['watermark'],
            batch=polling.MAX_BATCHES + 1,
        ).json()

        self.assertTrue(data['resync_required'])
        self.assertEqual(data['orders'], [])
        self.assertEqual(data['watermark'], baseline['watermark'])

    def test_limit_is_bounded(self):
        self._five_orders()
        baseline = self._baseline().json()

        data = self._feed(
            watermark=baseline['watermark'], limit=100000,
        ).json()

        self.assertLessEqual(len(data['orders']), polling.BATCH_SIZE)

    # --- validation ---

    def test_missing_watermark_is_rejected(self):
        response = self._feed()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'watermark_required')

    def test_malformed_watermark_is_rejected(self):
        response = self._feed(watermark='not-a-token')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_page_cursor_is_not_accepted_as_watermark(self):
        token = polling.encode_page_cursor(timezone.now(), 1)

        response = self._feed(watermark=token)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_watermark_is_not_accepted_as_page_cursor(self):
        baseline = self._baseline().json()

        response = self._feed(
            watermark=baseline['watermark'], cursor=baseline['watermark'],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_future_watermark_is_rejected(self):
        token = polling.encode_watermark(
            timezone.now() + timedelta(minutes=10), 1,
        )

        response = self._feed(watermark=token)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_old_watermark_position_is_accepted(self):
        """The 24 h bound is on the token, not the row timestamp it encodes."""
        token = polling.encode_watermark(
            timezone.now() - timedelta(hours=25), 1,
        )

        response = self._feed(watermark=token)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['resync_required'])

    def test_old_page_cursor_position_is_rejected(self):
        baseline = self._baseline().json()
        token = polling.encode_page_cursor(
            timezone.now() - timedelta(hours=25), 1,
        )

        response = self._feed(
            watermark=baseline['watermark'], cursor=token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_expired_signature_is_rejected(self):
        baseline = self._baseline().json()

        with mock.patch.object(polling, 'CURSOR_MAX_AGE_SECONDS', -1):
            response = self._feed(watermark=baseline['watermark'])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_invalid_batch_is_rejected(self):
        baseline = self._baseline().json()

        response = self._feed(watermark=baseline['watermark'], batch='abc')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_parameter')

    # --- Gap fix: first-cycle scan floor respects page_rendered_at ------

    def test_update_after_page_render_outside_overlap_is_found(self):
        """Gap fix: an update older than the plain overlap must still be
        returned by the first feed cycle via the page-render floor.

        Scenario: the page renders at T.  Order Y (existing, on the rendered
        page) is updated at T+2s.  Order B (also on the page) is updated much
        later at T+305s, so the baseline watermark anchors to B and the 300s
        overlap floor lands at T+5s — past Y's update at T+2s.  Without the
        fix, Y's update is skipped on the first cycle.
        """
        rendered_at = timezone.now() - timedelta(minutes=5)

        # B is created first so it holds a lower pk than Y? No — pk order
        # does not matter here; both existed before the page rendered.
        y = _make_order()                       # the missed-update victim
        b = _make_order()                        # the later-updated anchor

        # Y is updated shortly after page render.
        Order.objects.filter(pk=y.pk).update(
            updated_at=rendered_at + timedelta(seconds=2),
        )
        # B is updated much later — far past Y — so the baseline anchor is B.
        Order.objects.filter(pk=b.pk).update(
            updated_at=rendered_at + timedelta(seconds=305),
        )

        baseline = self._baseline(
            page_max_order_id=b.pk,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        # The plain overlap alone starts at T+5s, so Y is outside it.  This
        # assertion keeps the test tied to the page-render catch-up instead
        # of passing just because the overlap happens to be wide enough.
        plain = self._feed(watermark=baseline['watermark']).json()
        self.assertNotIn(
            y.pk, [row['order_id'] for row in plain['orders']],
            'Y must be outside the plain overlap floor, otherwise this test '
            'does not exercise the page-render floor',
        )

        # First feed cycle passes page_rendered_at alongside the watermark.
        data = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        ids = [row['order_id'] for row in data['orders']]
        self.assertIn(y.pk, ids,
                      'an update 303s before the baseline (outside the 300s '
                      'overlap) must still be returned on the first cycle')

    def test_update_after_page_render_is_classified_as_update(self):
        """The gap-fix row is an update, not a new order.

        The victim order's pk is below the baseline boundary (it existed at
        page render), so the client classifies it as an existing-order
        update.  The feed row proves the server returned it; the client-side
        classification follows order_id > baseline_max_order_id.
        """
        rendered_at = timezone.now() - timedelta(minutes=5)

        y = _make_order()
        b = _make_order()
        Order.objects.filter(pk=y.pk).update(
            updated_at=rendered_at + timedelta(seconds=2),
        )
        Order.objects.filter(pk=b.pk).update(
            updated_at=rendered_at + timedelta(seconds=65),
        )

        baseline = self._baseline(
            page_max_order_id=b.pk,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        # y.pk < b.pk = boundary → update, not new.
        self.assertLess(y.pk, baseline['baseline_max_order_id'])

        data = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        row = next(r for r in data['orders'] if r['order_id'] == y.pk)
        self.assertLessEqual(
            row['order_id'], baseline['baseline_max_order_id'],
            'the gap-fix row must be classified as an update (pk at or '
            'below the boundary), never as a new order',
        )

    def test_new_order_with_backdated_created_at_is_still_new(self):
        """Gap fix must not change new-order classification.

        An order created after the page-render boundary is new by
        order_id > baseline_max_order_id — even if its created_at predates
        the baseline timestamp (the commit race the pk classifier exists
        for).  The extended scan floor returns it on the first cycle and
        the pk rule classifies it as new.
        """
        rendered_at = timezone.now() - timedelta(minutes=5)

        first = _make_order()
        Order.objects.filter(pk=first.pk).update(
            updated_at=rendered_at + timedelta(seconds=30),
        )

        baseline = self._baseline(
            page_max_order_id=first.pk,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        # The new order commits after the baseline; its created_at is
        # backdated to before the page even rendered (the uncommitted-
        # insert race: created_at is assigned at INSERT time, before the
        # commit, so it can predate the baseline timestamp even though
        # the row only became visible after it).
        new_order = _make_order()
        Order.objects.filter(pk=new_order.pk).update(
            created_at=rendered_at - timedelta(seconds=60),
            updated_at=rendered_at + timedelta(seconds=70),
        )

        data = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        row = next(r for r in data['orders'] if r['order_id'] == new_order.pk)
        self.assertGreater(
            row['order_id'], baseline['baseline_max_order_id'],
            'a post-boundary order is new regardless of created_at',
        )
        self.assertLess(
            row['created_at_ts'], baseline['baseline_ts'],
            'its created_at still predates the baseline (commit race)',
        )

    def test_first_cycle_with_page_ts_paginates_and_advances(self):
        """Pagination and watermark advance still work from the extended floor.

        Multiple batches from the page-render floor: every row delivered
        exactly once, and the completed cycle commits the newest position.
        """
        rendered_at = timezone.now() - timedelta(minutes=5)

        # Five orders, each with a distinct updated_at in the scan window,
        # strictly increasing with pk so the final delivered row is the
        # highest-pk order and the committed watermark lands on it.
        orders = [_make_order() for _ in range(5)]
        for index, order in enumerate(orders):
            Order.objects.filter(pk=order.pk).update(
                updated_at=rendered_at + timedelta(seconds=9 + index),
            )
        first = orders[0]

        baseline = self._baseline(
            page_max_order_id=first.pk,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        seen = []
        cursor = None
        watermark = baseline['watermark']
        for _ in range(10):
            params = {
                'watermark': watermark,
                'limit': 2,
                'page_rendered_at': rendered_at.isoformat(),
            }
            if cursor:
                params['cursor'] = cursor
            data = self._feed(**params).json()
            seen.extend(row['order_id'] for row in data['orders'])
            if not data['has_more']:
                break
            cursor = data['next_cursor']
        else:
            self.fail('pagination did not terminate')

        self.assertEqual(len(seen), len(set(seen)),
                         'no row delivered twice across batches')
        self.assertEqual(set(seen), {o.pk for o in orders})

        # The committed watermark advanced to the newest delivered row.
        newest = max(orders, key=lambda o: o.pk)
        next_ts, next_pk = polling.decode_cursor(
            data['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(next_pk, newest.pk)

    def test_first_cycle_without_page_ts_keeps_overlap_floor(self):
        """Absence of page_rendered_at: the plain overlap floor still applies.

        Old clients (or a continuation retry) that do not send the parameter
        get exactly the previous behaviour with the configured overlap.
        """
        baseline = self._baseline().json()

        # An order updated 30s before now — inside the overlap.
        o = _make_order()
        Order.objects.filter(pk=o.pk).update(
            updated_at=timezone.now() - timedelta(seconds=30),
        )

        data = self._feed(watermark=baseline['watermark']).json()
        ids = [row['order_id'] for row in data['orders']]
        self.assertIn(o.pk, ids,
                      'an update within the overlap must be found even '
                      'without the page_rendered_at parameter')

    def test_invalid_page_ts_on_feed_is_ignored_safely(self):
        """A malformed page_rendered_at on the feed falls back to overlap-only.

        parse_page_timestamp returns None for garbage; the server must use
        the plain overlap floor, never a crash.
        """
        baseline = self._baseline().json()

        response = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at='not-a-timestamp',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['resync_required'])

    def test_excessively_old_page_ts_is_still_safe(self):
        """A page timestamp older than the render window cannot force an
        unbounded historical scan on the feed.

        The clamp: the effective floor is never older than
        PAGE_RENDER_WINDOW_SECONDS before now, so a client-controlled
        timestamp cannot drag the scan arbitrarily far back.  An update
        older than the window is NOT returned; a recent one is.
        """
        # An update 20 minutes ago — outside the 15-minute render window.
        old = _make_order()
        Order.objects.filter(pk=old.pk).update(
            updated_at=timezone.now() - timedelta(minutes=20),
        )
        # An update 10 minutes ago — inside the window.
        recent = _make_order()
        Order.objects.filter(pk=recent.pk).update(
            updated_at=timezone.now() - timedelta(minutes=10),
        )

        rendered_at = timezone.now() - timedelta(minutes=30)
        baseline = self._baseline(
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        data = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        ids = [row['order_id'] for row in data['orders']]
        self.assertIn(recent.pk, ids,
                      'an update inside the render window must be found')
        self.assertNotIn(old.pk, ids,
                         'an update outside the 15-minute render window '
                         'must not be scanned even with an old page_ts')
        self.assertLessEqual(len(data['orders']), polling.BATCH_SIZE)

    def test_multipage_initial_catchup_pages_use_keyset_cursor(self):
        """A multi-page initial catch-up applies the wider floor only to
        its first request.

        The first request (no cursor, page_rendered_at present) scans from
        the page-render floor; the continuation carries the signed cursor
        and resumes strictly after the last row — the page timestamp is
        neither needed nor applied.  Every row is delivered exactly once.
        """
        rendered_at = timezone.now() - timedelta(minutes=5)

        orders = [_make_order() for _ in range(5)]
        for index, order in enumerate(orders):
            Order.objects.filter(pk=order.pk).update(
                updated_at=rendered_at + timedelta(seconds=9 + index),
            )

        baseline = self._baseline(
            page_max_order_id=orders[0].pk,
            page_rendered_at=rendered_at.isoformat(),
        ).json()

        # First request: wider floor via page_rendered_at, limit 2.
        first = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=rendered_at.isoformat(),
            limit=2,
        ).json()
        self.assertTrue(first['has_more'])
        self.assertIsNotNone(first['next_cursor'])

        # Continuation: cursor only — NO page_rendered_at parameter.
        second = self._feed(
            watermark=baseline['watermark'],
            cursor=first['next_cursor'],
            limit=2,
        ).json()
        self.assertTrue(second['has_more'])

        third = self._feed(
            watermark=baseline['watermark'],
            cursor=second['next_cursor'],
            limit=2,
        ).json()
        self.assertFalse(third['has_more'])

        seen = [row['order_id'] for row in
                (first['orders'] + second['orders'] + third['orders'])]
        self.assertEqual(len(seen), len(set(seen)),
                         'no row delivered twice across the catch-up pages')
        self.assertEqual(set(seen), {o.pk for o in orders})

        # The completed catch-up cycle committed the newest watermark.
        next_ts, next_pk = polling.decode_cursor(
            third['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(next_pk, orders[-1].pk)


# ── Page-render boundary plumbing ──────────────────────────────────────────

class PageBoundaryRenderingTests(PollingTestBase):

    def test_order_list_embeds_the_boundary(self):
        order = _make_order()

        response = self.client.get('/orders/manage/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f'data-page-max-order-id="{order.pk}"',
        )
        self.assertContains(response, 'data-page-rendered-at="')

    def test_dashboard_exposes_boundary_only_on_page_render(self):
        order = _make_order()

        page_widgets, _ = _load_widgets(include_recent=True)
        summary_widgets, _ = _load_widgets(include_recent=False)

        self.assertEqual(page_widgets['page_max_order_id'], order.pk)
        self.assertIn('page_rendered_at', page_widgets)
        self.assertNotIn('page_max_order_id', summary_widgets)
        self.assertNotIn('page_rendered_at', summary_widgets)

    def test_dashboard_embeds_the_boundary(self):
        order = _make_order()

        response = self.client.get('/dashboard/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f'data-page-max-order-id="{order.pk}"',
        )

    def test_pos_embeds_render_time_boundary(self):
        """D13: the POS classifies against its render-time boundary.

        The page-render boundary is taken before the POS page is served, so an
        order committed after the render but before the baseline must stay
        above ``baseline_max_order_id``.  Using the extracted attributes (not
        the baseline's own maximum) also proves the values are usable by the
        polling client.
        """
        first = _make_order()

        response = self.client.get('/orders/pos/')

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        max_match = re.search(r'data-page-max-order-id="(\d+)"', html)
        ts_match = re.search(r'data-page-rendered-at="([^"]+)"', html)
        self.assertIsNotNone(max_match, 'POS must expose page_max_order_id')
        self.assertIsNotNone(ts_match, 'POS must expose page_rendered_at')
        page_max_order_id = int(max_match.group(1))
        page_rendered_at = ts_match.group(1)
        self.assertEqual(page_max_order_id, first.pk)

        # An order committed after the POS page rendered.
        second = _make_order()
        self.assertGreater(second.pk, first.pk)

        # Without the page boundary the endpoint maximum would be the later
        # order, which is exactly the pre-D13 POS behaviour.
        fallback = self._baseline().json()
        self.assertEqual(fallback['baseline_max_order_id'], second.pk)

        baseline = self._baseline(
            page_max_order_id=page_max_order_id,
            page_rendered_at=page_rendered_at,
        ).json()
        self.assertEqual(baseline['baseline_max_order_id'], first.pk)
        self.assertNotEqual(baseline['baseline_max_order_id'], second.pk)

        # The POS client's first cycle sends the same page_rendered_at.
        feed = self._feed(
            watermark=baseline['watermark'],
            page_rendered_at=page_rendered_at,
        ).json()
        self.assertIn(
            second.pk, [row['order_id'] for row in feed['orders']],
            'the order committed after the POS render must be delivered',
        )
        self.assertGreater(
            second.pk, baseline['baseline_max_order_id'],
            'the POS must classify it as new against the render boundary',
        )


# ── updated_at write paths used by the feed ────────────────────────────────

class UpdatedAtWritePathTests(PollingTestBase):

    def test_gcash_submission_bumps_updated_at(self):
        order = _make_order(payment_method='gcash')
        before = order.updated_at

        with mock.patch(
            'cloudinary_storage.storage.MediaCloudinaryStorage.save',
            return_value='gcash_proofs/proof.jpg',
        ), mock.patch(
            'cloudinary_storage.storage.MediaCloudinaryStorage.url',
            return_value='https://res.cloudinary.com/test/proof.jpg',
        ):
            response = self.client.post(
                f'/orders/waiting/{order.tracking_token}/submit-gcash/',
                {'gcash_proof': _fake_screenshot()},
                format='multipart',
            )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'pending')
        self.assertGreater(order.updated_at, before)

    def test_gcash_verification_bumps_updated_at(self):
        order = _make_order(
            payment_method='gcash', gcash_status='pending',
        )
        before = order.updated_at

        response = self.client.post(
            f'/orders/manage/{order.pk}/gcash/verify/',
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'verified')
        self.assertTrue(order.is_paid)
        self.assertGreater(order.updated_at, before)

    def test_gcash_rejection_bumps_updated_at(self):
        order = _make_order(
            payment_method='gcash', gcash_status='pending',
        )
        before = order.updated_at

        response = self.client.post(
            f'/orders/manage/{order.pk}/gcash/reject/',
            {'rejection_note': 'Screenshot unreadable'},
        )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.gcash_status, 'rejected')
        self.assertGreater(order.updated_at, before)


class AdminCancellationUpdatedAtTests(TestCase):
    """The admin cancellation path must also advance the feed position."""

    def test_admin_cancellation_bumps_updated_at(self):
        root = CustomUser.objects.create_superuser(
            username='poll_cancel_root', password='x', role='admin',
            email='poll_cancel_root@example.com',
        )
        establish_otp_proof(self.client, root)
        order = _make_order(status='awaiting_payment')
        before = order.updated_at

        response = self.client.post(
            reverse('admin:orders_order_cancel', args=[order.pk]),
        )

        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertGreater(order.updated_at, before)
