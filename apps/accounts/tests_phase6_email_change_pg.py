"""PostgreSQL-only: concurrent email-change confirmation serialization.

Skipped on SQLite — SQLite ignores select_for_update() (the SQL clause is
accepted but has no effect). Under SQLite the second thread may read the
original email before the first thread's write commits. SQLite does not
provide row-level locking.
"""
import threading
from unittest import mock

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.audit.models import AuditLog
from apps.accounts import email_change as _ec

PASSWORD = 'pg-email-test-pass-1'


@override_settings(
    RESEND_API_KEY='test-key',
    DEFAULT_FROM_EMAIL='noreply@example.com',
)
class ConcurrentEmailConfirmationPgTests(TransactionTestCase):

    def setUp(self):
        if connection.vendor != 'postgresql':
            self.skipTest(
                'ConcurrentEmailConfirmationPgTests requires PostgreSQL '
                'row-level locking semantics. '
                f'Current backend: {connection.vendor}.'
            )
        self.user = CustomUser.objects.create_user(
            username='pg_ec_user', password=PASSWORD,
            role='customer', email='original@example.com',
        )
        AuditLog.objects.all().delete()

    def test_concurrent_confirmations_exactly_one_succeeds(self):
        token_a = _ec.make_email_change_token(self.user, 'addr_a@example.com')
        token_b = _ec.make_email_change_token(self.user, 'addr_b@example.com')
        results = {'ok': 0, 'stale': 0, 'errors': []}
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def confirm(token):
            barrier.wait()
            try:
                from django.test import Client
                client = Client()
                client.force_login(self.user)
                with mock.patch('resend.Emails.send'):
                    response = client.post(
                        reverse('accounts:email_change_confirm', args=[token])
                    )
                with lock:
                    if response.status_code in (200, 302):
                        ctx = getattr(response, 'context', None) or {}
                        if response.status_code == 302:
                            results['ok'] += 1
                        elif ctx.get('invalid_link'):
                            results['stale'] += 1
                        else:
                            results['stale'] += 1
            except Exception as exc:
                with lock:
                    results['errors'].append(str(exc))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=confirm, args=(token_a,)),
            threading.Thread(target=confirm, args=(token_b,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results['errors'], [])
        self.assertEqual(results['ok'], 1)
        self.assertEqual(results['stale'], 1)
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 1
        )
