"""Packaging Rule approval workflow tests.

Covers the rule that a Cashier's packaging rule change never affects the
active configuration until an Owner/Admin approves it:

  - Cashier creates a rule      → pending submission, no active rule.
  - Cashier edits a rule        → pending submission, active rule unchanged.
  - Cashier cannot approve/reject, even with a direct POST.
  - Owner creates/edits         → active rule immediately.
  - Owner approves/rejects      → applied atomically, metadata recorded.
  - resolve_plan() only ever reads approved ProductPackagingRule rows.

All fixtures are synthetic.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    PackagingRuleSubmission,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
)
from apps.inventory.services import (
    PackagingConfigError,
    PackagingRuleMissingError,
    approve_packaging_rule_submission,
    reject_packaging_rule_submission,
    resolve_plan,
    submit_packaging_rule,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-rule-approval-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'rules_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _product():
    name = f'RuleProd_{_uid()}'
    category = Category.objects.create(name=f'RuleCat_{_uid()}', slug=name.lower())
    return Product.objects.create(
        category=category, name=name, price=Decimal('50.00'), stock_quantity=0,
    )


def _ingredient():
    return InventoryItem.objects.create(
        name=f'RuleIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal('1000.000'),
    )


def _packaging_item():
    return InventoryItem.objects.create(
        name=f'RulePkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal('500.000'),
    )


def _approved_profile(packaging_item=None, revision=1):
    profile = PackagingProfile.objects.create(
        name=f'RuleProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=revision,
        approved_at=timezone.now(),
        approval_note='Synthetic',
    )
    if packaging_item is not None:
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=packaging_item,
            quantity=Decimal('1.000'),
        )
    return profile


def _pending_profile():
    return PackagingProfile.objects.create(
        name=f'RulePending_{_uid()}',
        status=PackagingProfile.STATUS_PENDING,
        revision=1,
    )


def _approved_recipe(product, ingredient, size='none'):
    recipe = Recipe.objects.create(
        product=product, size=size,
        status=Recipe.STATUS_APPROVED, revision=1,
        approved_at=timezone.now(), approval_note='Synthetic',
    )
    RecipeItem.objects.create(
        recipe=recipe, inventory_item=ingredient, quantity=Decimal('10.000'),
    )
    return recipe


def _rule(product, profile=None, size='none', order_type='takeout',
          no_packaging=False):
    return ProductPackagingRule.objects.create(
        product=product, size=size, order_type=order_type,
        profile=profile, no_packaging=no_packaging,
        confirmed_at=timezone.now(), updated_at=timezone.now(),
    )


def _payload(product, profile=None, size='none', order_type='takeout',
             no_packaging=False):
    return {
        'product_id':           product.pk,
        'size':                 size,
        'order_type':           order_type,
        'use_packaging_profile': '' if no_packaging else 'on',
        'profile_id':           '' if profile is None else profile.pk,
    }


class PackagingRuleApprovalBase(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.product = _product()
        self.ingredient = _ingredient()
        self.packaging_item = _packaging_item()
        self.profile_a = _approved_profile(self.packaging_item)
        self.profile_b = _approved_profile(self.packaging_item)
        _approved_recipe(self.product, self.ingredient)


# ═════════════════════════════════════════════════════════════════════════════
# Cashier
# ═════════════════════════════════════════════════════════════════════════════

class CashierPackagingRuleTests(PackagingRuleApprovalBase):

    def test_cashier_new_rule_becomes_pending_submission_only(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(self.product, self.profile_a),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(product=self.product)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertIsNone(submission.target_rule_id)
        self.assertEqual(submission.submitted_by, self.cashier)
        self.assertEqual(submission.profile, self.profile_a)
        # No active rule was created.
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_cashier_edit_keeps_active_rule_unchanged(self):
        rule = _rule(self.product, self.profile_a)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(self.product, self.profile_b),
        )
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile_a)
        submission = PackagingRuleSubmission.objects.get(
            target_rule=rule,
        )
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.profile, self.profile_b)

    def test_cashier_edit_creates_no_extra_active_rule(self):
        rule = _rule(self.product, self.profile_a)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(self.product, self.profile_b),
        )
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )

    def test_cashier_cannot_approve(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_rule_submission_edit_approve', args=[submission.pk]),
            _payload(self.product, self.profile_a),
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertIsNone(submission.reviewed_at)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )
        with self.assertRaises(PackagingConfigError):
            approve_packaging_rule_submission(submission.pk, self.cashier, '')
        with self.assertRaises(PackagingConfigError):
            reject_packaging_rule_submission(submission.pk, self.cashier, '')

    def test_kitchen_cannot_submit(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(self.product, self.profile_a),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_conflicting_pending_submission_refused(self):
        establish_otp_proof(self.client, self.cashier)
        data = _payload(self.product, self.profile_a)
        self.client.post(reverse('inventory:packaging_rule_create'), data)
        self.client.post(reverse('inventory:packaging_rule_create'), data)
        self.assertEqual(
            PackagingRuleSubmission.objects.filter(product=self.product).count(), 1,
        )

    def test_conflicting_pending_submission_refused_by_service(self):
        submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        with self.assertRaises(PackagingConfigError):
            submit_packaging_rule(
                product_id=self.product.pk, size='none', order_type='takeout',
                profile_id=self.profile_b.pk, submitted_by=self.cashier,
            )

    def test_two_pending_proposals_for_one_rule_refused(self):
        rule = _rule(self.product, self.profile_a)
        submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        with self.assertRaises(PackagingConfigError):
            submit_packaging_rule(
                product_id=self.product.pk, size='none', order_type='takeout',
                profile_id=self.profile_a.pk, submitted_by=self.cashier,
                existing_rule_id=rule.pk,
            )

    def test_db_blocks_duplicate_pending_submission(self):
        submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PackagingRuleSubmission.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile_b, no_packaging=False,
                    status=PackagingRuleSubmission.STATUS_PENDING,
                )

    def test_submission_with_pending_profile_refused(self):
        draft = _pending_profile()
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(self.product, draft),
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )
        with self.assertRaises(PackagingConfigError):
            submit_packaging_rule(
                product_id=self.product.pk, size='none', order_type='takeout',
                profile_id=draft.pk, submitted_by=self.cashier,
            )

    def test_cashier_can_resubmit_after_rejection(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        reject_packaging_rule_submission(submission.pk, self.owner, 'Not correct')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(self.product, self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        self.assertEqual(
            PackagingRuleSubmission.objects.filter(
                product=self.product,
                status=PackagingRuleSubmission.STATUS_PENDING,
            ).count(),
            1,
        )
        # The rejected proposal is kept.
        self.assertTrue(
            PackagingRuleSubmission.objects.filter(
                pk=submission.pk,
                status=PackagingRuleSubmission.STATUS_REJECTED,
            ).exists()
        )


# ═════════════════════════════════════════════════════════════════════════════
# Owner / Admin
# ═════════════════════════════════════════════════════════════════════════════

class OwnerPackagingRuleTests(PackagingRuleApprovalBase):

    def test_owner_create_is_active_at_once(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(self.product, self.profile_a),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertEqual(rule.profile, self.profile_a)
        self.assertEqual(rule.confirmed_by, self.owner)
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_owner_edit_updates_active_rule_at_once(self):
        rule = _rule(self.product, self.profile_a)
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(self.product, self.profile_b),
        )
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile_b)
        self.assertEqual(rule.updated_by, self.owner)
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(target_rule=rule).exists()
        )

    def test_list_shows_pending_proposal(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.owner)
        body = self.client.get(
            reverse('inventory:packaging_rule_list')
        ).content.decode()
        self.assertIn('Needs Approval', body)
        self.assertIn(self.product.name, body)
        self.assertIn('>Review</a>', body)
        self.assertIn(
            reverse('inventory:packaging_rule_submission_edit_approve', args=[submission.pk]),
            body,
        )
        self.assertNotIn('>Approve</button>', body)
        self.assertNotIn('Edit &amp; Approve', body)

    def test_owner_approves_new_rule_submission(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_rule_submission_edit_approve', args=[submission.pk]),
            _payload(self.product, self.profile_a),
        )
        submission.refresh_from_db()
        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.reviewed_by, self.owner)
        self.assertIsNotNone(submission.reviewed_at)
        self.assertEqual(rule.profile, self.profile_a)
        self.assertEqual(rule.confirmed_by, self.owner)
        self.assertTrue(
            AuditLog.objects.filter(
                action='inventory.packaging_rule_submission_approve',
                user=self.owner,
            ).exists()
        )

    def test_owner_approves_proposed_edit(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_rule_submission_edit_approve', args=[submission.pk]),
            _payload(self.product, self.profile_b),
        )
        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(rule.profile, self.profile_b)
        self.assertEqual(rule.updated_by, self.owner)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )

    def test_owner_approves_proposal_that_changes_size(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='small', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        approve_packaging_rule_submission(submission.pk, self.owner)
        rule.refresh_from_db()
        self.assertEqual(rule.size, 'small')
        self.assertEqual(rule.profile, self.profile_b)

    def test_owner_approves_no_packaging_proposal(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            no_packaging=True, submitted_by=self.cashier,
        )
        approve_packaging_rule_submission(submission.pk, self.owner)
        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_owner_rejects_submission_via_service(self):
        # Rejection is no longer in the interface; the service remains the
        # administrative disposition path and keeps the history.
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        reject_packaging_rule_submission(
            submission.pk, self.owner, 'Profile B is wrong for this product.',
        )
        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_REJECTED)
        self.assertEqual(submission.reviewed_by, self.owner)
        self.assertIsNotNone(submission.reviewed_at)
        self.assertIn('Profile B', submission.review_note)
        # Active rule is untouched and the rejected record is kept.
        self.assertEqual(rule.profile, self.profile_a)
        self.assertTrue(
            PackagingRuleSubmission.objects.filter(pk=submission.pk).exists()
        )

    def test_cannot_approve_twice(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        approve_packaging_rule_submission(submission.pk, self.owner)
        with self.assertRaises(PackagingConfigError):
            approve_packaging_rule_submission(submission.pk, self.owner)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )

    def test_cannot_reject_twice(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        reject_packaging_rule_submission(submission.pk, self.owner)
        with self.assertRaises(PackagingConfigError):
            reject_packaging_rule_submission(submission.pk, self.owner)

    def test_cannot_reject_approved_submission(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        approve_packaging_rule_submission(submission.pk, self.owner)
        with self.assertRaises(PackagingConfigError):
            reject_packaging_rule_submission(submission.pk, self.owner)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)

    def test_get_does_not_approve(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.owner)
        edit_response = self.client.get(
            reverse('inventory:packaging_rule_submission_edit_approve',
                    args=[submission.pk]),
        )
        self.assertEqual(edit_response.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_approval_refused_when_profile_not_approved_under_lock(self):
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        # The profile is retired between submission and approval.
        PackagingProfile.objects.filter(pk=self.profile_a.pk).update(
            status=PackagingProfile.STATUS_RETIRED,
        )
        with self.assertRaises(PackagingConfigError):
            approve_packaging_rule_submission(submission.pk, self.owner)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )


# ═════════════════════════════════════════════════════════════════════════════
# Order processing
# ═════════════════════════════════════════════════════════════════════════════

class PackagingRuleResolvePlanTests(PackagingRuleApprovalBase):

    def test_pending_new_rule_is_not_used(self):
        submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )
        with self.assertRaises(PackagingRuleMissingError):
            resolve_plan(self.product.pk, 'none', 'takeout')

    def test_pending_edit_does_not_change_resolution(self):
        rule = _rule(self.product, self.profile_a)
        submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        plan = resolve_plan(self.product.pk, 'none', 'takeout')
        self.assertEqual(plan.packaging_rule.profile_id, self.profile_a.pk)

    def test_rejected_proposal_does_not_affect_resolution(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        reject_packaging_rule_submission(submission.pk, self.owner)
        plan = resolve_plan(self.product.pk, 'none', 'takeout')
        self.assertEqual(plan.packaging_rule.profile_id, self.profile_a.pk)

    def test_approved_edit_is_used_by_next_order(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        approve_packaging_rule_submission(submission.pk, self.owner)
        plan = resolve_plan(self.product.pk, 'none', 'takeout')
        self.assertEqual(plan.packaging_rule.profile_id, self.profile_b.pk)

    def test_missing_rule_still_raises(self):
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )
        with self.assertRaises(PackagingRuleMissingError):
            resolve_plan(self.product.pk, 'none', 'takeout')

    def test_unique_combination_constraint_still_effective(self):
        _rule(self.product, self.profile_a)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ProductPackagingRule.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile_b, no_packaging=False,
                )

    def test_approval_of_new_rule_colliding_with_active_rule_refused(self):
        _rule(self.product, self.profile_a)
        submission = PackagingRuleSubmission.objects.create(
            product=self.product, size='none', order_type='takeout',
            profile=self.profile_b, no_packaging=False,
            status=PackagingRuleSubmission.STATUS_PENDING,
            submitted_by=self.cashier,
        )
        with self.assertRaises(PackagingConfigError):
            approve_packaging_rule_submission(submission.pk, self.owner)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(
            ProductPackagingRule.objects.get(product=self.product).profile,
            self.profile_a,
        )


# ═════════════════════════════════════════════════════════════════════════════
# Locking order
# ═════════════════════════════════════════════════════════════════════════════

class PackagingRuleSubmissionLockOrderTests(TestCase):

    def _source(self, func):
        import inspect
        return inspect.getsource(func)

    def test_approve_locks_product_before_profile_and_rule(self):
        source = self._source(approve_packaging_rule_submission)
        product_pos = source.index('Product.objects.select_for_update()')
        profile_pos = source.index('PackagingProfile.objects.select_for_update()')
        rule_pos = source.index('ProductPackagingRule.objects.select_for_update()')
        self.assertLess(product_pos, profile_pos)
        self.assertLess(product_pos, rule_pos)

    def test_submit_locks_product_before_profile(self):
        source = self._source(submit_packaging_rule)
        product_pos = source.index('Product.objects.select_for_update()')
        profile_pos = source.index('PackagingProfile.objects.select_for_update()')
        self.assertLess(product_pos, profile_pos)

    def test_submit_does_not_select_for_update_a_rule_for_create(self):
        # A brand-new submission never writes the active rule table.
        source = self._source(submit_packaging_rule)
        self.assertNotIn('ProductPackagingRule.objects.create', source)
        self.assertNotIn('ProductPackagingRule.objects.update', source)


# ═════════════════════════════════════════════════════════════════════════════
# Edit & Approve
# ═════════════════════════════════════════════════════════════════════════════

class EditAndApproveTests(PackagingRuleApprovalBase):
    """The Owner can correct a pending proposal while approving it."""

    def _url(self, submission):
        return reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )

    def _new_submission(self):
        return submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
        )

    def test_approve_unchanged_records_final_values(self):
        submission = self._new_submission()
        approve_packaging_rule_submission(submission.pk, self.owner)
        submission.refresh_from_db()
        self.assertEqual(submission.final_product, self.product)
        self.assertEqual(submission.final_size, 'none')
        self.assertEqual(submission.final_order_type, 'takeout')
        self.assertEqual(submission.final_profile, self.profile_a)
        self.assertFalse(submission.final_no_packaging)

    def test_edit_and_approve_new_submission(self):
        # The proposed size and order type are locked, so the Owner corrects
        # the profile only; a posted size change is ignored.
        submission = self._new_submission()
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._url(submission),
            _payload(self.product, self.profile_b, size='small'),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.reviewed_by, self.owner)
        self.assertIsNotNone(submission.reviewed_at)

        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertEqual(rule.size, 'none')
        self.assertEqual(rule.order_type, 'takeout')
        self.assertEqual(rule.profile, self.profile_b)
        self.assertEqual(rule.confirmed_by, self.owner)

        # The Cashier's original proposal is unchanged.
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.profile, self.profile_a)

        # The values actually applied are recorded separately.
        self.assertEqual(submission.final_size, 'none')
        self.assertEqual(submission.final_profile, self.profile_b)

    def test_edit_and_approve_existing_rule_change(self):
        rule = _rule(self.product, self.profile_b)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_a.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._url(submission),
            _payload(self.product, self.profile_b, size='small'),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        # The rule keeps its combination; the posted size is ignored.
        self.assertEqual(rule.size, 'none')
        self.assertEqual(rule.profile, self.profile_b)
        self.assertEqual(rule.updated_by, self.owner)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )
        # Original proposal kept for audit.
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.profile, self.profile_a)

    def test_edit_and_approve_can_switch_to_no_packaging(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        approve_packaging_rule_submission(
            submission.pk, self.owner,
            final={
                'product_id': self.product.pk, 'size': 'none',
                'order_type': 'takeout', 'profile_id': None,
                'no_packaging': True,
            },
        )
        rule.refresh_from_db()
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)
        submission.refresh_from_db()
        self.assertTrue(submission.final_no_packaging)

    def test_failed_validation_leaves_rule_unchanged_and_pending(self):
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        draft = _pending_profile()
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._url(submission),
            _payload(self.product, draft),
        )
        self.assertEqual(response.status_code, 200)
        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(submission.final_size)
        self.assertIsNone(submission.final_profile_id)
        self.assertEqual(rule.profile, self.profile_a)

    def test_product_change_on_existing_rule_ignored(self):
        # The product is locked in Edit & Approve: a crafted change is ignored
        # and the proposal is approved for the proposed product.
        other_product = _product()
        rule = _rule(self.product, self.profile_a)
        submission = submit_packaging_rule(
            product_id=self.product.pk, size='none', order_type='takeout',
            profile_id=self.profile_b.pk, submitted_by=self.cashier,
            existing_rule_id=rule.pk,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._url(submission),
            _payload(other_product, self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(rule.product_id, self.product.pk)
        self.assertEqual(submission.final_product_id, self.product.pk)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=other_product).exists()
        )

    def test_cashier_cannot_edit_and_approve(self):
        submission = self._new_submission()
        establish_otp_proof(self.client, self.cashier)
        get_response = self.client.get(self._url(submission))
        self.assertEqual(get_response.status_code, 302)
        post_response = self.client.post(
            self._url(submission), _payload(self.product, self.profile_b),
        )
        self.assertEqual(post_response.status_code, 302)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )
        with self.assertRaises(PackagingConfigError):
            approve_packaging_rule_submission(
                submission.pk, self.cashier,
                final={'profile_id': self.profile_b.pk, 'no_packaging': False},
            )

    def test_repeated_edit_and_approve_refused(self):
        submission = self._new_submission()
        approve_packaging_rule_submission(submission.pk, self.owner)
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(self._url(submission))
        self.assertEqual(response.status_code, 302)
        response = self.client.post(
            self._url(submission), _payload(self.product, self.profile_b),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(), 1,
        )
        self.assertEqual(
            ProductPackagingRule.objects.get(product=self.product).profile,
            self.profile_a,
        )

    def test_list_offers_only_review_and_no_reject(self):
        submission = self._new_submission()
        establish_otp_proof(self.client, self.owner)
        body = self.client.get(
            reverse('inventory:packaging_rule_list')
        ).content.decode()
        self.assertIn('>Review</a>', body)
        self.assertIn(self._url(submission), body)
        self.assertNotIn('Edit &amp; Approve', body)
        self.assertNotIn('>Approve</button>', body)
        self.assertNotIn('>Reject<', body)

    def test_direct_approve_url_is_gone(self):
        submission = self._new_submission()
        review_url = self._url(submission)
        approve_url = review_url.replace('edit-approve', 'approve')
        establish_otp_proof(self.client, self.owner)
        self.assertEqual(self.client.get(approve_url).status_code, 404)
        self.assertEqual(
            self.client.post(approve_url, {'profile_id': self.profile_a.pk}).status_code,
            404,
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_review_form_has_no_review_note_and_opens_existing_form(self):
        submission = self._new_submission()
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(self._url(submission))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn('review_note', body)
        self.assertNotIn('Review note', body)
        self.assertIn('name="profile_id"', body)
        self.assertIn('name="use_packaging_profile"', body)
        self.assertIn('Save and Approve', body)

    def test_review_save_and_approve_without_changes(self):
        submission = self._new_submission()
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._url(submission),
            _payload(self.product, self.profile_a),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.reviewed_by, self.owner)
        self.assertIsNotNone(submission.reviewed_at)
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.order_type, 'takeout')
        self.assertEqual(submission.final_profile, self.profile_a)
        self.assertEqual(submission.final_size, 'none')
        self.assertEqual(submission.final_order_type, 'takeout')
        self.assertEqual(rule.profile, self.profile_a)
        self.assertEqual(rule.size, 'none')
        self.assertEqual(rule.order_type, 'takeout')

    def test_audit_records_correction(self):
        submission = self._new_submission()
        approve_packaging_rule_submission(
            submission.pk, self.owner,
            final={'profile_id': self.profile_b.pk, 'no_packaging': False},
        )
        row = AuditLog.objects.filter(
            action='inventory.packaging_rule_submission_approve',
            user=self.owner,
        ).first()
        self.assertIsNotNone(row)
        self.assertIn('corrected', row.detail)


# ═════════════════════════════════════════════════════════════════════════════
# Model constraints
# ═════════════════════════════════════════════════════════════════════════════

class PackagingRuleSubmissionModelTests(TestCase):

    def setUp(self):
        self.product = _product()
        self.packaging_item = _packaging_item()
        self.profile = _approved_profile(self.packaging_item)

    def test_reviewed_status_requires_reviewed_at(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PackagingRuleSubmission.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile, no_packaging=False,
                    status=PackagingRuleSubmission.STATUS_REJECTED,
                )

    def test_profile_and_no_packaging_rejected_together(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PackagingRuleSubmission.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile, no_packaging=True,
                )

    def test_invalid_status_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PackagingRuleSubmission.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile, no_packaging=False,
                    status='draft',
                    reviewed_at=timezone.now(),
                )

    def test_two_pending_per_rule_rejected_by_db(self):
        rule = _rule(self.product, self.profile)
        PackagingRuleSubmission.objects.create(
            product=self.product, size='none', order_type='takeout',
            profile=self.profile, no_packaging=False, target_rule=rule,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PackagingRuleSubmission.objects.create(
                    product=self.product, size='none', order_type='takeout',
                    profile=self.profile, no_packaging=False, target_rule=rule,
                )

    def test_is_edit_property(self):
        rule = _rule(self.product, self.profile)
        new_proposal = PackagingRuleSubmission.objects.create(
            product=self.product, size='small', order_type='takeout',
            profile=self.profile, no_packaging=False,
        )
        edit_proposal = PackagingRuleSubmission.objects.create(
            product=self.product, size='none', order_type='takeout',
            profile=self.profile, no_packaging=False, target_rule=rule,
        )
        self.assertFalse(new_proposal.is_edit)
        self.assertTrue(edit_proposal.is_edit)
