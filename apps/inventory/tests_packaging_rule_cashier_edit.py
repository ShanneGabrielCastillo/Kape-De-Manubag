"""Cashier editing of their own pending Packaging Rule proposals.

A Cashier may change only the Packaging Profile and Use Packaging Profile
values of a proposal they personally submitted while it is still pending.
The proposal stays pending, no active rule changes, and the Owner/Admin
Review workflow keeps using the latest proposed values.

All fixtures are synthetic.
"""

import inspect
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.inventory.models import (
    PackagingProfile,
    PackagingRuleSubmission,
    ProductPackagingRule,
)
from apps.inventory.services import (
    PackagingConfigError,
    approve_packaging_rule_submission,
    edit_packaging_rule_submission,
    reject_packaging_rule_submission,
    submit_packaging_rule,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-cashier-edit-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'edit_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _product():
    name = f'EditProd_{_uid()}'
    category = Category.objects.create(name=f'EditCat_{_uid()}', slug=name.lower())
    return Product.objects.create(
        category=category, name=name, price=Decimal('50.00'), stock_quantity=0,
    )


def _profile():
    return PackagingProfile.objects.create(
        name=f'EditProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=1,
        approved_at=timezone.now(),
        approval_note='Synthetic',
    )


def _pending_profile():
    return PackagingProfile.objects.create(
        name=f'EditPending_{_uid()}',
        status=PackagingProfile.STATUS_PENDING,
        revision=1,
    )


def _rule(product, profile, size='none', order_type='takeout'):
    return ProductPackagingRule.objects.create(
        product=product, size=size, order_type=order_type,
        profile=profile, no_packaging=False,
        confirmed_at=timezone.now(),
        updated_at=timezone.now(),
    )


class CashierProposalEditBase(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.other_cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.product = _product()
        self.other_product = _product()
        self.profile_a = _profile()
        self.profile_b = _profile()
        self.draft_profile = _pending_profile()

    def _pending(self, *, profile=None, product=None, size='none',
                 order_type='takeout', submitted_by=None, target_rule=None,
                 no_packaging=False):
        if no_packaging:
            profile = None
        else:
            profile = profile or self.profile_a
        return submit_packaging_rule(
            product_id=(product or self.product).pk,
            size=size,
            order_type=order_type,
            profile_id=profile.pk if profile is not None else None,
            no_packaging=no_packaging,
            submitted_by=submitted_by or self.cashier,
            existing_rule_id=target_rule.pk if target_rule is not None else None,
        )

    def _url(self, submission):
        return reverse(
            'inventory:packaging_rule_submission_edit',
            args=[submission.pk],
        )

    def _payload(self, profile=None, *, no_packaging=False, **overrides):
        payload = {
            'product_id':           self.product.pk,
            'size':                 'none',
            'order_type':           'takeout',
            'use_packaging_profile': '' if no_packaging else 'on',
            'profile_id':           '' if profile is None else profile.pk,
        }
        payload.update(overrides)
        return payload


# ═════════════════════════════════════════════════════════════════════════════
# Successful editing and preserved state
# ═════════════════════════════════════════════════════════════════════════════

class CashierSuccessfullyEditsOwnPendingProposalTests(CashierProposalEditBase):

    def test_cashier_can_edit_own_pending_proposal(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        get_response = self.client.get(self._url(submission))
        self.assertEqual(get_response.status_code, 200)
        body = get_response.content.decode()
        self.assertIn(self.product.name, body)
        self.assertIn('name="profile_id"', body)
        self.assertIn('name="use_packaging_profile"', body)
        self.assertNotIn('name="product_id"', body)
        self.assertNotIn('name="size"', body)
        self.assertNotIn('name="order_type"', body)

        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

    def test_cashier_can_change_packaging_profile_and_same_record_is_updated(self):
        submission = self._pending(profile=self.profile_a)
        submission_pk = submission.pk
        submitted_at = submission.submitted_at
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertEqual(submission.pk, submission_pk)
        self.assertEqual(
            PackagingRuleSubmission.objects.filter(product=self.product).count(),
            1,
        )
        self.assertEqual(submission.profile, self.profile_b)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.submitted_by, self.cashier)
        self.assertEqual(submission.submitted_at, submitted_at)

    def test_cashier_can_change_to_no_packaging_required(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission), self._payload(None, no_packaging=True),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_cashier_can_change_from_no_packaging_to_profile(self):
        submission = self._pending(no_packaging=True)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.profile, self.profile_b)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_product_size_and_order_type_remain_unchanged(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(self._url(submission), self._payload(self.profile_b))

        submission.refresh_from_db()
        self.assertEqual(submission.product_id, self.product.pk)
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.order_type, 'takeout')

    def test_active_rule_and_approval_metadata_remain_unchanged(self):
        rule = _rule(self.product, self.profile_a)
        submission = self._pending(
            profile=self.profile_a, target_rule=rule,
        )
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        rule.refresh_from_db()
        submission.refresh_from_db()
        self.assertEqual(rule.profile, self.profile_a)
        self.assertFalse(rule.no_packaging)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(),
            1,
        )
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertIsNone(submission.final_product_id)
        self.assertEqual(submission.final_size, '')
        self.assertEqual(submission.final_order_type, '')
        self.assertIsNone(submission.final_profile_id)
        self.assertIsNone(submission.final_no_packaging)
        self.assertIsNone(submission.reviewed_by_id)
        self.assertIsNone(submission.reviewed_at)
        self.assertEqual(submission.review_note, '')

    def test_editing_a_new_proposal_does_not_create_an_active_rule(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(self._url(submission), self._payload(self.profile_b))

        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_owner_review_shows_latest_cashier_edited_values(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(self._url(submission), self._payload(self.profile_b))

        establish_otp_proof(self.client, self.owner)
        review_url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        get_response = self.client.get(review_url)
        self.assertEqual(get_response.status_code, 200)
        body = get_response.content.decode()
        self.assertIn(f'value="{self.profile_b.pk}" selected', body)
        self.assertNotIn(f'value="{self.profile_a.pk}" selected', body)

        post_response = self.client.post(
            review_url, self._payload(self.profile_b),
        )
        self.assertRedirects(
            post_response, reverse('inventory:packaging_rule_list'),
        )
        submission.refresh_from_db()
        rule = ProductPackagingRule.objects.get(product=self.product)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.final_profile, self.profile_b)
        self.assertEqual(rule.profile, self.profile_b)
        self.assertEqual(rule.confirmed_by, self.owner)


# ═════════════════════════════════════════════════════════════════════════════
# Authorization
# ═════════════════════════════════════════════════════════════════════════════

class CashierEditAuthorizationTests(CashierProposalEditBase):

    def test_cashier_cannot_edit_another_cashiers_proposal(self):
        submission = self._pending(
            profile=self.profile_a, submitted_by=self.other_cashier,
        )
        establish_otp_proof(self.client, self.cashier)

        self.assertEqual(self.client.get(self._url(submission)).status_code, 404)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 404)

        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_cashier_cannot_edit_owner_submitted_proposal(self):
        submission = self._pending(
            profile=self.profile_a, submitted_by=self.owner,
        )
        establish_otp_proof(self.client, self.cashier)

        self.assertEqual(self.client.get(self._url(submission)).status_code, 404)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 404)
        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)

    def test_owner_cannot_use_cashier_edit_endpoint(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.owner)

        self.assertEqual(self.client.get(self._url(submission)).status_code, 403)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 403)
        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)

    def test_cashier_cannot_edit_approved_proposal(self):
        submission = self._pending(profile=self.profile_a)
        approve_packaging_rule_submission(submission.pk, self.owner)
        establish_otp_proof(self.client, self.cashier)

        self.assertEqual(self.client.get(self._url(submission)).status_code, 404)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 404)

        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(
            ProductPackagingRule.objects.get(product=self.product).profile,
            self.profile_a,
        )

    def test_cashier_cannot_edit_rejected_proposal(self):
        submission = self._pending(profile=self.profile_a)
        reject_packaging_rule_submission(submission.pk, self.owner)
        establish_otp_proof(self.client, self.cashier)

        self.assertEqual(self.client.get(self._url(submission)).status_code, 404)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 404)

        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_REJECTED)
        self.assertEqual(submission.profile, self.profile_a)

    def test_anonymous_user_cannot_edit_proposal(self):
        submission = self._pending(profile=self.profile_a)
        self.client.logout()

        get_response = self.client.get(self._url(submission))
        self.assertEqual(get_response.status_code, 302)
        self.assertIn('/login/', get_response['Location'])
        post_response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(post_response.status_code, 302)
        self.assertIn('/login/', post_response['Location'])

        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)


# ═════════════════════════════════════════════════════════════════════════════
# Validation, security, locking and audit
# ═════════════════════════════════════════════════════════════════════════════

class CashierEditValidationAndSecurityTests(CashierProposalEditBase):

    def test_crafted_post_cannot_change_product_size_or_order_type(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission),
            self._payload(
                self.profile_b,
                product_id=self.other_product.pk,
                size='large',
                order_type='dine_in',
            ),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertEqual(submission.product_id, self.product.pk)
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.order_type, 'takeout')
        self.assertEqual(submission.profile, self.profile_b)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.other_product).exists()
        )

    def test_unapproved_profile_is_rejected(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            self._url(submission), self._payload(self.draft_profile),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'is not approved')
        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_use_packaging_profile_mapping_is_enforced(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        # ON without a profile is rejected; the pending proposal is unchanged.
        missing_profile = self.client.post(
            self._url(submission), self._payload(None, no_packaging=False),
        )
        self.assertEqual(missing_profile.status_code, 200)
        self.assertContains(
            missing_profile,
            'Select an approved packaging profile',
        )
        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)
        self.assertFalse(submission.no_packaging)

        # OFF ignores a stale posted profile and saves no packaging.
        off_response = self.client.post(
            self._url(submission),
            self._payload(self.profile_b, no_packaging=True),
        )
        self.assertRedirects(
            off_response, reverse('inventory:packaging_rule_list'),
        )
        submission.refresh_from_db()
        self.assertIsNone(submission.profile_id)
        self.assertTrue(submission.no_packaging)

    def test_stale_cashier_save_cannot_overwrite_approved_proposal(self):
        submission = self._pending(profile=self.profile_a)
        approve_packaging_rule_submission(submission.pk, self.owner)
        rule = ProductPackagingRule.objects.get(product=self.product)

        with self.assertRaises(PackagingConfigError):
            edit_packaging_rule_submission(
                submission.pk,
                self.cashier,
                profile_id=self.profile_b.pk,
                no_packaging=False,
            )

        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(submission.final_profile, self.profile_a)
        self.assertEqual(rule.profile, self.profile_a)

        # An HTTP save after approval is also refused before any write.
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._url(submission), self._payload(self.profile_b),
        )
        self.assertEqual(response.status_code, 404)
        submission.refresh_from_db()
        rule.refresh_from_db()
        self.assertEqual(submission.profile, self.profile_a)
        self.assertEqual(rule.profile, self.profile_a)

    def test_edit_locks_product_and_submission_in_safe_order(self):
        source = inspect.getsource(edit_packaging_rule_submission)
        product_pos = source.index('Product.objects.select_for_update()')
        submission_pos = source.index(
            'PackagingRuleSubmission.objects.select_for_update()'
        )
        profile_pos = source.index('PackagingProfile.objects.select_for_update()')
        self.assertLess(product_pos, submission_pos)
        self.assertLess(product_pos, profile_pos)
        self.assertNotIn('ProductPackagingRule.objects.create', source)
        self.assertNotIn('ProductPackagingRule.objects.update', source)

    def test_edit_records_audit_history_with_previous_and_latest_values(self):
        submission = self._pending(profile=self.profile_a)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(self._url(submission), self._payload(self.profile_b))

        row = AuditLog.objects.filter(
            action='inventory.packaging_rule_submission_edit',
            user=self.cashier,
            object_id=str(submission.pk),
        ).first()
        self.assertIsNotNone(row)
        self.assertIn(self.profile_a.name, row.detail)
        self.assertIn(self.profile_b.name, row.detail)
        self.assertIn('Previous:', row.detail)
        self.assertIn('Latest:', row.detail)
        self.assertIn('no_packaging=False', row.detail)
        self.assertIsNotNone(row.created_at)


# ═════════════════════════════════════════════════════════════════════════════
# List UI
# ═════════════════════════════════════════════════════════════════════════════

class CashierEditListUITests(CashierProposalEditBase):

    def test_cashier_list_shows_only_own_pending_proposals_with_edit(self):
        own_pending = self._pending(profile=self.profile_a)
        other_pending = self._pending(
            profile=self.profile_a,
            product=self.other_product,
            submitted_by=self.other_cashier,
        )
        approved_product = _product()
        own_approved = self._pending(
            profile=self.profile_a, product=approved_product,
        )
        approve_packaging_rule_submission(own_approved.pk, self.owner)

        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_list'))
        body = response.content.decode()

        self.assertEqual(
            [item.pk for item in response.context['submissions']],
            [own_pending.pk],
        )
        self.assertIn(self._url(own_pending), body)
        self.assertNotIn(self._url(other_pending), body)
        self.assertNotIn(self._url(own_approved), body)

        history_response = self.client.get(
            reverse('inventory:packaging_rule_list') + '?proposals=all',
        )
        history = history_response.content.decode()
        self.assertCountEqual(
            [item.pk for item in history_response.context['submissions']],
            [own_pending.pk, own_approved.pk],
        )
        self.assertNotIn(self._url(own_approved), history)
        self.assertNotIn(self._url(other_pending), history)

    def test_owner_list_still_offers_only_review_not_edit_or_approve(self):
        submission = self._pending(profile=self.profile_a)
        review_url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        establish_otp_proof(self.client, self.owner)
        body = self.client.get(
            reverse('inventory:packaging_rule_list'),
        ).content.decode()

        self.assertIn(f'href="{review_url}"', body)
        self.assertIn('>Review</a>', body)
        self.assertNotIn(self._url(submission), body)
        self.assertNotIn('>Approve</button>', body)
        self.assertNotIn('>Reject<', body)
