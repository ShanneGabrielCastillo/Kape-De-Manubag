"""Packaging rule Edit mode: the saved combination is locked.

A rule is identified by its product, size and order type.  Once the rule
exists these three fields are read-only, on the normal Edit form and on the
Owner/Admin Edit & Approve page.  Only the Packaging Profile and the
"Use packaging profile" toggle stay editable.

The lock is enforced on the server: the form cleans these fields from the
saved row and ignores whatever the POST body contains, so a hand-made request
cannot move a rule to another combination.

All fixtures are synthetic.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import (
    PackagingProfile,
    PackagingRuleSubmission,
    ProductPackagingRule,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-edit-lock-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'lock_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _product(name=None):
    return Product.objects.create(
        category=Category.objects.create(
            name=f'LockCat_{_uid()}',
            slug=f'lockcat-{_uid()}',
            category_type=Category.FOOD,
        ),
        name=name or f'LockProd_{_uid()}',
        price=Decimal('50.00'),
        has_sizes=False,
        stock_quantity=0,
    )


def _profile():
    return PackagingProfile.objects.create(
        name=f'LockProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=1,
        approved_at=timezone.now(),
        approval_note='Synthetic',
    )


def _rule(product, profile, size='none', order_type='takeout'):
    return ProductPackagingRule.objects.create(
        product=product, size=size, order_type=order_type,
        profile=profile, no_packaging=False,
        confirmed_at=timezone.now(), updated_at=timezone.now(),
    )


class EditLockBase(TestCase):

    def setUp(self):
        self.cashier = _user('cashier')
        self.owner = _user('admin')
        self.product = _product()
        self.other_product = _product()
        self.profile = _profile()
        self.other_profile = _profile()
        self.rule = _rule(self.product, self.profile)
        self.url = reverse('inventory:packaging_rule_edit', args=[self.rule.pk])

    def _crafted_payload(self, **overrides):
        """A hand-made POST that tries to move the rule elsewhere."""
        payload = {
            'product_id':           self.other_product.pk,
            'size':                 'large',
            'order_type':           'dine_in',
            'use_packaging_profile': 'on',
            'profile_id':           self.other_profile.pk,
        }
        payload.update(overrides)
        return payload


class EditFormRenderingTests(EditLockBase):
    """1. Product, size and order type are not editable on the Edit form."""

    def test_product_size_and_order_type_are_read_only_text(self):
        establish_otp_proof(self.client, self.owner)
        body = self.client.get(self.url).content.decode()

        # The saved values are shown.
        self.assertIn(self.product.name, body)
        self.assertIn('Regular', body)
        self.assertIn('Takeout', body)

        # No editable control carries these fields.
        self.assertNotIn('name="size"', body)
        self.assertNotIn('name="order_type"', body)
        self.assertNotIn('id="id_size"', body)
        self.assertNotIn('id="id_order_type"', body)
        self.assertNotIn('data-searchable-select="product"', body)
        # No note explains the lock, and none tells the user to add a rule.
        self.assertNotIn('cannot be changed', body)
        self.assertNotIn('add a new rule', body)

    def test_editable_fields_are_still_dropdowns_and_checkbox(self):
        establish_otp_proof(self.client, self.owner)
        body = self.client.get(self.url).content.decode()

        self.assertIn('name="profile_id"', body)
        self.assertIn('name="use_packaging_profile"', body)

    def test_cashier_sees_the_same_read_only_form(self):
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(self.url).content.decode()

        self.assertNotIn('name="size"', body)
        self.assertNotIn('name="order_type"', body)


class CraftedEditPostTests(EditLockBase):
    """2. A crafted POST cannot change product, size or order type."""

    def test_owner_crafted_post_keeps_the_saved_combination(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self.url, self._crafted_payload())
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        self.rule.refresh_from_db()
        self.assertEqual(self.rule.product_id, self.product.pk)
        self.assertEqual(self.rule.size, 'none')
        self.assertEqual(self.rule.order_type, 'takeout')

    def test_cashier_crafted_post_proposes_the_saved_combination(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(self.url, self._crafted_payload())
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission = PackagingRuleSubmission.objects.get(target_rule=self.rule)
        self.assertEqual(submission.product_id, self.product.pk)
        self.assertEqual(submission.size, 'none')
        self.assertEqual(submission.order_type, 'takeout')
        self.assertEqual(
            submission.status, PackagingRuleSubmission.STATUS_PENDING,
        )
        # The active rule did not change.
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.profile, self.profile)

    def test_form_ignores_a_missing_combination(self):
        # A POST without the three fields at all still keeps the saved values.
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self.url, {
            'use_packaging_profile': 'on',
            'profile_id':   self.other_profile.pk,
        })
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        self.rule.refresh_from_db()
        self.assertEqual(
            (self.rule.product_id, self.rule.size, self.rule.order_type),
            (self.product.pk, 'none', 'takeout'),
        )


class EditableFieldsTests(EditLockBase):
    """3 and 4. The profile and the "No packaging" flag still change."""

    def test_profile_can_still_be_changed(self):
        establish_otp_proof(self.client, self.owner)
        self.client.post(self.url, self._crafted_payload())
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.profile, self.other_profile)

    def test_no_packaging_can_still_be_changed(self):
        establish_otp_proof(self.client, self.owner)
        self.client.post(self.url, {
            'size': 'none',
            'order_type': 'takeout',
            'use_packaging_profile': '',
            'profile_id': '',
        })
        self.rule.refresh_from_db()
        self.assertTrue(self.rule.no_packaging)
        self.assertIsNone(self.rule.profile_id)

    def test_cashier_profile_correction_is_proposed(self):
        establish_otp_proof(self.client, self.cashier)
        self.client.post(self.url, self._crafted_payload())
        submission = PackagingRuleSubmission.objects.get(target_rule=self.rule)
        self.assertEqual(submission.profile, self.other_profile)


class EditAndApproveLockTests(EditLockBase):
    """5. The Owner/Admin Edit & Approve form locks the same three fields."""

    def _submission(self, target_rule=None, size='small', order_type='dine_in'):
        from apps.inventory.services import submit_packaging_rule
        return submit_packaging_rule(
            product_id=self.product.pk,
            size=size,
            order_type=order_type,
            profile_id=self.profile.pk,
            submitted_by=self.cashier,
            existing_rule_id=target_rule.pk if target_rule else None,
        )

    def test_new_proposal_page_shows_the_combination_as_text(self):
        submission = self._submission()
        establish_otp_proof(self.client, self.owner)
        url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        body = self.client.get(url).content.decode()

        self.assertIn(self.product.name, body)
        self.assertIn('Small', body)
        self.assertIn('Dine-in', body)
        self.assertNotIn('name="size"', body)
        self.assertNotIn('name="order_type"', body)
        self.assertNotIn('id="id_product_select"', body)
        self.assertIn('name="profile_id"', body)
        self.assertIn('name="use_packaging_profile"', body)
        # No note explains the lock on this page either.
        self.assertNotIn('cannot be changed', body)
        # The Review Note field is gone.
        self.assertNotIn('review_note', body)
        self.assertNotIn('Review note', body)

    def test_new_proposal_approves_the_proposed_combination(self):
        submission = self._submission()
        establish_otp_proof(self.client, self.owner)
        url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        response = self.client.post(url, {
            'product_id':           self.other_product.pk,
            'size':                 'large',
            'order_type':           'takeout',
            'use_packaging_profile': 'on',
            'profile_id':           self.other_profile.pk,
        })
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertEqual(submission.final_product_id, self.product.pk)
        self.assertEqual(submission.final_size, 'small')
        self.assertEqual(submission.final_order_type, 'dine_in')
        # The Owner's correction was applied.
        self.assertEqual(submission.final_profile, self.other_profile)
        self.assertEqual(submission.review_note, '')

        rule = ProductPackagingRule.objects.get(
            product=self.product, size='small', order_type='dine_in',
        )
        self.assertEqual(rule.profile, self.other_profile)
        self.assertEqual(rule.confirmed_by, self.owner)

    def test_rule_proposal_approves_the_proposed_combination(self):
        rule = _rule(self.product, self.profile, size='medium', order_type='takeout')
        submission = self._submission(
            target_rule=rule, size='medium', order_type='takeout',
        )
        establish_otp_proof(self.client, self.owner)
        url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        response = self.client.post(url, {
            'product_id':           self.other_product.pk,
            'size':                 'hot',
            'order_type':           'dine_in',
            'use_packaging_profile': 'on',
            'profile_id':           self.other_profile.pk,
        })
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))

        rule.refresh_from_db()
        self.assertEqual(rule.size, 'medium')
        self.assertEqual(rule.order_type, 'takeout')
        self.assertEqual(rule.product_id, self.product.pk)
        self.assertEqual(rule.profile, self.other_profile)

    def test_proposal_keeps_its_own_values_for_audit(self):
        submission = self._submission(size='small', order_type='dine_in')
        establish_otp_proof(self.client, self.owner)
        url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        self.client.post(url, {
            'use_packaging_profile': '',
            'profile_id':   '',
        })
        submission.refresh_from_db()
        # The Cashier's proposal is untouched; only final_* records the change.
        self.assertEqual(submission.size, 'small')
        self.assertEqual(submission.order_type, 'dine_in')
        self.assertEqual(submission.profile, self.profile)
        self.assertFalse(submission.no_packaging)
        self.assertTrue(submission.final_no_packaging)
        self.assertIsNone(submission.final_profile_id)

    def test_approve_as_submitted_still_works(self):
        submission = self._submission()
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse(
                'inventory:packaging_rule_submission_edit_approve',
                args=[submission.pk],
            ),
            {
                'product_id':           self.product.pk,
                'size':                 'small',
                'order_type':           'dine_in',
                'use_packaging_profile': 'on',
                'profile_id':           self.profile.pk,
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertTrue(
            ProductPackagingRule.objects.filter(
                product=self.product, size='small', order_type='dine_in',
            ).exists()
        )
