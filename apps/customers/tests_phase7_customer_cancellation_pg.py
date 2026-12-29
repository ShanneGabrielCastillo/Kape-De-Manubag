"""Phase 7 Step 3 PostgreSQL concurrency tests for customer cancellation.

These tests use real concurrent database connections and are skipped on any
backend other than PostgreSQL (SQLite ignores SELECT FOR UPDATE and proves
nothing about row-lock correctness).  They follow the conventions in
``apps/orders/tests_phase5b7_pg.py``.
"""
import functools
import threading
import time
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog
from apps.inventory.models import InventoryLog
from apps.menu.models import Category, Product
from apps.orders.models import (
    CustomerOrderCancellation,
    Order,
    OrderCancellationDisposition,
    OrderItem,
)
from apps.orders.services import place_order_inventory

User = get_user_model()
PASSWORD = 'phase7-pg-pass'
_TIMEOUT = 15


def _require_postgresql(test_func):
    @functools.wraps(test_func)
    def wrapper(self, *args, **kwargs):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'PostgreSQL required for real SELECT FOR UPDATE concurrency '
                f'tests. Current backend: {connection.vendor}.'
            )
        return test_func(self, *args, **kwargs)
    return wrapper


def _uid():
    return uuid4().hex[:8]


def _make_order(customer, qty=2, stock=10):
    category = Category.objects.create(
        name=f'PG7Cat_{_uid()}', slug=f'pg7cat_{_uid()}',
    )
    product = Product.objects.create(
        category=category,
        name=f'PG7Prod_{_uid()}',
        price=Decimal('50.00'),
        stock_quantity=stock,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
    )
    order = Order.objects.create(
        customer=customer,
        customer_name='PG7 Customer',
        order_type='takeout',
        status='awaiting_payment',
        payment_method='cash',
    )
    OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        category_name=category.name,
        packaging_eligible=False,
        size='none',
        quantity=qty,
        unit_price=Decimal('50.00'),
        subtotal=Decimal('50.00') * qty,
        inventory_mode=OrderItem.INVENTORY_MODE_LEGACY,
    )
    with transaction.atomic():
        place_order_inventory(order.pk)
    order.refresh_from_db()
    product.refresh_from_db()
    return order, product


class CustomerCancellationConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        uid = _uid()
        self.customer = User.objects.create_user(
            username=f'pg7cust_{uid}', password=PASSWORD, role='customer',
            email=f'pg7cust_{uid}@example.com',
        )
        self.cashier = User.objects.create_user(
            username=f'pg7cash_{uid}', password=PASSWORD, role='cashier',
            email=f'pg7cash_{uid}@example.com',
        )
        self.order, self.product = _make_order(self.customer)

    def _run_workers(self, worker_funcs):
        barrier = threading.Barrier(len(worker_funcs))
        errors = []
        results = [None] * len(worker_funcs)

        def _wrap(index, fn):
            try:
                barrier.wait(timeout=_TIMEOUT)
                results[index] = fn()
            except Exception as exc:  # pragma: no cover - diagnostic path
                errors.append((index, repr(exc)))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=_wrap, args=(i, fn), daemon=True)
            for i, fn in enumerate(worker_funcs)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=_TIMEOUT)
        alive = [t.name for t in threads if t.is_alive()]
        if alive:
            self.fail(f'Worker threads did not finish: {alive}')
        if errors:
            self.fail(f'Worker errors: {errors}')
        return results

    @_require_postgresql
    def test_two_concurrent_customer_cancellations_create_one_record_and_audit(self):
        url = reverse('customers:order_cancel', args=[self.order.pk])
        clients = []
        for _ in range(2):
            client = Client()
            establish_otp_proof(client, self.customer)
            clients.append(client)

        results = self._run_workers([
            lambda c=clients[0]: c.post(url, {'reason': 'race one'}).status_code,
            lambda c=clients[1]: c.post(url, {'reason': 'race two'}).status_code,
        ])
        self.assertEqual(results, [302, 302])

        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.order.status, 'cancelled')
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            CustomerOrderCancellation.objects.filter(order=self.order).count(), 1,
        )
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=self.order).count(), 1,
        )
        self.assertEqual(
            InventoryLog.objects.filter(
                product=self.product, action='adjustment',
            ).count(),
            1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.cancel', object_id=str(self.order.pk),
            ).count(),
            1,
        )

    @_require_postgresql
    def test_concurrent_customer_and_staff_cancel_restore_stock_once(self):
        customer_client = Client()
        establish_otp_proof(customer_client, self.customer)
        staff_client = Client()
        establish_otp_proof(staff_client, self.cashier)
        customer_url = reverse('customers:order_cancel', args=[self.order.pk])
        staff_url = reverse('orders:update_status', args=[self.order.pk])

        self._run_workers([
            lambda: customer_client.post(
                customer_url, {'reason': 'customer race'},
            ).status_code,
            lambda: staff_client.post(
                staff_url, {'status': 'cancelled'},
            ).status_code,
        ])

        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.order.status, 'cancelled')
        self.assertFalse(self.order.stock_deducted)
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=self.order).count(), 1,
        )
        self.assertEqual(
            InventoryLog.objects.filter(
                product=self.product, action='adjustment',
            ).count(),
            1,
        )
        # Customer cancellation record is created at most once (zero if the
        # staff request won the row lock first and the customer saw cancelled).
        self.assertLessEqual(
            CustomerOrderCancellation.objects.filter(order=self.order).count(), 1,
        )
        # Exactly one real cancellation transition, so exactly one audit entry.
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.cancel', object_id=str(self.order.pk),
            ).count(),
            1,
        )

    @_require_postgresql
    def test_customer_cancellation_waits_for_held_order_row_lock(self):
        """
        Deterministic holder/waiter test: hold the Order row lock in the main
        transaction, prove via pg_blocking_pids() that the customer cancel
        request blocks, release the lock, then verify one committed cancel.
        """
        url = reverse('customers:order_cancel', args=[self.order.pk])
        client = Client()
        establish_otp_proof(client, self.customer)
        waiter_pid = [None]
        ready = threading.Event()
        result = {}

        def worker():
            from django.db import connection as wc
            try:
                with wc.cursor() as cur:
                    cur.execute('SELECT pg_backend_pid()')
                    waiter_pid[0] = cur.fetchone()[0]
                ready.set()
                result['status'] = client.post(
                    url, {'reason': 'blocked by holder'},
                ).status_code
            except Exception as exc:  # pragma: no cover - diagnostic path
                result['error'] = repr(exc)
                ready.set()
            finally:
                connections.close_all()

        thread = threading.Thread(target=worker, daemon=True)
        try:
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute('SELECT pg_backend_pid()')
                    holder_pid = cur.fetchone()[0]
                    cur.execute(
                        'SELECT id FROM orders_order WHERE id = %s FOR UPDATE',
                        [self.order.pk],
                    )
                thread.start()
                self.assertTrue(
                    ready.wait(timeout=_TIMEOUT),
                    'Waiter thread did not start within timeout.',
                )
                deadline = time.monotonic() + _TIMEOUT
                blocked = False
                while time.monotonic() < deadline:
                    with connection.cursor() as cur:
                        cur.execute(
                            'SELECT %s = ANY(pg_blocking_pids(%s))',
                            [holder_pid, waiter_pid[0]],
                        )
                        row = cur.fetchone()
                    if row and row[0]:
                        blocked = True
                        break
                    time.sleep(0.05)
                self.assertTrue(
                    blocked,
                    'Customer cancellation did not block on the held order row lock.',
                )
                self.order.refresh_from_db()
                self.assertEqual(self.order.status, 'awaiting_payment')
                self.assertNotIn('status', result)
        finally:
            if thread.ident is not None:
                thread.join(timeout=_TIMEOUT)
        self.assertFalse(thread.is_alive(), 'Waiter thread did not exit.')
        self.assertNotIn('error', result)
        self.assertEqual(result.get('status'), 302)

        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.order.status, 'cancelled')
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertEqual(
            CustomerOrderCancellation.objects.filter(order=self.order).count(), 1,
        )
        self.assertEqual(
            OrderCancellationDisposition.objects.filter(order=self.order).count(), 1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='order.cancel', object_id=str(self.order.pk),
            ).count(),
            1,
        )
