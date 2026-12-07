"""PostgreSQL-only GCash submission row-lock regression test.

The view takes ``select_for_update()`` on the order row before re-checking
payment eligibility. This test proves the real database behavior:

1. the test holds the order row lock in one transaction;
2. a GCash submission request starts in another thread and blocks on that
   row lock;
3. the test changes the order's payment method to cash while holding the lock;
4. the test commits, releasing the row;
5. the waiting request revalidates the committed state and rejects the
   submission without writing proof or payment fields.

The wait is detected from ``pg_stat_activity`` (a real server-side lock wait),
not from a fixed sleep. SQLite cannot reproduce this behavior, so the test is
skipped unless the default database is PostgreSQL.
"""

import functools
import threading
import time
from io import BytesIO

import psycopg
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse
from unittest import mock

from apps.orders.models import Order

LOCK_WAIT_DEADLINE_SECONDS = 10.0
LOCK_POLL_INTERVAL_SECONDS = 0.05


def _require_postgresql(test_func):
    """Skip unless the default database is PostgreSQL."""
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'PostgreSQL required for real row-lock tests. '
                f'Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


def _proof_upload():
    """Return a real 1x1 JPEG that passes the payment-proof validator."""
    buffer = BytesIO()
    Image.new('RGB', (1, 1), color=(200, 100, 50)).save(buffer, format='JPEG')
    buffer.seek(0)
    return SimpleUploadedFile(
        'proof.jpg', buffer.read(), content_type='image/jpeg',
    )


class GcashSubmissionRowLockTests(TransactionTestCase):
    databases = {'default'}

    def _monitor_connection(self):
        """Open a separate connection for observing pg_stat_activity."""
        settings = connection.settings_dict
        monitor = psycopg.connect(
            dbname=settings['NAME'],
            user=settings['USER'],
            password=settings['PASSWORD'],
            host=settings['HOST'] or '127.0.0.1',
            port=settings['PORT'] or 5432,
        )
        monitor.autocommit = True
        return monitor

    def _wait_for_row_lock_wait(self, errors=None, result=None):
        """Wait until a backend is blocked on the order row, or fail.

        The check is server-side: PostgreSQL must report a transaction-id Lock
        wait. A separate autocommit monitoring connection is used so the
        test's own transaction cannot affect visibility. This is the
        synchronization proof; the sleep is only the poll interval.
        """
        deadline = time.monotonic() + LOCK_WAIT_DEADLINE_SECONDS
        last = None
        monitor = self._monitor_connection()
        try:
            while time.monotonic() < deadline:
                with monitor.cursor() as cursor:
                    cursor.execute(
                        "SELECT pid, wait_event_type, wait_event "
                        "FROM pg_stat_activity "
                        "WHERE pid <> pg_backend_pid() "
                        "AND wait_event_type = 'Lock' "
                        "AND wait_event = 'transactionid' "
                        "LIMIT 1"
                    )
                    last = cursor.fetchone()
                if last is not None:
                    return last
                if errors:
                    self.fail(f'GCash request failed before locking: {errors!r}')
                time.sleep(LOCK_POLL_INTERVAL_SECONDS)
        finally:
            monitor.close()
        self.fail(
            'the GCash request was never observed waiting on the order row '
            f'lock; last matching row: {last!r}; '
            f'worker result: {result!r}; worker errors: {errors!r}'
        )

    @_require_postgresql
    def test_waiting_gcash_request_rechecks_payment_method_after_lock(self):
        order = Order.objects.create(
            customer_name='Locked GCash Customer',
            order_type='dine_in',
            status='awaiting_payment',
            payment_method='gcash',
            gcash_status='none',
        )
        result = {}
        errors = []
        request_started = threading.Event()

        def request_worker():
            try:
                request_started.set()
                response = Client().post(
                    reverse(
                        'orders:submit_gcash_payment',
                        args=[order.tracking_token],
                    ),
                    {'gcash_proof': _proof_upload()},
                    format='multipart',
                )
                result['status'] = response.status_code
                result['body'] = response.json()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=request_worker, daemon=True)

        with mock.patch(
            'django.core.files.storage.FileSystemStorage.save',
            return_value='gcash_proofs/test-proof.jpg',
        ) as local_save, mock.patch(
            'cloudinary_storage.storage.MediaCloudinaryStorage.save',
            return_value='gcash_proofs/test-proof.jpg',
        ) as cloudinary_save:
            try:
                with transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    self.assertEqual(locked.payment_method, 'gcash')
                    thread.start()
                    self.assertTrue(
                        request_started.wait(10),
                        'the GCash request thread did not start',
                    )
                    self._wait_for_row_lock_wait(errors, result)

                    # Change the order while the request is blocked. The
                    # request's initial fast check already saw GCash; only the
                    # in-lock re-check can catch this change.
                    Order.objects.filter(pk=order.pk).update(
                        payment_method='cash',
                    )

                thread.join(20)
                self.assertFalse(
                    thread.is_alive(), 'the GCash request did not finish',
                )
                self.assertEqual(errors, [], f'worker errors: {errors!r}')
                self.assertEqual(result.get('status'), 400, result)
                self.assertFalse(result.get('body', {}).get('success'))
                self.assertIn(
                    'not a GCash order',
                    result.get('body', {}).get('error', ''),
                )

                order.refresh_from_db()
                self.assertEqual(order.payment_method, 'cash')
                self.assertEqual(order.gcash_status, 'none')
                self.assertFalse(order.is_paid)
                self.assertFalse(order.gcash_proof)
                local_save.assert_not_called()
                cloudinary_save.assert_not_called()
            finally:
                if thread.ident is not None:
                    thread.join(20)
