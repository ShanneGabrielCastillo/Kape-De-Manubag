"""PostgreSQL-only concurrency tests for mandatory email OTP authentication.

Run with:
    python manage.py test apps.accounts.tests_email_otp_pg \
        --settings=kape_de_manubag.postgres_test_settings

These tests are skipped on SQLite. SQLite's coarse write locking does not
exercise the PostgreSQL row-lock and conditional-update behavior used in
production.
"""

import re
import threading
import time
import uuid
from datetime import timedelta
from unittest import mock, skipUnless

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.tokens import default_token_generator
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import Q
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.accounts import auth_service, email_otp
from apps.accounts.models import (
    CustomUser, EmailOTPChallenge, EmailOTPThrottle,
)
from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog

PASSWORD = 'kdm-email-otp-PG-123!'
OTP_RE = re.compile(r'\b\d{6}\b')


def _is_postgresql():
    return connection.vendor == 'postgresql'


def _wait_until_blocked(test_case, holder_pid, waiter_pids, timeout=10):
    """Poll pg_blocking_pids until every worker waits on the holder row lock."""
    pending = set(waiter_pids)
    test_case.assertNotIn(None, pending, 'worker backend pid missing')
    # A row lock can queue several waiters: the first waiter is blocked by the
    # holder and later waiters are blocked by the earlier waiter. Treat any
    # worker that transitively waits on the holder as blocked.
    blocked = {holder_pid}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            changed = True
            while changed and pending:
                changed = False
                for pid in list(pending):
                    cursor.execute('SELECT pg_blocking_pids(%s)', [pid])
                    row = cursor.fetchone()
                    blockers = set(row[0] or []) if row else set()
                    if blockers & blocked:
                        pending.discard(pid)
                        blocked.add(pid)
                        changed = True
        if not pending:
            return
        time.sleep(0.05)
    test_case.fail(
        'PostgreSQL workers did not block on the held row lock: '
        f'{sorted(pending)}'
    )


@override_settings(
    RESEND_API_KEY='re_pg_test_only',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
    EMAIL_OTP_MAX_ATTEMPTS=5,
    EMAIL_OTP_RESEND_COOLDOWN_SECONDS=60,
    EMAIL_OTP_SEND_MAX_PER_ACCOUNT=100,
    EMAIL_OTP_SEND_MAX_PER_IP=100,
    EMAIL_OTP_RESEND_MAX_PER_ACCOUNT=100,
    EMAIL_OTP_RESEND_MAX_PER_IP=100,
    EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=100,
    EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=100,
)
@skipUnless(_is_postgresql(), 'PostgreSQL-only concurrency test suite')
class PostgreSQLOTPConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = CustomUser.objects.create_user(
            username='pg_otp',
            email='pg.otp@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
            is_active=True,
        )
        self.sent = []
        self._send_patch = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            side_effect=self._fake_send,
        )
        self.send_mock = self._send_patch.start()
        self.addCleanup(self._send_patch.stop)

    def _fake_send(self, recipient, subject, text, **kwargs):
        self.sent.append(text)
        return f'provider-msg-pg-{len(self.sent)}'

    def _last_otp(self, index=-1):
        match = OTP_RE.search(self.sent[index])
        self.assertIsNotNone(match)
        return match.group(0)

    def _start_login(self):
        client = Client()
        client.raise_request_exception = False
        response = client.post(
            reverse('accounts:login'),
            {'username': 'pg_otp', 'password': PASSWORD},
        )
        self.assertEqual(response.status_code, 302)
        challenge = EmailOTPChallenge.objects.filter(
            user=self.user, purpose='login', consumed_at__isnull=True,
        ).latest('created_at')
        return client, challenge, self._last_otp()

    def _run_concurrently(self, funcs):
        barrier = threading.Barrier(len(funcs))
        results = [None] * len(funcs)
        errors = []

        def runner(index, func):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results[index] = func()
            except Exception as exc:  # pragma: no cover - surfaced in assert
                errors.append((index, repr(exc)))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=runner, args=(i, fn))
            for i, fn in enumerate(funcs)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive(), 'concurrent worker timed out')
        self.assertEqual(errors, [])
        return results

    def _session_cookie(self, client):
        cookie = client.cookies.get(settings.SESSION_COOKIE_NAME)
        self.assertIsNotNone(cookie)
        return cookie.value

    def _client_with_session(self, session_key):
        client = Client()
        client.raise_request_exception = False
        client.cookies[settings.SESSION_COOKIE_NAME] = session_key
        return client

    def _run_verification_until_post_consume(self, change):
        client, challenge, otp = self._start_login()
        session_key = self._session_cookie(client)
        pending_data = dict(client.session[email_otp.SESSION_PENDING])
        verify_url = reverse('accounts:email_otp_verify')
        old_version = self.user.auth_version
        reached = threading.Event()
        release = threading.Event()
        original_login = auth_service._login_after_otp
        result = {}
        errors = []

        def gated_login(request, user):
            reached.set()
            if not release.wait(timeout=15):
                raise RuntimeError('verification was not released')
            return original_login(request, user)

        def worker():
            close_old_connections()
            try:
                local = self._client_with_session(session_key)
                response = local.post(verify_url, {'otp': otp})
                cookie = local.cookies.get(settings.SESSION_COOKIE_NAME)
                result.update({
                    'status': response.status_code,
                    'session_key': cookie.value if cookie else None,
                    'authenticated': SESSION_KEY in local.session,
                    'proof': local.session.get(email_otp.SESSION_PROOF),
                })
            except Exception as exc:
                errors.append(repr(exc))
            finally:
                connections.close_all()

        with mock.patch.object(auth_service, '_login_after_otp', gated_login):
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(
                    reached.wait(timeout=15),
                    'Verification did not reach the post-consume point',
                )
                self.assertTrue(
                    thread.is_alive(),
                    'Verification finished before the lifecycle change',
                )
                challenge.refresh_from_db()
                self.assertIsNotNone(challenge.consumed_at)
                self.assertIsNone(challenge.invalidated_at)
                change()
            finally:
                release.set()
                thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), 'verification worker timed out')
        self.assertEqual(errors, [])
        self.assertEqual(
            result.get('status'), 302,
            'verification did not return a login redirect',
        )
        self.assertTrue(
            result.get('authenticated'),
            'verification did not establish a session',
        )
        self.assertIsNotNone(result.get('session_key'))
        proof = result.get('proof')
        self.assertIsNotNone(proof)
        self.assertEqual(proof['uid'], self.user.pk)
        self.assertEqual(proof['auth_version'], old_version)

        # The account changed while the request was paused, so the issued
        # proof must fail on the next protected request.
        fresh = self._client_with_session(result['session_key'])
        protected = fresh.get('/accounts/profile/')
        self.assertEqual(protected.status_code, 302)
        self.assertNotIn(SESSION_KEY, fresh.session)
        self.assertNotIn(email_otp.SESSION_PROOF, fresh.session)

        # Replaying the original pending context cannot reuse the consumed OTP.
        replay = Client()
        replay.raise_request_exception = False
        replay_session = replay.session
        replay_session[email_otp.SESSION_PENDING] = pending_data
        replay_session.save()
        replay_response = replay.post(verify_url, {'otp': otp})
        self.assertEqual(replay_response.status_code, 400)
        self.assertNotIn(SESSION_KEY, replay.session)
        self.assertNotIn(email_otp.SESSION_PROOF, replay.session)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.consumed_at)
        return challenge, old_version

    def test_two_concurrent_verifications_allow_exactly_one_success(self):
        client, _challenge, otp = self._start_login()
        session_key = self._session_cookie(client)
        verify_url = reverse('accounts:email_otp_verify')
        challenge = EmailOTPChallenge.objects.get(
            user=self.user, purpose='login',
        )
        pending_data = dict(client.session[email_otp.SESSION_PENDING])
        old_version = self.user.auth_version
        results = [None, None]
        errors = []
        results_lock = threading.Lock()
        start = threading.Barrier(3)
        pids = [None, None]

        def attempt(index):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    pids[index] = cursor.fetchone()[0]
                start.wait(timeout=10)
                local = self._client_with_session(session_key)
                response = local.post(verify_url, {'otp': otp})
                cookie = local.cookies.get(settings.SESSION_COOKIE_NAME)
                with results_lock:
                    results[index] = {
                        'status': response.status_code,
                        'location': response.get('Location', ''),
                        'session_key': cookie.value if cookie else None,
                        'authenticated': SESSION_KEY in local.session,
                        'proof': local.session.get(email_otp.SESSION_PROOF),
                    }
            except Exception as exc:
                with results_lock:
                    errors.append((index, repr(exc)))
                try:
                    start.abort()
                except Exception:
                    pass
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=attempt, args=(index,))
            for index in range(2)
        ]
        table_name = connection.ops.quote_name(
            EmailOTPChallenge._meta.db_table,
        )
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    holder_pid = cursor.fetchone()[0]
                    cursor.execute(
                        f'SELECT id FROM {table_name} WHERE id = %s FOR UPDATE',
                        [challenge.pk],
                    )
                for thread in threads:
                    thread.start()
                try:
                    start.wait(timeout=10)
                except threading.BrokenBarrierError:
                    self.fail(
                        'verification worker failed before concurrency point'
                    )
                _wait_until_blocked(self, holder_pid, pids)
                challenge.refresh_from_db()
                self.assertIsNone(challenge.consumed_at)
        finally:
            start.abort()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive(), 'concurrent worker timed out')
        self.assertEqual(errors, [])
        winners = [
            result for result in results
            if result is not None and result['authenticated']
        ]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(results), 2)
        loser = next(
            result for result in results
            if result is not None and not result['authenticated']
        )
        winner = winners[0]
        self.assertEqual(winner['status'], 302)
        self.assertIn(loser['status'], (302, 400))
        self.assertIsNotNone(winner['session_key'])
        self.assertIsNotNone(winner['proof'])
        self.assertEqual(winner['proof']['uid'], self.user.pk)
        self.assertEqual(winner['proof']['auth_version'], old_version)

        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.consumed_at)
        consumed_at = challenge.consumed_at
        self.assertIsNone(challenge.invalidated_at)
        self.assertEqual(challenge.attempt_count, 0)
        self.user.refresh_from_db()
        self.assertEqual(self.user.auth_version, old_version)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(
                user=self.user, purpose='login', consumed_at__isnull=False,
            ).count(),
            1,
        )
        authenticated = sum(
            1 for session in Session.objects.all()
            if session.get_decoded().get('_auth_user_id') == str(self.user.pk)
        )
        self.assertEqual(authenticated, 1)
        winner_client = self._client_with_session(winner['session_key'])
        self.assertEqual(
            winner_client.get('/accounts/profile/').status_code, 200,
        )

        replay = Client()
        replay.raise_request_exception = False
        replay_session = replay.session
        replay_session[email_otp.SESSION_PENDING] = pending_data
        replay_session.save()
        replay_response = replay.post(verify_url, {'otp': otp})
        self.assertEqual(replay_response.status_code, 400)
        self.assertNotIn(SESSION_KEY, replay.session)
        self.assertNotIn(email_otp.SESSION_PROOF, replay.session)
        challenge.refresh_from_db()
        self.assertEqual(challenge.consumed_at, consumed_at)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(
                user=self.user, purpose='login', consumed_at__isnull=False,
            ).count(),
            1,
        )

    def test_concurrent_resend_and_verification_leave_consistent_state(self):
        client, challenge, old_otp = self._start_login()
        session_key = self._session_cookie(client)
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(minutes=5),
        )
        resend_url = reverse('accounts:email_otp_resend')
        verify_url = reverse('accounts:email_otp_verify')
        new_otp_holder = []

        def resend():
            before = len(self.sent)
            local = self._client_with_session(session_key)
            response = local.post(resend_url)
            if len(self.sent) > before:
                new_otp_holder.append(self._last_otp())
            return response.status_code

        def verify():
            local = self._client_with_session(session_key)
            response = local.post(verify_url, {'otp': old_otp})
            return response.status_code

        resend_status, verify_status = self._run_concurrently([resend, verify])
        self.assertEqual(resend_status, 302)
        self.assertIn(verify_status, (302, 400))

        challenge.refresh_from_db()
        if verify_status == 302:
            # Verification won: challenge is consumed and resend must not
            # rotate or reactivate it afterwards.
            self.assertIsNotNone(challenge.consumed_at)
            self.assertEqual(challenge.resend_count, 0)
        else:
            # Resend won: old code failed and the challenge holds only the
            # rotated OTP with a new idempotency generation.
            self.assertIsNone(challenge.consumed_at)
            self.assertEqual(challenge.resend_count, 1)
            self.assertEqual(challenge.attempt_count, 1)
            self.assertTrue(new_otp_holder)
            self.assertNotEqual(new_otp_holder[0], old_otp)

    def test_rotated_old_otp_cannot_succeed(self):
        client, challenge, old_otp = self._start_login()
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(minutes=5),
        )
        client.post(reverse('accounts:email_otp_resend'))
        challenge.refresh_from_db()
        new_otp = self._last_otp()
        self.assertNotEqual(old_otp, new_otp)
        response = client.post(
            reverse('accounts:email_otp_verify'), {'otp': old_otp},
        )
        self.assertEqual(response.status_code, 400)
        challenge.refresh_from_db()
        self.assertIsNone(challenge.consumed_at)

    def test_consumed_challenge_cannot_be_reactivated_or_reused(self):
        client, _challenge, otp = self._start_login()
        pending_data = dict(client.session[email_otp.SESSION_PENDING])
        response = client.post(
            reverse('accounts:email_otp_verify'), {'otp': otp},
        )
        self.assertEqual(response.status_code, 302)
        challenge = EmailOTPChallenge.objects.get(user=self.user, purpose='login')
        consumed_at = challenge.consumed_at
        self.assertIsNotNone(consumed_at)

        # Replay the old pending state in a fresh anonymous session.
        replay = Client()
        replay.raise_request_exception = False
        session = replay.session
        session[email_otp.SESSION_PENDING] = pending_data
        session.save()
        response = replay.post(
            reverse('accounts:email_otp_verify'), {'otp': otp},
        )
        self.assertEqual(response.status_code, 400)
        challenge.refresh_from_db()
        self.assertEqual(challenge.consumed_at, consumed_at)
        self.assertNotIn('_auth_user_id', replay.session)

    def test_throttle_increments_are_not_lost(self):
        scope_user = f'pg-user-{uuid.uuid4()}'
        attempts_per_worker = 10
        worker_count = 4

        def worker():
            for _ in range(attempts_per_worker):
                with transaction.atomic():
                    email_otp._claim_throttles(
                        [(EmailOTPThrottle.SCOPE_SEND_USER, scope_user)],
                        timezone.now(),
                        enforce_limit=False,
                    )

        self._run_concurrently([worker] * worker_count)
        row = EmailOTPThrottle.objects.get(
            scope='send_user', value=scope_user,
        )
        self.assertEqual(row.attempt_count, attempts_per_worker * worker_count)

    @override_settings(EMAIL_OTP_SEND_MAX_PER_ACCOUNT=25)
    def test_throttle_limit_is_not_exceeded_under_concurrency(self):
        scope_user = f'pg-limit-{uuid.uuid4()}'
        outcomes = []
        outcomes_lock = threading.Lock()

        def worker():
            for _ in range(10):
                try:
                    with transaction.atomic():
                        email_otp._claim_throttles(
                            [(EmailOTPThrottle.SCOPE_SEND_USER, scope_user)],
                            timezone.now(),
                            enforce_limit=True,
                        )
                except email_otp.EmailOTPError as exc:
                    with outcomes_lock:
                        outcomes.append(exc.code)
                else:
                    with outcomes_lock:
                        outcomes.append('ok')

        self._run_concurrently([worker] * 4)
        row = EmailOTPThrottle.objects.get(
            scope='send_user', value=scope_user,
        )
        self.assertEqual(row.attempt_count, 25)
        self.assertEqual(outcomes.count('ok'), 25)
        self.assertEqual(outcomes.count('rate_limited'), 15)

    @override_settings(
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_ACCOUNT=2,
        EMAIL_OTP_VERIFY_MAX_FAILURES_PER_IP=100,
    )
    def test_concurrent_verify_failures_respect_account_limit(self):
        clients = []
        attempts = []
        verify_url = reverse('accounts:email_otp_verify')
        for _ in range(3):
            client, _challenge, otp = self._start_login()
            wrong = '000000' if otp != '000000' else '000001'
            clients.append(client)

            def attempt(client=client, wrong=wrong):
                return client.post(verify_url, {'otp': wrong}).status_code

            attempts.append(attempt)

        statuses = self._run_concurrently(attempts)
        self.assertEqual(sorted(statuses), [400, 400, 429])
        row = EmailOTPThrottle.objects.get(
            scope='verify_user', value=str(self.user.pk),
        )
        self.assertEqual(row.attempt_count, 2)
        for client in clients:
            self.assertNotIn('_auth_user_id', client.session)

    def test_row_locking_serializes_same_challenge(self):
        _client, challenge, _otp = self._start_login()
        locked = threading.Event()
        release = threading.Event()
        acquired = []

        def hold_lock():
            close_old_connections()
            try:
                with transaction.atomic():
                    EmailOTPChallenge.objects.select_for_update().get(pk=challenge.pk)
                    locked.set()
                    release.wait(timeout=10)
            finally:
                connections.close_all()

        def second_lock():
            close_old_connections()
            try:
                with transaction.atomic():
                    EmailOTPChallenge.objects.select_for_update().get(pk=challenge.pk)
                    acquired.append(time.monotonic())
            finally:
                connections.close_all()

        first = threading.Thread(target=hold_lock)
        first.start()
        self.assertTrue(locked.wait(timeout=10))
        second = threading.Thread(target=second_lock)
        second.start()
        time.sleep(0.3)
        self.assertFalse(acquired)
        release_time = time.monotonic()
        release.set()
        first.join(timeout=10)
        second.join(timeout=10)
        self.assertEqual(len(acquired), 1)
        self.assertGreaterEqual(acquired[0], release_time)

    def test_concurrent_resends_respect_cooldown_without_lost_throttle(self):
        client, challenge, _otp = self._start_login()
        EmailOTPChallenge.objects.filter(pk=challenge.pk).update(
            last_sent_at=timezone.now() - timedelta(minutes=5),
        )
        session_key = self._session_cookie(client)
        resend_url = reverse('accounts:email_otp_resend')

        def resend():
            local = self._client_with_session(session_key)
            response = local.post(resend_url)
            return response.status_code

        statuses = self._run_concurrently([resend, resend])
        self.assertEqual(statuses, [302, 302])
        challenge.refresh_from_db()
        self.assertEqual(challenge.resend_count, 1)
        throttle = EmailOTPThrottle.objects.get(
            scope='resend_user', value=str(self.user.pk),
        )
        self.assertEqual(throttle.attempt_count, 1)

    def test_no_deadlock_with_account_and_ip_throttle_lock_ordering(self):
        ip_a = f'198.51.100.{uuid.uuid4().int % 200 + 1}'
        ip_b = '203.0.113.9'
        results = []

        def worker(ip):
            now = timezone.now()
            pairs = email_otp._scope_pairs(
                ['send_ip', 'send_user'], self.user, _FakeRequest(ip),
            )
            with transaction.atomic():
                email_otp._claim_throttles(pairs, now, enforce_limit=False)
                results.append(ip)

        self._run_concurrently([
            lambda: worker(ip_a),
            lambda: worker(ip_a),
            lambda: worker(ip_b),
        ])
        self.assertEqual(len(results), 3)
        self.assertEqual(
            EmailOTPThrottle.objects.get(
                scope='send_user', value=str(self.user.pk),
            ).attempt_count,
            3,
        )
        self.assertEqual(
            EmailOTPThrottle.objects.get(
                scope='send_ip', value=ip_a,
            ).attempt_count,
            2,
        )
        self.assertEqual(
            EmailOTPThrottle.objects.get(
                scope='send_ip', value=ip_b,
            ).attempt_count,
            1,
        )


    @override_settings(
        EMAIL_OTP_SEND_MAX_PER_ACCOUNT=3,
        EMAIL_OTP_SEND_MAX_PER_IP=100,
    )
    def test_concurrent_otp_initiation_respects_account_send_limit(self):
        login_url = reverse('accounts:login')

        def attempt():
            local = Client()
            local.raise_request_exception = False
            response = local.post(
                login_url,
                {'username': 'pg_otp', 'password': PASSWORD},
                REMOTE_ADDR='203.0.113.20',
            )
            return response.status_code

        statuses = self._run_concurrently([attempt] * 5)
        self.assertEqual(sorted(statuses), [302, 302, 302, 429, 429], statuses)
        throttle = EmailOTPThrottle.objects.get(
            scope='send_user', value=str(self.user.pk),
        )
        self.assertEqual(throttle.attempt_count, 3)
        challenges = EmailOTPChallenge.objects.filter(
            user=self.user, purpose='login',
        )
        self.assertEqual(challenges.count(), 3)
        self.assertEqual(
            challenges.filter(
                consumed_at__isnull=True, invalidated_at__isnull=True,
            ).count(),
            3,
        )
        self.assertEqual(len(self.sent), 3)

    @override_settings(
        EMAIL_OTP_SEND_MAX_PER_ACCOUNT=100,
        EMAIL_OTP_SEND_MAX_PER_IP=3,
    )
    def test_concurrent_otp_initiation_respects_ip_send_limit(self):
        ip = '203.0.113.21'
        users = []
        for _ in range(5):
            uid = uuid.uuid4().hex[:8]
            users.append(CustomUser.objects.create_user(
                username=f'pg_ip_login_{uid}',
                email=f'pg_ip_{uid}@kapedemanubag.com',
                password=PASSWORD,
                role='customer',
            ))
        login_url = reverse('accounts:login')

        def attempt(user):
            def run():
                local = Client()
                local.raise_request_exception = False
                response = local.post(
                    login_url,
                    {'username': user.get_username(), 'password': PASSWORD},
                    REMOTE_ADDR=ip,
                )
                return response.status_code
            return run

        statuses = self._run_concurrently([attempt(u) for u in users])
        self.assertEqual(sorted(statuses), [302, 302, 302, 429, 429], statuses)
        throttle = EmailOTPThrottle.objects.get(scope='send_ip', value=ip)
        self.assertEqual(throttle.attempt_count, 3)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(purpose='login').count(), 3,
        )
        self.assertEqual(len(self.sent), 3)

    def test_concurrent_verify_and_deactivation_invalidate_session(self):
        def deactivate_account():
            loaded = CustomUser.objects.get(pk=self.user.pk)
            loaded.deactivate()

        challenge, old_version = self._run_verification_until_post_consume(
            deactivate_account,
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deactivated_at)
        self.assertEqual(self.user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        consumed = challenge.consumed_at is not None
        invalidated = challenge.invalidated_at is not None
        self.assertEqual(consumed + invalidated, 1)
        self.assertIsNotNone(challenge.consumed_at)
        self.assertIsNone(challenge.invalidated_at)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(
                user=self.user, purpose='login', consumed_at__isnull=False,
            ).count(),
            1,
        )

    def test_concurrent_verify_and_email_change_invalidate_session(self):
        new_email = 'pg.otp.changed@kapedemanubag.com'

        def change_email():
            loaded = CustomUser.objects.get(pk=self.user.pk)
            loaded.email = new_email
            loaded.save(update_fields=['email'])

        challenge, old_version = self._run_verification_until_post_consume(
            change_email,
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, new_email)
        self.assertEqual(self.user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        consumed = challenge.consumed_at is not None
        invalidated = challenge.invalidated_at is not None
        self.assertEqual(consumed + invalidated, 1)
        self.assertIsNotNone(challenge.consumed_at)
        self.assertIsNone(challenge.invalidated_at)
        self.assertEqual(
            EmailOTPChallenge.objects.filter(
                user=self.user, purpose='login', consumed_at__isnull=False,
            ).count(),
            1,
        )


class _FakeRequest:
    def __init__(self, ip):
        self.META = {'REMOTE_ADDR': ip}
        self.headers = {}


@skipUnless(_is_postgresql(), 'PostgreSQL-only concurrency test suite')
class PostgreSQLAccountLifecycleConcurrencyTests(TransactionTestCase):
    """Real PostgreSQL tests for account lifecycle and password atomicity."""

    reset_sequences = True
    PASSWORD_CHANGE_URL = '/accounts/password/change/'
    PROFILE_URL = '/accounts/profile/'

    def setUp(self):
        super().setUp()
        self._send_patch = mock.patch(
            'kape_de_manubag.email_transport.send_email',
            return_value='provider-msg-tx-1',
        )
        self._send_patch.start()
        self.addCleanup(self._send_patch.stop)

    def _pending_challenge(self, user):
        return EmailOTPChallenge.objects.create(
            user=user,
            purpose=EmailOTPChallenge.PURPOSE_LOGIN,
            session_binding_hash='a' * 64,
            otp_hmac_hash='b' * 64,
            recipient_binding_hash=email_otp.recipient_binding_hash(user.email),
            account_binding_hash=email_otp.account_binding_hash(user),
            auth_version=user.auth_version,
            expires_at=timezone.now() + timedelta(minutes=5),
            last_sent_at=timezone.now(),
        )

    def _run_workers(self, workers):
        """Run callables in independent threads and collect results/errors."""
        results = [None] * len(workers)
        errors = []

        def runner(index, worker):
            close_old_connections()
            try:
                results[index] = worker()
            except Exception as exc:  # surfaced in assertions below
                errors.append((index, exc))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=runner, args=(i, worker))
            for i, worker in enumerate(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive(), 'concurrent worker timed out')
        return results, errors

    def _run_loaded_actions(self, loaders, actions):
        """Load each row before a shared barrier, then run each action."""
        barrier = threading.Barrier(len(loaders))

        def make_worker(loader, action):
            def worker():
                state = loader()
                barrier.wait(timeout=10)
                return action(state)
            return worker

        return self._run_workers([
            make_worker(loader, action)
            for loader, action in zip(loaders, actions)
        ])

    def test_concurrent_email_changes_keep_both_auth_version_increments(self):
        user = CustomUser.objects.create_user(
            username='pg_lifecycle_email',
            email='pg.lifecycle@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
        )
        challenge = self._pending_challenge(user)
        client = Client()
        establish_otp_proof(client, user)
        old_version = user.auth_version
        emails = (
            'pg.first.change@kapedemanubag.com',
            'pg.second.change@kapedemanubag.com',
        )

        def change_to(email):
            def action(loaded):
                loaded.email = email
                loaded.save(update_fields=['email'])
                return loaded.email
            return action

        results, errors = self._run_loaded_actions(
            [
                lambda: CustomUser.objects.get(pk=user.pk),
                lambda: CustomUser.objects.get(pk=user.pk),
            ],
            [change_to(emails[0]), change_to(emails[1])],
        )
        self.assertEqual(errors, [])
        self.assertEqual(set(results), set(emails))

        user.refresh_from_db()
        self.assertIn(user.email, emails)
        self.assertEqual(user.auth_version, old_version + 2)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'email_change')

        response = client.get(self.PROFILE_URL)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, client.session)

    def test_concurrent_admin_deactivation_keeps_one_active_admin(self):
        admin_a = CustomUser.objects.create_superuser(
            username='pg_admin_a', email='pg.admin.a@kapedemanubag.com',
            password=PASSWORD, role='admin',
        )
        admin_b = CustomUser.objects.create_superuser(
            username='pg_admin_b', email='pg.admin.b@kapedemanubag.com',
            password=PASSWORD, role='admin',
        )
        challenge_a = self._pending_challenge(admin_a)
        challenge_b = self._pending_challenge(admin_b)
        client_a = Client()
        client_b = Client()
        establish_otp_proof(client_a, admin_a)
        establish_otp_proof(client_b, admin_b)
        old_versions = (admin_a.auth_version, admin_b.auth_version)

        results, errors = self._run_loaded_actions(
            [
                lambda: CustomUser.objects.get(pk=admin_a.pk),
                lambda: CustomUser.objects.get(pk=admin_b.pk),
            ],
            [lambda loaded: loaded.deactivate(), lambda loaded: loaded.deactivate()],
        )
        self.assertEqual(results, [None, None])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0][1], ValidationError)

        admin_a.refresh_from_db()
        admin_b.refresh_from_db()
        self.assertEqual(
            CustomUser.objects.filter(
                Q(role='admin') | Q(is_superuser=True),
                is_active=True,
            ).count(),
            1,
        )
        active = [admin_a, admin_b]
        active = [u for u in active if u.is_active]
        inactive = [u for u in (admin_a, admin_b) if not u.is_active]
        self.assertEqual(len(active), 1)
        self.assertEqual(len(inactive), 1)
        self.assertEqual(active[0].auth_version, old_versions[0 if active[0].pk == admin_a.pk else 1])
        self.assertEqual(
            inactive[0].auth_version,
            old_versions[0 if inactive[0].pk == admin_a.pk else 1] + 1,
        )
        self.assertIsNotNone(inactive[0].deactivated_at)
        challenge_a.refresh_from_db()
        challenge_b.refresh_from_db()
        self.assertEqual(
            sum(1 for c in (challenge_a, challenge_b) if c.invalidated_at is not None),
            1,
        )

        # The deactivated admin's proof is invalid; the surviving admin keeps
        # a valid session because their account did not change.
        inactive_client = client_a if inactive[0].pk == admin_a.pk else client_b
        active_client = client_b if inactive_client is client_a else client_a
        self.assertEqual(inactive_client.get(self.PROFILE_URL).status_code, 302)
        self.assertEqual(active_client.get(self.PROFILE_URL).status_code, 200)

    def test_concurrent_password_changes_update_once_and_reject_the_loser(self):
        user = CustomUser.objects.create_user(
            username='pg_pw_race',
            email='pg.pw.race@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
        )
        challenge = self._pending_challenge(user)
        client_a = Client()
        client_b = Client()
        establish_otp_proof(client_a, user)
        establish_otp_proof(client_b, user)
        old_version = user.auth_version
        new_passwords = ('PG-New-Pass-A!2026', 'PG-New-Pass-B!2026')
        barrier = threading.Barrier(2)

        def change(client, new_password):
            def worker():
                barrier.wait(timeout=10)
                response = client.post(
                    self.PASSWORD_CHANGE_URL,
                    {
                        'current_password': PASSWORD,
                        'new_password1': new_password,
                        'new_password2': new_password,
                    },
                )
                return response.status_code, response.get('Location', '')
            return worker

        results, errors = self._run_workers([
            change(client_a, new_passwords[0]),
            change(client_b, new_passwords[1]),
        ])
        self.assertEqual(errors, [])
        winning_indexes = [
            index for index, (_status, location) in enumerate(results)
            if location.endswith('/accounts/profile/')
        ]
        self.assertEqual(len(winning_indexes), 1, results)
        winner_client, loser_client = (
            (client_a, client_b)
            if winning_indexes[0] == 0
            else (client_b, client_a)
        )
        self.assertEqual(winner_client.get(self.PROFILE_URL).status_code, 200)
        self.assertEqual(winner_client.session[SESSION_KEY], str(user.pk))

        user.refresh_from_db()
        self.assertEqual(user.auth_version, old_version + 1)
        winning_proof = winner_client.session[email_otp.SESSION_PROOF]
        self.assertEqual(winning_proof['auth_version'], user.auth_version)
        self.assertTrue(
            any(user.check_password(pw) for pw in new_passwords),
        )
        self.assertFalse(user.check_password(PASSWORD))
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertEqual(challenge.invalidation_reason, 'password_change')

        losing_response = loser_client.get(self.PROFILE_URL)
        self.assertEqual(losing_response.status_code, 302)
        self.assertNotIn(SESSION_KEY, loser_client.session)
        self.assertNotIn(email_otp.SESSION_PROOF, loser_client.session)

    def test_password_change_racing_deactivation_is_atomic_and_invalidates_proof(self):
        user = CustomUser.objects.create_user(
            username='pg_pw_deactivate',
            email='pg.pw.deactivate@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
        )
        challenge = self._pending_challenge(user)
        client = Client()
        establish_otp_proof(client, user)
        session_key = client.cookies.get(settings.SESSION_COOKIE_NAME).value
        old_version = user.auth_version
        new_password = 'PG-Deactivate-Race!2026'
        barrier = threading.Barrier(2)

        def change_password():
            barrier.wait(timeout=10)
            local = Client()
            local.cookies[settings.SESSION_COOKIE_NAME] = session_key
            response = local.post(
                self.PASSWORD_CHANGE_URL,
                {
                    'current_password': PASSWORD,
                    'new_password1': new_password,
                    'new_password2': new_password,
                },
            )
            return response.status_code, response.get('Location', '')

        def deactivate_account():
            loaded = CustomUser.objects.get(pk=user.pk)
            barrier.wait(timeout=10)
            loaded.deactivate()
            return 'deactivated'

        results, errors = self._run_workers([
            change_password, deactivate_account,
        ])
        self.assertEqual(errors, [], results)
        self.assertEqual(results[1], 'deactivated')

        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.deactivated_at)
        changed = user.check_password(new_password)
        if changed:
            self.assertEqual(results[0], (302, '/accounts/profile/'))
            self.assertEqual(user.auth_version, old_version + 2)
        else:
            self.assertTrue(user.check_password(PASSWORD))
            self.assertEqual(user.auth_version, old_version + 1)
        challenge.refresh_from_db()
        self.assertIsNotNone(challenge.invalidated_at)
        self.assertIn(
            challenge.invalidation_reason,
            ('password_change', 'deactivated'),
        )

        # The final account is inactive, so the earlier proof must fail.
        response = client.get(self.PROFILE_URL)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SESSION_KEY, client.session)

    def test_concurrent_password_resets_with_same_token_only_one_succeeds(self):
        user = CustomUser.objects.create_user(
            username='pg_pw_reset_race',
            email='pg.pw.reset.race@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
        )
        pending = self._pending_challenge(user)
        old_version = user.auth_version
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        url = reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        )
        passwords = ('PG-Reset-Pass-A!2026', 'PG-Reset-Pass-B!2026')
        initial_barrier = threading.Barrier(2)
        original_check = default_token_generator.check_token
        thread_state = threading.local()

        def gated_check(user_arg, token_arg):
            result = original_check(user_arg, token_arg)
            if not getattr(thread_state, 'initial_checked', False):
                thread_state.initial_checked = True
                if result:
                    initial_barrier.wait(timeout=10)
            return result

        start = threading.Barrier(3)
        pids = [None, None]
        results = [None, None]
        errors = []
        results_lock = threading.Lock()

        def reset(index, new_password):
            def worker():
                close_old_connections()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_backend_pid()')
                        pids[index] = cursor.fetchone()[0]
                    start.wait(timeout=10)
                    local = Client()
                    local.raise_request_exception = False
                    response = local.post(url, {
                        'new_password1': new_password,
                        'new_password2': new_password,
                    })
                    with results_lock:
                        results[index] = (
                            response.status_code,
                            bool(
                                (getattr(response, 'context', None) or {})
                                .get('invalid_link')
                            ),
                            response.get('Location', ''),
                        )
                except Exception as exc:
                    with results_lock:
                        errors.append((index, repr(exc)))
                    try:
                        start.abort()
                    except Exception:
                        pass
                finally:
                    connections.close_all()
            return worker

        threads = [
            threading.Thread(target=reset(index, passwords[index]))
            for index in range(2)
        ]
        started = []
        table_name = connection.ops.quote_name(CustomUser._meta.db_table)
        with mock.patch.object(
            default_token_generator, 'check_token', new=gated_check,
        ):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_backend_pid()')
                        holder_pid = cursor.fetchone()[0]
                        cursor.execute(
                            f'SELECT id FROM {table_name} '
                            'WHERE id = %s FOR UPDATE',
                            [user.pk],
                        )
                    for thread in threads:
                        thread.start()
                        started.append(thread)
                    try:
                        start.wait(timeout=10)
                    except threading.BrokenBarrierError:
                        self.fail('reset worker failed before lock contention')
                    _wait_until_blocked(self, holder_pid, pids)
                    user.refresh_from_db()
                    self.assertEqual(user.auth_version, old_version)
            finally:
                initial_barrier.abort()
                start.abort()
                for thread in started:
                    thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive(), 'reset worker timed out')
        self.assertEqual(errors, [])
        self.assertNotIn(None, results)
        self.assertEqual(sorted(result[0] for result in results), [200, 302])
        success_index = next(
            index for index, result in enumerate(results)
            if result[0] == 302
        )
        loser_result = results[1 - success_index]
        self.assertEqual(loser_result[0], 200)
        self.assertTrue(
            loser_result[1], 'losing reset must render invalid_link',
        )
        winning_password = passwords[success_index]
        losing_password = passwords[1 - success_index]
        user.refresh_from_db()
        self.assertEqual(user.auth_version, old_version + 1)
        self.assertTrue(user.check_password(winning_password))
        self.assertFalse(user.check_password(losing_password))
        self.assertFalse(user.check_password(PASSWORD))
        pending.refresh_from_db()
        self.assertIsNotNone(pending.invalidated_at)
        self.assertEqual(pending.invalidation_reason, 'password_reset')
        self.assertEqual(
            AuditLog.objects.filter(action='account.password_reset').count(), 1,
        )

        reuse = Client()
        reuse.raise_request_exception = False
        reuse_response = reuse.post(url, {
            'new_password1': losing_password,
            'new_password2': losing_password,
        })
        self.assertEqual(reuse_response.status_code, 200)
        self.assertTrue(
            (getattr(reuse_response, 'context', None) or {})
            .get('invalid_link')
        )
        user.refresh_from_db()
        self.assertEqual(user.auth_version, old_version + 1)
        self.assertTrue(user.check_password(winning_password))
        self.assertFalse(user.check_password(losing_password))
        pending.refresh_from_db()
        self.assertIsNotNone(pending.invalidated_at)

    def test_password_reset_racing_deactivation_does_not_reactivate(self):
        username = 'pg_pw_reset_deactivate'
        user = CustomUser.objects.create_user(
            username=username,
            email='pg.pw.reset.deactivate@kapedemanubag.com',
            password=PASSWORD,
            role='customer',
        )
        old_version = user.auth_version
        new_password = 'Kx7!mPq2#Vz9'
        stale_client = Client()
        establish_otp_proof(stale_client, user)

        pending_client = Client()
        with mock.patch(
            'apps.accounts.email_otp.generate_otp', return_value='246810',
        ):
            login_response = pending_client.post(
                reverse('accounts:login'),
                {'username': username, 'password': PASSWORD},
            )
        self.assertEqual(login_response.status_code, 302)
        pending_challenge = EmailOTPChallenge.objects.get(
            user=user, purpose='login', consumed_at__isnull=True,
        )

        # establish_otp_proof() logs the user in, which updates last_login.
        # Refresh so the password-reset token hashes the current DB state.
        user.refresh_from_db()
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        url = reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uid, 'token': token},
        )
        reset_paused = threading.Event()
        allow_reset = threading.Event()
        original_check = default_token_generator.check_token
        thread_state = threading.local()

        def gated_check(user_arg, token_arg):
            result = original_check(user_arg, token_arg)
            if not getattr(thread_state, 'initial_checked', False):
                thread_state.initial_checked = True
                if result:
                    reset_paused.set()
                    if not allow_reset.wait(timeout=15):
                        raise RuntimeError('reset worker was not released')
            return result

        result = {}
        errors = []

        def reset_worker():
            close_old_connections()
            try:
                local = Client()
                local.raise_request_exception = False
                response = local.post(url, {
                    'new_password1': new_password,
                    'new_password2': new_password,
                })
                result.update({
                    'status': response.status_code,
                    'invalid_link': bool(
                        (getattr(response, 'context', None) or {})
                        .get('invalid_link')
                    ),
                    'authenticated': SESSION_KEY in local.session,
                })
            except Exception as exc:
                errors.append(repr(exc))
            finally:
                connections.close_all()

        with mock.patch.object(
            default_token_generator, 'check_token', new=gated_check,
        ):
            thread = threading.Thread(target=reset_worker)
            thread.start()
            try:
                self.assertTrue(
                    reset_paused.wait(timeout=15),
                    'Reset request did not pass initial token check',
                )
                self.assertTrue(
                    thread.is_alive(),
                    'Reset request finished before deactivation',
                )
                loaded = CustomUser.objects.get(pk=user.pk)
                loaded.deactivate()
            finally:
                allow_reset.set()
                thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), 'reset worker timed out')
        self.assertEqual(errors, [])
        self.assertEqual(result.get('status'), 200)
        self.assertTrue(
            result.get('invalid_link'),
            'losing reset must render invalid_link',
        )
        self.assertFalse(result.get('authenticated'))

        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.deactivated_at)
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.check_password(new_password))
        self.assertEqual(user.auth_version, old_version + 1)
        pending_challenge.refresh_from_db()
        self.assertIsNotNone(pending_challenge.invalidated_at)
        self.assertEqual(
            pending_challenge.invalidation_reason, 'deactivated',
        )

        pending_client.raise_request_exception = False
        verify_response = pending_client.post(
            reverse('accounts:email_otp_verify'), {'otp': '246810'},
        )
        self.assertEqual(verify_response.status_code, 400)
        self.assertNotIn(SESSION_KEY, pending_client.session)
        stale_response = stale_client.get(self.PROFILE_URL)
        self.assertEqual(stale_response.status_code, 302)
        self.assertNotIn(SESSION_KEY, stale_client.session)
        self.assertNotIn(email_otp.SESSION_PROOF, stale_client.session)
