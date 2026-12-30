"""Use Packaging Profile toggle — form-behavior and validation tests.

Covers the "Use packaging profile" toggle in all four packaging-rule forms:

  Add/Edit Packaging Rule  (packaging_rule_form.html)
  Owner/Admin Edit & Approve (packaging_rule_edit_approve.html)
  Cashier Edit Pending Proposal (packaging_rule_submission_edit.html)

The visible toggle is a form-only field.  OFF maps to no_packaging=True and
ignores/clears any posted profile.  ON maps to no_packaging=False and requires
an approved profile.

All fixtures are synthetic; no migrations are required.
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
from apps.inventory.services import submit_packaging_rule
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'toggle-test-pass'
_ctr = 0


def _uid():
    global _ctr
    _ctr += 1
    return str(_ctr)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'toggle_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _category(drink=False):
    return Category.objects.create(
        name=f'ToggleCat_{_uid()}',
        slug=f'togglecat-{_uid()}',
        category_type=Category.DRINK if drink else Category.FOOD,
    )


def _product():
    return Product.objects.create(
        category=_category(),
        name=f'ToggleProd_{_uid()}',
        price=Decimal('50.00'),
        has_sizes=False,
        stock_quantity=0,
    )


def _profile():
    return PackagingProfile.objects.create(
        name=f'ToggleProfile_{_uid()}',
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


def _tag_around(body, marker, tag):
    start = body.index(marker)
    start = body.rfind(f'<{tag}', 0, start)
    end = body.index('>', start)
    return body[start:end + 1]


def _toggle_tag(body):
    return _tag_around(body, 'id="id_use_packaging_profile"', 'input')


def _profile_group_tag(body):
    return _tag_around(body, 'id="packaging-rule-profile-group"', 'div')


# ── Base class with shared fixtures ──────────────────────────────────────────

class ToggleBase(TestCase):

    def setUp(self):
        self.cashier = _user('cashier')
        self.owner   = _user('admin')
        self.product = _product()
        self.profile = _profile()

    def _create_url(self):
        return reverse('inventory:packaging_rule_create')

    def _edit_url(self, rule):
        return reverse('inventory:packaging_rule_edit', args=[rule.pk])

    def _submission_url(self, submission):
        return reverse(
            'inventory:packaging_rule_submission_edit',
            args=[submission.pk],
        )

    def _edit_approve_url(self, submission):
        return reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )

    def _base_payload(self, *, use_packaging_profile=False, profile_id=''):
        return {
            'product_id':           self.product.pk,
            'size':                 'none',
            'order_type':           'dine_in',
            'use_packaging_profile': 'on' if use_packaging_profile else '',
            'profile_id':           profile_id,
        }

    def _pending(self, *, profile=None, no_packaging=False,
                 order_type='takeout'):
        if no_packaging:
            profile = None
        else:
            profile = profile or self.profile
        return submit_packaging_rule(
            product_id=self.product.pk,
            size='none',
            order_type=order_type,
            profile_id=profile.pk if profile is not None else None,
            no_packaging=no_packaging,
            submitted_by=self.cashier,
        )

    PROFILE_REQUIRED_ERROR = (
        'Select an approved packaging profile for this product, '
        'size, and order type.'
    )

    def _assert_error_response_toggle_state(
        self, response, *, toggle_on, error_field=None, error_text=None,
    ):
        """Assert a failed POST keeps the submitted toggle state."""
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        body = response.content.decode()
        toggle = _toggle_tag(body)
        group = _profile_group_tag(body)
        if error_field is not None:
            self.assertIn(error_field, form.errors)
        if error_text is not None:
            self.assertIn(error_text, str(form.errors))
            self.assertIn(error_text, body)
        if toggle_on:
            self.assertIn('checked', toggle)
            self.assertNotIn('hidden', group)
        else:
            self.assertNotIn('checked', toggle)
            self.assertIn('hidden', group)

    def _assert_off_error_ignores_posted_profile(
        self, response, *, error_field, error_text=None,
    ):
        """Assert an OFF error response ignores a valid posted profile."""
        self._assert_error_response_toggle_state(
            response,
            toggle_on=False,
            error_field=error_field,
        )
        form = response.context['form']
        if error_text is not None:
            self.assertIn(error_text, str(form.errors))
        self.assertNotIn('profile_id', form.errors)
        self.assertNotIn(self.PROFILE_REQUIRED_ERROR, str(form.errors))
        self.assertIsNone(form.cleaned_data.get('profile_id'))
        self.assertTrue(form.cleaned_data.get('no_packaging'))


# ── Rendered HTML structure and initial toggle state ─────────────────────────

class AddFormStructureTests(ToggleBase):
    """The Add form renders the new toggle and starts OFF."""

    def _body(self):
        establish_otp_proof(self.client, self.cashier)
        return self.client.get(self._create_url()).content.decode()

    def test_use_packaging_profile_toggle_has_correct_id_and_name(self):
        body = self._body()
        self.assertIn('id="id_use_packaging_profile"', body)
        self.assertIn('name="use_packaging_profile"', body)
        self.assertNotIn('name="no_packaging"', body)

    def test_profile_group_has_correct_id(self):
        self.assertIn('id="packaging-rule-profile-group"', self._body())

    def test_toggle_script_is_included(self):
        self.assertIn('packaging-rule-no-packaging.js', self._body())

    def test_new_rule_starts_with_toggle_off_and_profile_hidden(self):
        body = self._body()
        self.assertNotIn('checked', _toggle_tag(body))
        self.assertIn('hidden', _profile_group_tag(body))

    def test_label_and_helper_text_explain_profile_choice(self):
        body = self._body()
        self.assertIn('Use packaging profile', body)
        self.assertIn(
            'Turn on to select an approved packaging profile. Leave off if '
            'this product and order type do not require packaging.',
            body,
        )
        self.assertIn(
            'Select an approved packaging profile for this product, size, '
            'and order type.',
            body,
        )


class EditFormStructureTests(ToggleBase):
    """Existing rules render the toggle state that matches their outcome."""

    def _body(self, rule):
        establish_otp_proof(self.client, self.cashier)
        return self.client.get(self._edit_url(rule)).content.decode()

    def test_profile_rule_starts_with_toggle_on(self):
        body = self._body(_rule(self.product, self.profile))
        self.assertIn('checked', _toggle_tag(body))
        self.assertNotIn('hidden', _profile_group_tag(body))

    def test_no_packaging_rule_starts_with_toggle_off(self):
        body = self._body(_no_pack_rule(self.product))
        self.assertNotIn('checked', _toggle_tag(body))
        self.assertIn('hidden', _profile_group_tag(body))


class EditApproveFormStructureTests(ToggleBase):
    """The Owner/Admin review page renders the proposed toggle state."""

    def _body(self, submission):
        establish_otp_proof(self.client, self.owner)
        return self.client.get(
            self._edit_approve_url(submission)
        ).content.decode()

    def test_profile_proposal_starts_with_toggle_on(self):
        body = self._body(self._pending(profile=self.profile))
        self.assertIn('id="id_use_packaging_profile"', body)
        self.assertIn('id="packaging-rule-profile-group"', body)
        self.assertIn('packaging-rule-no-packaging.js', body)
        self.assertIn('checked', _toggle_tag(body))

    def test_no_packaging_proposal_starts_with_toggle_off(self):
        body = self._body(self._pending(no_packaging=True))
        self.assertNotIn('checked', _toggle_tag(body))
        self.assertIn('hidden', _profile_group_tag(body))


class CashierEditFormStructureTests(ToggleBase):
    """The Cashier proposal edit page uses the same toggle behavior."""

    def _body(self, submission):
        establish_otp_proof(self.client, self.cashier)
        return self.client.get(self._submission_url(submission)).content.decode()

    def test_profile_proposal_starts_with_toggle_on(self):
        body = self._body(self._pending(profile=self.profile))
        self.assertIn('id="id_use_packaging_profile"', body)
        self.assertIn('id="packaging-rule-profile-group"', body)
        self.assertIn('packaging-rule-no-packaging.js', body)
        self.assertIn('checked', _toggle_tag(body))

    def test_no_packaging_proposal_starts_with_toggle_off(self):
        body = self._body(self._pending(no_packaging=True))
        self.assertNotIn('checked', _toggle_tag(body))
        self.assertIn('hidden', _profile_group_tag(body))


# ── ON requires a profile ─────────────────────────────────────────────────────

class ProfileRequiredWhenOnTests(ToggleBase):
    """ON requires an approved profile in every form."""

    def test_add_form_rejects_on_without_profile(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(use_packaging_profile=True, profile_id=''),
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Select an approved packaging profile', str(form.errors))
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_edit_form_rejects_on_without_profile(self):
        rule = _rule(self.product, self.profile)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': 'on',
                'profile_id':           '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Select an approved packaging profile', str(form.errors))
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile)
        self.assertFalse(rule.no_packaging)

    def test_edit_approve_rejects_on_without_profile(self):
        submission = self._pending(profile=self.profile)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': 'on',
                'profile_id':           '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Select an approved packaging profile', str(form.errors))
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_cashier_edit_rejects_on_without_profile(self):
        submission = self._pending(profile=self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._submission_url(submission),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': 'on',
                'profile_id':           '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('Select an approved packaging profile', str(form.errors))
        submission.refresh_from_db()
        self.assertEqual(submission.profile, self.profile)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)


# ── Validation-error responses keep the submitted toggle state ───────────────

class ValidationErrorToggleStateTests(ToggleBase):
    """A failed POST keeps the submitted toggle and profile visibility."""

    def test_add_form_on_error_keeps_toggle_on_and_profile_group_visible(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(use_packaging_profile=True, profile_id=''),
        )
        self._assert_error_response_toggle_state(
            response,
            toggle_on=True,
            error_field='profile_id',
            error_text=self.PROFILE_REQUIRED_ERROR,
        )
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_edit_form_on_error_keeps_toggle_on_and_profile_group_visible(self):
        rule = _rule(self.product, self.profile)
        before_updated_at = rule.updated_at
        before_updated_by_id = rule.updated_by_id
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_url(rule),
            self._base_payload(
                use_packaging_profile=True, profile_id='',
            ) | {'order_type': 'takeout'},
        )
        self._assert_error_response_toggle_state(
            response,
            toggle_on=True,
            error_field='profile_id',
            error_text=self.PROFILE_REQUIRED_ERROR,
        )
        rule.refresh_from_db()
        self.assertEqual(rule.profile_id, self.profile.pk)
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.updated_at, before_updated_at)
        self.assertEqual(rule.updated_by_id, before_updated_by_id)

    def test_edit_approve_on_error_keeps_toggle_on_and_profile_group_visible(self):
        submission = self._pending(profile=self.profile)
        before_updated_at = submission.updated_at
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            self._base_payload(
                use_packaging_profile=True, profile_id='',
            ) | {'order_type': 'takeout'},
        )
        self._assert_error_response_toggle_state(
            response,
            toggle_on=True,
            error_field='profile_id',
            error_text=self.PROFILE_REQUIRED_ERROR,
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.profile_id, self.profile.pk)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.updated_at, before_updated_at)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_cashier_edit_on_error_keeps_toggle_on_and_profile_group_visible(self):
        submission = self._pending(profile=self.profile)
        before_updated_at = submission.updated_at
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._submission_url(submission),
            self._base_payload(
                use_packaging_profile=True, profile_id='',
            ) | {'order_type': 'takeout'},
        )
        self._assert_error_response_toggle_state(
            response,
            toggle_on=True,
            error_field='profile_id',
            error_text=self.PROFILE_REQUIRED_ERROR,
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.profile_id, self.profile.pk)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.updated_at, before_updated_at)
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )

    def test_add_form_off_error_keeps_toggle_off_and_profile_group_hidden(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ) | {'order_type': ''},
        )
        self._assert_off_error_ignores_posted_profile(
            response, error_field='order_type',
        )
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=self.product).exists()
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=self.product).exists()
        )

    def test_edit_form_off_error_keeps_toggle_off_and_profile_group_hidden(self):
        conflict = self._pending(profile=self.profile)
        rule = _rule(self.product, self.profile)
        before_updated_at = rule.updated_at
        before_conflict_updated_at = conflict.updated_at
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_url(rule),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ) | {'order_type': 'takeout'},
        )
        self._assert_off_error_ignores_posted_profile(
            response,
            error_field='order_type',
            error_text='already waiting for Owner/Admin approval',
        )
        rule.refresh_from_db()
        self.assertEqual(rule.profile_id, self.profile.pk)
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.updated_at, before_updated_at)
        conflict.refresh_from_db()
        self.assertEqual(conflict.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(conflict.profile_id, self.profile.pk)
        self.assertFalse(conflict.no_packaging)
        self.assertEqual(conflict.updated_at, before_conflict_updated_at)

    def test_edit_approve_off_error_keeps_toggle_off_and_profile_group_hidden(self):
        submission = self._pending(profile=self.profile)
        rule = _rule(self.product, self.profile)
        before_updated_at = submission.updated_at
        before_rule_updated_at = rule.updated_at
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ) | {'order_type': 'takeout'},
        )
        self._assert_off_error_ignores_posted_profile(
            response,
            error_field='order_type',
            error_text='An active packaging rule already covers',
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.profile_id, self.profile.pk)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.updated_at, before_updated_at)
        rule.refresh_from_db()
        self.assertEqual(rule.profile_id, self.profile.pk)
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.updated_at, before_rule_updated_at)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(),
            1,
        )

    def test_cashier_edit_off_error_keeps_toggle_off_and_profile_group_hidden(self):
        submission = self._pending(profile=self.profile)
        rule = _rule(self.product, self.profile)
        before_updated_at = submission.updated_at
        before_rule_updated_at = rule.updated_at
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._submission_url(submission),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ) | {'order_type': 'takeout'},
        )
        self._assert_off_error_ignores_posted_profile(
            response,
            error_field='order_type',
            error_text='An active packaging rule already covers',
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertEqual(submission.profile_id, self.profile.pk)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.updated_at, before_updated_at)
        rule.refresh_from_db()
        self.assertEqual(rule.profile_id, self.profile.pk)
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.updated_at, before_rule_updated_at)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=self.product).count(),
            1,
        )


# ── OFF maps to no_packaging=True and clears the profile ─────────────────────

class OffMapsToNoPackagingTests(ToggleBase):
    """OFF always saves no packaging and discards any posted profile."""

    def test_owner_can_create_rule_with_toggle_off(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._create_url(),
            self._base_payload(use_packaging_profile=False, profile_id=''),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='dine_in',
        )
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_owner_create_toggle_off_clears_a_posted_profile(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._create_url(),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='dine_in',
        )
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_cashier_can_submit_proposal_with_toggle_off(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(use_packaging_profile=False, profile_id=''),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(product=self.product)
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_owner_can_edit_rule_to_no_packaging(self):
        rule = _rule(self.product, self.profile)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': '',
                'profile_id':           self.profile.pk,
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule.refresh_from_db()
        self.assertTrue(rule.no_packaging)
        self.assertIsNone(rule.profile_id)

    def test_cashier_can_submit_edit_proposal_to_no_packaging(self):
        rule = _rule(self.product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': '',
                'profile_id':           '',
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(target_rule=rule)
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        rule.refresh_from_db()
        self.assertEqual(rule.profile, self.profile)
        self.assertFalse(rule.no_packaging)

    def test_owner_approves_profile_proposal_as_no_packaging(self):
        submission = self._pending(profile=self.profile)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': '',
                'profile_id':           self.profile.pk,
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

    def test_cashier_can_edit_pending_proposal_to_no_packaging(self):
        submission = self._pending(profile=self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._submission_url(submission),
            self._base_payload(
                use_packaging_profile=False, profile_id=self.profile.pk,
            ) | {'order_type': 'takeout'},
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)


# ── ON maps to no_packaging=False and preserves the selected profile ─────────

class OnMapsToProfileTests(ToggleBase):
    """ON saves a profile-based rule with no_packaging=False."""

    def test_owner_can_create_rule_with_profile(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._create_url(),
            self._base_payload(
                use_packaging_profile=True, profile_id=self.profile.pk,
            ),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='dine_in',
        )
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.profile, self.profile)

    def test_cashier_can_submit_profile_proposal(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._create_url(),
            self._base_payload(
                use_packaging_profile=True, profile_id=self.profile.pk,
            ),
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission = PackagingRuleSubmission.objects.get(product=self.product)
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.profile, self.profile)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_owner_can_edit_no_packaging_rule_to_profile(self):
        rule = _no_pack_rule(self.product)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_url(rule),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'dine_in',
                'use_packaging_profile': 'on',
                'profile_id':           self.profile.pk,
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        rule.refresh_from_db()
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.profile, self.profile)

    def test_owner_approves_no_packaging_proposal_as_profile(self):
        submission = self._pending(no_packaging=True)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            self._edit_approve_url(submission),
            {
                'product_id':           self.product.pk,
                'size':                 'none',
                'order_type':           'takeout',
                'use_packaging_profile': 'on',
                'profile_id':           self.profile.pk,
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertFalse(submission.final_no_packaging)
        self.assertEqual(submission.final_profile, self.profile)
        rule = ProductPackagingRule.objects.get(
            product=self.product, size='none', order_type='takeout',
        )
        self.assertFalse(rule.no_packaging)
        self.assertEqual(rule.profile, self.profile)

    def test_cashier_can_edit_no_packaging_proposal_to_profile(self):
        submission = self._pending(no_packaging=True)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            self._submission_url(submission),
            self._base_payload(
                use_packaging_profile=True, profile_id=self.profile.pk,
            ) | {'order_type': 'takeout'},
        )
        self.assertRedirects(response, reverse('inventory:packaging_rule_list'))
        submission.refresh_from_db()
        self.assertFalse(submission.no_packaging)
        self.assertEqual(submission.profile, self.profile)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
