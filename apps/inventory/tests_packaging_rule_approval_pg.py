"""PostgreSQL-only concurrency tests for the Packaging Rule approval workflow.

SQLite serialises all writes with one database-level lock and ignores
SELECT FOR UPDATE, so a "concurrency" test there proves nothing.  Every test
here skips itself unless the default database is PostgreSQL.

The rule proven here: two Owners cannot both act on one proposal, and a
proposal can never create two active rules.
"""

import functools
import threading
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.otp_test_support import unique_email
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    PackagingRuleSubmission,
    ProductPackagingRule,
)
from apps.inventory.services import (
    PackagingConfigError,
    approve_packaging_rule_submission,
    reject_packaging_rule_submission,
    submit_packaging_rule,
)
from apps.menu.models import Category, Product

User = get_user_model()

_BARRIER_TIMEOUT = 10
_JOIN_TIMEOUT = 35
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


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


def _user(role='admin'):
    return User.objects.create_user(
        username=f'pgrule_{role}_{_uid()}', password='x', role=role,
        email=unique_email(),
    )


def _product():
    name = f'PgRuleProd_{_uid()}'
    category = Category.objects.create(name=f'PgRuleCat_{_uid()}', slug=name.lower())
    return Product.objects.create(
        category=category, name=name, price=Decimal('50.00'), stock_quantity=0,
    )


def _approved_profile():
    item = InventoryItem.objects.create(
        name=f'PgRulePkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal('500.000'),
    )
    profile = PackagingProfile.objects.create(
        name=f'PgRuleProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=1, approved_at=timezone.now(), approval_note='Synthetic',
    )
    PackagingProfileItem.objects.create(
        profile=profile, inventory_item=item, quantity=Decimal('1.000'),
    )
    return profile


def _worker_approve(submission_id, user_pk, barrier, results, idx):
    from django.db import connection as c
    try:
        barrier.wait(timeout=_BARRIER_TIMEOUT)
        approve_packaging_rule_submission(submission_id, User.objects.get(pk=user_pk))
        results[idx] = ('ok',)
    except PackagingConfigError as exc:
        results[idx] = ('config_error', str(exc))
    except Exception as exc:  # pragma: no cover - diagnostics
        results[idx] = ('unexpected', type(exc).__name__, str(exc))
    finally:
        c.close()


def _worker_reject(submission_id, user_pk, barrier, results, idx):
    from django.db import connection as c
    try:
        barrier.wait(timeout=_BARRIER_TIMEOUT)
        reject_packaging_rule_submission(submission_id, User.objects.get(pk=user_pk))
        results[idx] = ('ok',)
    except PackagingConfigError as exc:
        results[idx] = ('config_error', str(exc))
    except Exception as exc:  # pragma: no cover - diagnostics
        results[idx] = ('unexpected', type(exc).__name__, str(exc))
    finally:
        c.close()


class ConcurrentRuleSubmissionApprovalTests(TransactionTestCase):
    """Two Owners act on the same proposal at the same time."""

    def setUp(self):
        self.owner_a = _user()
        self.owner_b = _user()
        self.cashier = _user('cashier')
        self.product = _product()
        self.profile = _approved_profile()

    def _pending_submission(self):
        return submit_packaging_rule(
            product_id=self.product.pk,
            size='none',
            order_type='takeout',
            profile_id=self.profile.pk,
            submitted_by=self.cashier,
        )

    def _run(self, worker, submission, users):
        barrier = threading.Barrier(len(users))
        results = [None] * len(users)
        threads = [
            threading.Thread(
                target=worker,
                args=(submission.pk, user.pk, barrier, results, index),
            )
            for index, user in enumerate(users)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=_JOIN_TIMEOUT)
        for result in results:
            self.assertIsNotNone(result)
            self.assertNotEqual(result[0], 'unexpected', str(result))
        return results

    @_require_postgresql
    def test_only_one_concurrent_approval_wins(self):
        submission = self._pending_submission()
        results = self._run(
            _worker_approve, submission, [self.owner_a, self.owner_b],
        )
        outcomes = sorted(result[0] for result in results)
        self.assertEqual(outcomes, ['config_error', 'ok'])

        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )

    @_require_postgresql
    def test_concurrent_approve_and_reject_cannot_both_win(self):
        submission = self._pending_submission()
        barrier = threading.Barrier(2)
        results = [None, None]
        threads = [
            threading.Thread(
                target=_worker_approve,
                args=(submission.pk, self.owner_a.pk, barrier, results, 0),
            ),
            threading.Thread(
                target=_worker_reject,
                args=(submission.pk, self.owner_b.pk, barrier, results, 1),
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=_JOIN_TIMEOUT)
        for result in results:
            self.assertIsNotNone(result)
            self.assertNotEqual(result[0], 'unexpected', str(result))

        outcomes = sorted(result[0] for result in results)
        self.assertEqual(outcomes, ['config_error', 'ok'])

        submission.refresh_from_db()
        rule_count = ProductPackagingRule.objects.filter(
            product=self.product,
        ).count()
        if submission.status == PackagingRuleSubmission.STATUS_APPROVED:
            self.assertEqual(rule_count, 1)
        else:
            self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_REJECTED)
            self.assertEqual(rule_count, 0)
