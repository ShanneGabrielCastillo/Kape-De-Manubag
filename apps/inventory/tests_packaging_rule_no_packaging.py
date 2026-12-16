"""No Packaging Required — form-behavior and server-side validation tests.

Covers the "No packaging required" checkbox in both packaging-rule forms:

  Add/Edit Packaging Rule  (packaging_rule_form.html)
  Owner/Admin Edit & Approve (packaging_rule_edit_approve.html)

Checks:
  1. The profile group id attribute is rendered on both forms.
  2. The no_packaging checkbox id is rendered on both forms.
  3. Profile required when No Packaging Required is unchecked.
  4. Profile cleared/ignored when No Packaging Required is checked.
  5. Crafted POST with both values is rejected.
  6. Crafted POST with neither value is rejected.
  7. Owner can save a rule with no_packaging=True (no profile).
  8. Cashier can submit a proposal with no_packaging=True.
  9. Edit & Approve page renders with no_packaging and profile-group IDs.
 10. Edit & Approve form accepts no_packaging without a profile.
 11. Edit & Approve form rejects both values together.
 12. Edit & Approve form rejects neither value.
 13. Edit form renders both IDs.

All fixtures are synthetic; no migrations are required.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.inventory.models import (
    PackagingProfile,
    PackagingRuleSubmission,
    ProductPackagingRule,
)
from apps.inventory.services import submit_packaging_rule
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'no-pack-test-pass'
_ctr = 0


def _uid():
    global _ctr
    _ctr += 1
    return str(_ctr)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'nopk_{role}_{_uid()}', password=_PASSWORD, role=role,
    )


def _category(drink=False):
    return Category.objects.create(
        name=f'NpkCat_{_uid()}',
        slug=f'npkcat-{_uid()}',
        category_type=Category.DRINK if drink else Category.FOOD,
    )


def _product():
    return Product.objects.create(
        category=_category(),
        name=f'NpkProd_{_uid()}',
        price=Decimal('50.00'),
        has_sizes=False,
        stock_quantity=0,
    )


def _profile():
    return PackagingProfile.objects.create(
        name=f'NpkProfile_{_uid()}',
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


def _no_pack_rule(product, size='none', order_type='dine_in'):
    """Create an active rule with no_packaging=True (no profile)."""
    return ProductPackagingRule.objects.create(
        product=product, size=size, order_type=order_type,
        profile=None, no_packaging=True,
        confirmed_at=timezone.now(), updated_at=timezone.now(),
    )


# ── Base class with shared fixtures ──────────────────────────────────────────

class NoPackagingBase(TestCase):

    def setUp(self):
        self.cashier = _user('cashier')
        self.owner   = _user('admin')
        self.product = _product()
        self.profile = _profile()

    def _create_url(self):
        return reverse('inventory:packaging_rule_create')

    def _edit_url(self, rule):
        return reverse('inventory:packaging_rule_edit', args=[rule.pk])

    def _edit_approve_url(self, submission):
        return reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )

    def _base_payload(self, *, no_packaging=False, profile_id=''):
        return {
            'product_id':   self.product.pk,
            'size':         'none',
            'order_type':   'dine_in',
            'no_packaging': 'on' if no_packaging else '',
            'profile_id':   profile_id,
        }


# ── Rendered HTML structure ───────────────────────────────────────────────────

class AddFormStructureTests(NoPackagingBase):
    """The Add form renders the IDs the script depends on."""

    def _body(self):
        self.client.force_login(self.cashier)
        return self.client.get(self._create_url()).content.decode()

    def test_no_packaging_checkbox_has_correct_id(self):
        self.assertIn('id="id_no_packaging"', self._body())

    def test_profile_group_has_correct_id(self):
        self.assertIn('id="packaging-rule-profile-group"', self._body())

    def test_no_packaging_script_is_included(self):
        self.assertIn('packaging-rule-no-packaging.js', self._body())


class EditFormStructureTests(NoPackagingBase):
    """The Edit form renders the same IDs."""

    def _body(self):
        rule = _rule(self.product, self.profile)
        self.client.force_login(self.cashier)
        return self.client.get(self._edit_url(rule)).content.decode()

    def test_no_packaging_checkbox_has_correct_id(self):
        self.assertIn('id="id_no_packaging"', self._body())

    def test_profile_group_has_correct_id(self):
        self.assertIn('id="packaging-rule-profile-group"', self._body())

    def test_no_packaging_script_is_included(self):
        self.assertIn('packaging-rule-no-packaging.js', self._body())


class EditApproveFormStructureTests(NoPackagingBase):
    """The Edit & Approve form renders the same IDs."""

    def _submission(self):
        return submit_packaging_rule(
            product_id=self.product.pk,
            size='none',
            order_type='takeout',
            profile_id=self.profile.pk,
            submitted_by=self.cashier,
        )

    def _body(self):
        submission = self._submission()
        self.client.force_login(self.owner)
        return self.client.get(
            self._edit_approve_url(submission)
        ).content.decode()

    def test_no_packaging_checkbox_has_correct_id(self):
        self.assertIn('id="id_no_packaging"', self._body())

    def test_profile_group_has_correct_id(self):
        self.assertIn('id="packaging-rule-profile-group"', self._body())

    def test_no_packaging_script_is_included(self):
        self.assertIn('packaging-rule-no-packaging.js', self._body())


# ── Validation: profile required when no_packaging is unchecked ───────────────

class ProfileRequiredTests(NoPackagingBase):
    """Profile is mandatory when no_packaging is unchecked."""

    def test_add_form_rejects_neither_value(self):
        """POST with no_packaging=False and no profile → form error."""
        self.client.force_login(self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(no_packaging=False, profile_id=''),
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        # The validation error must mention the missing choice.
        self.assertIn(
            'Either select an approved profile or check',
            str(form.errors),
        )
        # Nothing was written.
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_edit_form_rejects_neither_value(self):
        rule = _rule(self.product, self.profile)
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': '',
                'profile_id':   '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Either select an approved profile or check', str(form.errors))
        rule.refresh_from_db()
        # Active rule is unchanged.
        self.assertEqual(rule.profile, self.profile)
        self.assertFalse(rule.no_packaging)


# ── Validation: profile ignored/cleared when no_packaging is checked ──────────

class NoPackagingCheckedTests(NoPackagingBase):
    """When no_packaging=True the form accepts no profile and writes the flag."""

    def test_owner_can_create_rule_with_no_packaging(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            self._create_url(),
            self._base_payload(no_packaging=True, profile_id=''),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='dine_in',
        )
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_cashier_can_submit_proposal_with_no_packaging(self):
        self.client.force_login(self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(no_packaging=True, profile_id=''),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(product=self.product)
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_owner_can_edit_rule_to_no_packaging(self):
        rule = _rule(self.product, self.profile)
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': 'on',
                'profile_id':   '',
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule.refresh_from_db()
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_cashier_can_submit_edit_proposal_with_no_packaging(self):
        rule = _rule(self.product, self.profile)
        self.client.force_login(self.cashier)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': 'on',
                'profile_id':   '',
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(target_rule=rule)
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        # The active rule is unchanged until the Owner approves.
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile)
        self.assertFalse(rule.no_packaging)


# ── Crafted POST: both values set simultaneously ──────────────────────────────

class BothValuesRejectedTests(NoPackagingBase):
    """A crafted POST with both no_packaging and profile_id is rejected."""

    def test_add_form_rejects_both_values(self):
        self.client.force_login(self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(no_packaging=True, profile_id=self.profile.pk),
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Cannot set both a profile and', str(form.errors))
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_edit_form_rejects_both_values(self):
        rule = _rule(self.product, self.profile)
        other_profile = _profile()
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': 'on',
                'profile_id':   other_profile.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Cannot set both a profile and', str(form.errors))
        # Active rule is unchanged.
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile)
        self.assertFalse(rule.no_packaging)


# ── Edit & Approve: no_packaging behavior ─────────────────────────────────────

class EditApproveNoPackagingTests(NoPackagingBase):
    """The Owner/Admin Edit & Approve form enforces the same XOR rule."""

    def _make_submission(self, size='none', order_type='takeout'):
        return submit_packaging_rule(
            product_id=self.product.pk,
            size=size,
            order_type=order_type,
            profile_id=self.profile.pk,
            submitted_by=self.cashier,
        )

    def test_approve_with_no_packaging_true(self):
        submission = self._make_submission()
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': 'on',
                'profile_id':   '',
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertTrue(submission.final_no_packaging)
        self.assertIsNone(submission.final_profile_id)
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='takeout',
        )
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_edit_approve_rejects_both_values(self):
        submission = self._make_submission()
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': 'on',
                'profile_id':   self.profile.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Cannot set both a profile and', str(form.errors))
        # Submission stays pending.
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_edit_approve_rejects_neither_value(self):
        submission = self._make_submission()
        self.client.force_login(self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':   self.product.pk,
                'size':         'none',
                'order_type':   'takeout',
                'no_packaging': '',
                'profile_id':   '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Either select an approved profile or check', str(form.errors))
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
