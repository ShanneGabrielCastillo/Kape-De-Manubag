"""PostgreSQL-only regression test for the polling baseline commit race.

The scenario being pinned down:

1. a transaction inserts an order (so the row and its id exist) but does not
   commit;
2. a browser baseline is computed — the uncommitted row is invisible, so its
   id is greater than ``baseline_max_order_id``;
3. the insert commits;
4. the next feed batch returns the row, whose ``created_at`` predates the
   baseline response.

The old classifier (``created_at_ts >= baseline_ts``) would have missed that
order. The PK classifier must see it as new.

This requires real MVCC invisibility, so it is skipped on SQLite — the
deterministic backdated-``created_at`` test in ``tests_polling.py`` covers
the classification contract everywhere.

``LateCommitOverlapTests`` covers D8: a row whose ``updated_at`` is older than
the scan floor when it finally commits.  It needs the same real transaction
visibility, so it is skipped on SQLite as well.
"""

import functools
import threading
from datetime import timedelta
from decimal import Decimal

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, make_user
from apps.orders import polling
from apps.orders.models import Order


BASELINE_URL = '/orders/api/live/baseline/'
FEED_URL = '/orders/api/live/'


def _make_order(customer_name='Polling PG Test'):
    return Order.objects.create(
        customer_name=customer_name,
        order_type='dine_in',
        status='awaiting_payment',
        subtotal=Decimal('10.00'),
        total=Decimal('10.00'),
    )


def _require_postgresql(test_func):
    """Skip unless the default DB is PostgreSQL (same convention as the
    existing ``*_pg`` test modules)."""
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'PostgreSQL required for real MVCC visibility tests. '
                f'Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


class BaselineCommitRaceTests(TransactionTestCase):

    def setUp(self):
        self.admin = make_user(
            username='poll_pg_admin', password='x', role='admin',
        )
        establish_otp_proof(self.client, self.admin)

    @_require_postgresql
    def test_uncommitted_insert_is_new_by_pk_after_it_commits(self):
        holder = {}
        in_flight = threading.Event()
        allow_commit = threading.Event()
        errors = []

        def worker():
            try:
                with transaction.atomic():
                    order = Order.objects.create(
                        customer_name='PG Race',
                        order_type='dine_in',
                        status='awaiting_payment',
                        subtotal=Decimal('10.00'),
                        total=Decimal('10.00'),
                    )
                    holder['pk'] = order.pk
                    holder['created_at'] = order.created_at
                    in_flight.set()
                    allow_commit.wait(10)
            except Exception as exc:  # noqa: BLE001 - re-raised assertion below
                errors.append(exc)
                in_flight.set()
            finally:
                connection.close()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            self.assertTrue(in_flight.wait(10), 'worker did not start')
            self.assertEqual(errors, [])
            self.assertIn('pk', holder)

            baseline = self.client.get(BASELINE_URL).json()

            # The insert is invisible to the baseline...
            self.assertEqual(baseline['baseline_max_order_id'], 0)
            self.assertLess(baseline['baseline_max_order_id'], holder['pk'])
            # ...but its created_at is older than the baseline boundary,
            # which is exactly why the timestamp classifier failed.
            self.assertLessEqual(
                holder['created_at'].timestamp(), baseline['baseline_ts'],
            )

            allow_commit.set()
            thread.join(10)
            self.assertFalse(thread.is_alive(), 'worker did not commit')
            self.assertEqual(errors, [])

            feed = self.client.get(
                FEED_URL, {'watermark': baseline['watermark']},
            ).json()

            ids = [row['order_id'] for row in feed['orders']]
            self.assertIn(holder['pk'], ids)
            self.assertGreater(
                holder['pk'], baseline['baseline_max_order_id'],
            )
        finally:
            allow_commit.set()
            thread.join(10)


class LateCommitOverlapTests(TransactionTestCase):
    """D8: a late-committing row inside the 300s overlap is delivered.

    The worker assigns ``updated_at = BASE`` inside its transaction, but the
    row stays invisible until it commits.  A committed anchor row at
    ``BASE + 61s`` makes the baseline watermark ``BASE + 61s``.  The old 60s
    overlap would have placed the floor at ``BASE + 1s`` and the late row
    would never be delivered; the 300s overlap places it at ``BASE - 239s``,
    so the row is returned once it commits.
    """

    def setUp(self):
        self.admin = make_user(
            username='poll_late_admin', password='x', role='admin',
        )
        establish_otp_proof(self.client, self.admin)

    @_require_postgresql
    def test_late_committing_row_is_returned_within_the_overlap(self):
        base = timezone.now() - timedelta(minutes=10)

        anchor = _make_order()
        Order.objects.filter(pk=anchor.pk).update(
            updated_at=base + timedelta(seconds=61),
        )

        baseline = self.client.get(BASELINE_URL).json()
        wm_ts, wm_pk = polling.decode_cursor(
            baseline['watermark'], polling.KIND_WATERMARK,
        )
        self.assertEqual(wm_pk, anchor.pk)
        self.assertEqual(wm_ts, base + timedelta(seconds=61))

        floor = wm_ts - timedelta(seconds=polling.OVERLAP_SECONDS)
        self.assertEqual(floor, base - timedelta(seconds=239))
        # The D8 condition: the old 60s overlap would have excluded the row.
        self.assertLess(base, wm_ts - timedelta(seconds=60))

        holder = {}
        inserted = threading.Event()
        release = threading.Event()
        errors = []

        def worker():
            try:
                with transaction.atomic():
                    late = _make_order('Late Commit')
                    # QuerySet.update() bypasses auto_now, so the row keeps
                    # this timestamp while it is invisible to everyone else.
                    Order.objects.filter(pk=late.pk).update(updated_at=base)
                    holder['pk'] = late.pk
                    inserted.set()
                    if not release.wait(20):
                        raise RuntimeError('worker was never released')
                # Exiting the atomic block commits the row.
            except Exception as exc:  # noqa: BLE001 - surfaced in the test
                errors.append(exc)
                inserted.set()
            finally:
                connection.close()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            self.assertTrue(inserted.wait(20), 'worker never inserted')
            self.assertEqual(errors, [], f'worker failed: {errors!r}')
            self.assertIn('pk', holder)

            # Uncommitted: invisible to the feed and to this connection.
            before = self.client.get(
                FEED_URL, {'watermark': baseline['watermark']},
            ).json()
            self.assertNotIn(
                holder['pk'], [row['order_id'] for row in before['orders']],
            )
            self.assertFalse(Order.objects.filter(pk=holder['pk']).exists())

            release.set()
            thread.join(20)
            self.assertFalse(thread.is_alive(), 'worker did not commit')
            self.assertEqual(errors, [], f'worker errors: {errors!r}')

            after = self.client.get(
                FEED_URL, {'watermark': baseline['watermark']},
            ).json()
            rows = {row['order_id']: row for row in after['orders']}
            self.assertIn(
                holder['pk'], rows,
                'the late-committing row must be inside the 300s overlap '
                'floor after it commits',
            )
            self.assertGreater(
                holder['pk'], baseline['baseline_max_order_id'],
                'the row is still a new-order candidate by pk',
            )
            self.assertGreaterEqual(
                rows[holder['pk']]['updated_at_ts'], floor.timestamp(),
            )
            self.assertAlmostEqual(
                rows[holder['pk']]['updated_at_ts'],
                base.timestamp(),
                places=3,
            )
        finally:
            release.set()
            thread.join(20)
