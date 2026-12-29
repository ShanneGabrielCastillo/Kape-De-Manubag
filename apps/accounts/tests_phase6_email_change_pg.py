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
from apps.accounts.otp_test_support import establish_otp_proof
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
        old_version = self.user.auth_version
        proposed = {
            'addr_a@example.com': _ec.make_email_change_token(
                self.user, 'addr_a@example.com',
            ),
            'addr_b@example.com': _ec.make_email_change_token(
                self.user, 'addr_b@example.com',
            ),
        }
        results = {
            'ok': 0, 'stale': 0, 'errors': [], 'unexpected': [],
            'winner_email': None, 'losing_token': None,
        }
        lock = threading.Lock()
        barrier = threading.Barrier(2)
        clients = []
        for _ in range(2):
            from django.test import Client
            client = Client()
            establish_otp_proof(client, self.user)
            clients.append(client)

        def confirm(client, email, token):
            try:
                barrier.wait(timeout=10)
                response = client.post(
                    reverse('accounts:email_change_confirm', args=[token])
                )
                with lock:
                    if response.status_code == 302:
                        results['ok'] += 1
                        results['winner_email'] = email
                    elif response.status_code == 200:
                        ctx = getattr(response, 'context', None) or {}
                        if ctx.get('invalid_link'):
                            results['stale'] += 1
                            results['losing_token'] = token
                        else:
                            results['unexpected'].append(response.status_code)
                    else:
                        results['unexpected'].append(response.status_code)
            except Exception as exc:
                with lock:
                    results['errors'].append(str(exc))
            finally:
                connections.close_all()

        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_pg_ec_1',
        ) as send_mock:
            threads = [
                threading.Thread(
                    target=confirm,
                    args=(clients[0], 'addr_a@example.com', proposed['addr_a@example.com']),
                ),
                threading.Thread(
                    target=confirm,
                    args=(clients[1], 'addr_b@example.com', proposed['addr_b@example.com']),
                ),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(results['errors'], [])
        self.assertEqual(results['unexpected'], [])
        self.assertEqual(results['ok'], 1)
        self.assertEqual(results['stale'], 1)
        self.assertEqual(send_mock.call_count, 1)

        self.user.refresh_from_db()
        winner_email = results['winner_email']
        self.assertIn(winner_email, ('addr_a@example.com', 'addr_b@example.com'))
        self.assertEqual(self.user.email, winner_email)
        self.assertEqual(self.user.auth_version, old_version + 1)
        self.assertEqual(
            CustomUser.objects.filter(email__iexact=winner_email).count(), 1,
        )
        losing_email = (
            'addr_b@example.com' if winner_email == 'addr_a@example.com'
            else 'addr_a@example.com'
        )
        self.assertFalse(
            CustomUser.objects.filter(email__iexact=losing_email).exists(),
        )

        # Replaying the losing token cannot change the final account state.
        losing_client = Client()
        losing_client.raise_request_exception = False
        with mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='re_pg_ec_loser',
        ) as losing_send:
            losing_response = losing_client.post(
                reverse(
                    'accounts:email_change_confirm',
                    args=[results['losing_token']],
                )
            )
        self.assertEqual(losing_response.status_code, 200)
        self.assertTrue(
            (getattr(losing_response, 'context', None) or {}).get('invalid_link')
        )
        self.assertEqual(losing_send.call_count, 0)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, winner_email)
        self.assertEqual(self.user.auth_version, old_version + 1)
        self.assertEqual(AuditLog.objects.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(action='account.email_change').count(), 1,
        )
