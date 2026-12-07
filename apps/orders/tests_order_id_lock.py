"""Regression tests for global order-ID allocation (C2 midnight race).

``Order.save()`` allocates a PK at INSERT time.  The polling baseline
classifies a row as new with ``order_id > baseline_max_order_id``, so PK
allocation order must match commit order.  ``DailyOrderSequence`` only
serialises creations that share a calendar date; two transactions on opposite
sides of midnight lock different rows and could commit out of PK order.

``ORDER_ID_ALLOCATION_LOCK_KEY`` adds a transaction-scoped PostgreSQL advisory
lock around the allocation branch, held from before the INSERT until the
outermost transaction commits.

The concurrency test therefore needs real PostgreSQL transactions and real
advisory locking, so it is skipped on SQLite.  The backend-guard tests run
everywhere and prove that SQLite never receives the PostgreSQL statement.

The blocking itself is proven from the server, not from elapsed time: after
the new-day worker announces that it is about to call the real helper, the
test polls ``pg_stat_activity`` until that backend shows
``wait_event_type = 'Lock'`` and ``wait_event = 'advisory'``.  Only then does
it release the old-day transaction.  A timeout fails the test instead of
treating a fixed sleep as evidence.
"""

import datetime
import functools
import threading
import time
from unittest import mock

from django.db import DatabaseError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.orders import models as orders_models
from apps.orders.models import (
    ORDER_ID_ALLOCATION_LOCK_KEY,
    Order,
    acquire_order_id_allocation_lock,
)


OLD_DAY = datetime.date(2031, 12, 31)
NEW_DAY = datetime.date(2032, 1, 1)

# Upper bound for observing the server-side wait state.  The poll interval is
# short so a confirmed block is detected quickly; neither value is used as
# proof of blocking on its own.
ADVISORY_LOCK_WAIT_DEADLINE_SECONDS = 10.0
ADVISORY_LOCK_POLL_INTERVAL_SECONDS = 0.05

# The date is chosen per worker thread, so the two concurrent transactions can
# deterministically allocate from different DailyOrderSequence rows the way a
# real midnight crossing does.
_thread_dates = threading.local()

# Marks the worker thread whose real helper call should be instrumented.
_thread_state = threading.local()

_real_localdate = timezone.localdate


def _thread_localdate():
    override = getattr(_thread_dates, 'today', None)
    if override is not None:
        return override
    return _real_localdate()


def _require_postgresql(test_func):
    """Skip unless the default DB is PostgreSQL."""
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'PostgreSQL required for real advisory-lock tests. '
                f'Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


class AdvisoryLockBackendGuardTests(TestCase):
    """The PostgreSQL-only statement must never reach another backend."""

    def test_lock_key_is_a_positive_signed_bigint(self):
        self.assertGreater(ORDER_ID_ALLOCATION_LOCK_KEY, 0)
        self.assertLessEqual(ORDER_ID_ALLOCATION_LOCK_KEY, 2 ** 63 - 1)

    def test_lock_is_a_noop_for_non_postgresql_backends(self):
        fake_connection = mock.MagicMock()
        fake_connection.vendor = 'sqlite'

        with mock.patch('apps.orders.models.connection', fake_connection):
            acquire_order_id_allocation_lock()

        fake_connection.cursor.assert_not_called()

    def test_real_order_creation_emits_no_advisory_sql_off_postgresql(self):
        if connection.vendor == 'postgresql':
            self.skipTest('SQLite guard is not exercised on PostgreSQL.')

        with CaptureQueriesContext(connection) as captured:
            order = Order.objects.create(customer_name='Guard Check')

        advisory_sql = [
            query['sql'] for query in captured.captured_queries
            if 'pg_advisory' in query['sql'].lower()
        ]
        self.assertEqual(advisory_sql, [])
        self.assertTrue(order.order_number)
        self.assertGreaterEqual(order.queue_number, 1)

    def test_existing_order_updates_do_not_take_the_allocation_lock(self):
        order = Order.objects.create(customer_name='Update Check')

        with mock.patch(
            'apps.orders.models.acquire_order_id_allocation_lock',
        ) as lock_mock:
            order.notes = 'updated'
            order.save(update_fields=['notes'])

        lock_mock.assert_not_called()


class OrderIdAllocationLockTests(TransactionTestCase):
    """A new-day insert must not overtake an open old-day transaction."""

    databases = {'default'}

    def setUp(self):
        patcher = mock.patch.object(timezone, 'localdate', _thread_localdate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _backend_wait_state(self, pid):
        """Return ``(wait_event_type, wait_event)`` for *pid*, or None.

        None means the backend is gone from ``pg_stat_activity`` (its
        connection ended).  Read failures are reported instead of being
        mistaken for a confirmed block.
        """
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT wait_event_type, wait_event '
                    'FROM pg_stat_activity WHERE pid = %s',
                    [pid],
                )
                row = cursor.fetchone()
        except DatabaseError as exc:
            self.fail(
                'pg_stat_activity is not readable, so the advisory-lock '
                f'wait state cannot be verified: {exc!r}',
            )
        if row is None:
            return None
        return (row[0], row[1])

    def _wait_for_advisory_lock_wait(self, pid):
        """Poll until *pid* is blocked on an advisory lock, or fail.

        The deadline is a safety bound, not evidence: the test only proceeds
        once the server reports ``wait_event_type = 'Lock'`` and
        ``wait_event = 'advisory'``.
        """
        deadline = time.monotonic() + ADVISORY_LOCK_WAIT_DEADLINE_SECONDS
        last_state = None
        while time.monotonic() < deadline:
            state = self._backend_wait_state(pid)
            if state is None:
                self.fail(
                    f'backend {pid} left pg_stat_activity before the old-day '
                    'transaction was released; the new-day order was not '
                    'blocked on the advisory lock',
                )
            last_state = state
            if state == ('Lock', 'advisory'):
                return state
            time.sleep(ADVISORY_LOCK_POLL_INTERVAL_SECONDS)
        self.fail(
            f'backend {pid} was never observed waiting on the advisory lock; '
            f'last pg_stat_activity wait state: {last_state!r}',
        )

    @_require_postgresql
    def test_new_day_insert_blocks_until_old_day_transaction_commits(self):
        old_pk = {}
        new_pk = {}
        new_backend = {}
        errors = []
        old_inserted = threading.Event()
        release_old = threading.Event()
        new_about_to_lock = threading.Event()

        original_lock = orders_models.acquire_order_id_allocation_lock

        def instrumented_lock():
            # Announce the new-day worker immediately before it executes the
            # real helper.  The old-day worker also reaches this wrapper; it
            # must not satisfy the event, so only the flagged thread reports.
            if getattr(_thread_state, 'instrument_lock', False):
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    new_backend['pid'] = cursor.fetchone()[0]
                new_about_to_lock.set()
            # The real helper runs unchanged: no mocked SQL, no bypassed lock.
            return original_lock()

        def old_day_worker():
            _thread_dates.today = OLD_DAY
            try:
                with transaction.atomic():
                    order = Order.objects.create(customer_name='Old day')
                    old_pk['pk'] = order.pk
                    old_inserted.set()
                    if not release_old.wait(20):
                        raise RuntimeError(
                            'old-day worker was never released',
                        )
                # Exiting the atomic block commits and releases the advisory
                # lock.
            except Exception as exc:  # noqa: BLE001 - surfaced in the test
                errors.append(exc)
                old_inserted.set()
            finally:
                connection.close()

        def new_day_worker():
            _thread_dates.today = NEW_DAY
            _thread_state.instrument_lock = True
            try:
                with transaction.atomic():
                    order = Order.objects.create(customer_name='New day')
                    new_pk['pk'] = order.pk
            except Exception as exc:  # noqa: BLE001 - surfaced in the test
                errors.append(exc)
            finally:
                connection.close()

        old_thread = threading.Thread(
            target=old_day_worker, name='old-day', daemon=True,
        )
        new_thread = threading.Thread(
            target=new_day_worker, name='new-day', daemon=True,
        )

        with mock.patch.object(
            orders_models,
            'acquire_order_id_allocation_lock',
            instrumented_lock,
        ):
            try:
                old_thread.start()
                self.assertTrue(
                    old_inserted.wait(20), 'old-day worker never inserted',
                )
                self.assertEqual(
                    errors, [], f'old-day worker failed: {errors!r}',
                )
                self.assertIn('pk', old_pk)

                new_thread.start()
                self.assertTrue(
                    new_about_to_lock.wait(20),
                    'new-day worker never reached the allocation lock',
                )
                self.assertEqual(
                    errors, [],
                    f'new-day worker failed before locking: {errors!r}',
                )
                self.assertIn('pid', new_backend)

                # Server-side proof that the new-day INSERT is blocked, not
                # merely slow to be scheduled.
                observed = self._wait_for_advisory_lock_wait(
                    new_backend['pid'],
                )
                self.assertEqual(observed, ('Lock', 'advisory'))

                # Only now is it safe to let the old-day transaction commit.
                release_old.set()
                old_thread.join(20)
                new_thread.join(20)

                self.assertFalse(
                    old_thread.is_alive(), 'old-day worker did not finish',
                )
                self.assertFalse(
                    new_thread.is_alive(), 'new-day worker did not finish',
                )
                self.assertEqual(errors, [], f'worker errors: {errors!r}')
                self.assertIn('pk', new_pk)
                self.assertLess(
                    old_pk['pk'], new_pk['pk'],
                    'the committed old-day order must keep the lower PK; the '
                    'new-day order must be allocated after it commits',
                )
                self.assertEqual(
                    Order.objects.filter(
                        pk__in=[old_pk['pk'], new_pk['pk']],
                    ).count(),
                    2,
                )
            finally:
                release_old.set()
                if old_thread.ident is not None:
                    old_thread.join(20)
                if new_thread.ident is not None:
                    new_thread.join(20)
