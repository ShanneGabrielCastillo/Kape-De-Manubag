"""Packaging rule form UX tests.

Covers the Add Packaging Rule form improvements:

  - the Product dropdown is the shared searchable select and keeps the real
    product ID as its submitted value;
  - each product option shows "Has Rules" / "Pending" / "No Rules";
  - the server data that drives the Size dropdown offers only the sizes the
    product sells (Regular for a product without size variations, only the
    priced sizes for a beverage);
  - the combination data is per (product, size, order type), and the Edit form
    does not count its own rule as a duplicate;
  - the server still refuses duplicate active and pending combinations;
  - a product whose every valid size and order type already have an active
    rule is labelled "Fully Configured" and disabled (Add form only).

The JavaScript that rebuilds the Size dropdown is not executed here; these
tests check the data contract it consumes.  All fixtures are synthetic.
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
from apps.inventory.services import (
    PackagingConfigError,
    submit_packaging_rule,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-rule-form-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'form_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _category(drink=False):
    return Category.objects.create(
        name=f'FormCat_{_uid()}',
        slug=f'formcat-{_uid()}',
        category_type=Category.DRINK if drink else Category.FOOD,
    )


def _product(drink=False, has_sizes=False, price='50.00',
             price_medium=None, price_large=None):
    return Product.objects.create(
        category=_category(drink),
        name=f'FormProd_{_uid()}',
        price=Decimal(price),
        price_medium=None if price_medium is None else Decimal(price_medium),
        price_large=None if price_large is None else Decimal(price_large),
        has_sizes=has_sizes,
        stock_quantity=0,
    )


def _profile():
    return PackagingProfile.objects.create(
        name=f'FormProfile_{_uid()}',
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


def _payload(product, profile, size='none', order_type='takeout'):
    return {
        'product_id':           product.pk,
        'size':                 size,
        'order_type':           order_type,
        'use_packaging_profile': 'on',
        'profile_id':           profile.pk,
    }


class PackagingRuleFormBase(TestCase):

    def setUp(self):
        self.cashier = _user('cashier')
        self.owner = _user('admin')
        self.profile = _profile()


class SearchableProductTests(PackagingRuleFormBase):

    def test_product_dropdown_uses_searchable_select_and_keeps_id(self):
        product = _product()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('data-searchable-select="product"', body)
        self.assertIn('id="id_product_id"', body)
        self.assertIn(f'value="{product.pk}"', body)
        self.assertIn(f'data-name="{product.name}"', body)
        self.assertIn('packaging-rule-form.js', body)

    def test_create_form_marks_create_mode(self):
        # The script needs to know that a value the browser shows on load is
        # only the first option, not a saved choice.
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        self.assertIn('id="packaging-rule-mode" value="create"', body)

    def test_edit_form_marks_edit_mode(self):
        product = _product()
        rule = _rule(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_edit', args=[rule.pk])
        ).content.decode()
        self.assertIn('id="packaging-rule-mode" value="edit"', body)

    def test_add_form_starts_with_empty_product_and_placeholders(self):
        product = _product()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('inventory:packaging_rule_create')
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(form['product_id'].value(), '')
        self.assertEqual(form['size'].value(), '')
        self.assertEqual(form['order_type'].value(), '')
        self.assertFalse(form['use_packaging_profile'].value())
        body = response.content.decode()
        self.assertIn('— Select a product —', body)
        self.assertIn('— Select a size —', body)
        self.assertIn('— Select an order type —', body)
        # The real product options are still there; only the first option is
        # empty, so the browser does not select the first product on load.
        select_start = body.index('id="id_product_id"')
        select_end = body.index('</select>', select_start)
        select_html = body[select_start:select_end]
        first_option = select_html.index('<option')
        self.assertRegex(
            select_html[first_option:],
            r'^<option value=""( selected)?>— Select a product —</option>',
        )
        self.assertIn(f'value="{product.pk}"', select_html)
        self.assertNotIn(
            f'<option value="{product.pk}" selected', select_html,
        )

    def test_add_form_removes_old_product_explanation(self):
        _product()
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        self.assertNotIn(
            'Products already marked “Has Rules” or “Pending” are still '
            'selectable:',
            body,
        )
        self.assertNotIn('they may need a rule for another size or order type', body)

    def test_availability_message_sits_directly_below_product(self):
        _product()
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        product_index = body.index('id="id_product_id"')
        note_index = body.index('id="packaging-rule-combination-note"')
        size_index = body.index('id="id_size"')
        self.assertLess(product_index, note_index)
        self.assertLess(note_index, size_index)
        segment = body[note_index:size_index]
        self.assertIn('hidden', body[note_index:note_index + 250])
        self.assertNotIn('No available size and order type is left', segment)

    def test_add_form_keeps_chosen_product_and_placeholders_after_error(self):
        product = _product()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            {
                'product_id': product.pk,
                'size': 'none',
                'order_type': 'takeout',
                'use_packaging_profile': 'on',
                'profile_id': '',
            },
        )
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(str(form['product_id'].value()), str(product.pk))
        self.assertEqual(form['size'].value(), 'none')
        self.assertEqual(form['order_type'].value(), 'takeout')

    def test_searchable_component_assets_are_loaded(self):
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        self.assertIn('searchable-select.js', body)
        self.assertIn('searchable-select.css', body)


class ProductIndicatorTests(PackagingRuleFormBase):

    def _status_of(self, response, product):
        form = response.context['form']
        return form._product_status_labels[str(product.pk)]

    def test_product_with_active_rule_shows_has_rules(self):
        product = _product()
        _rule(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(self._status_of(response, product), 'Has Rules')

    def test_product_with_pending_proposal_shows_pending(self):
        product = _product()
        submit_packaging_rule(
            product_id=product.pk, size='none', order_type='takeout',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(self._status_of(response, product), 'Pending')

    def test_product_without_rules_shows_no_rules(self):
        product = _product()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(self._status_of(response, product), 'No Rules')

    def test_product_with_rule_and_proposal_shows_both(self):
        product = _product()
        _rule(product, self.profile)
        submit_packaging_rule(
            product_id=product.pk, size='small', order_type='takeout',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(
            self._status_of(response, product), 'Has Rules · Pending',
        )

    def test_product_with_rules_stays_selectable(self):
        product = _product()
        _rule(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        self.assertIn(f'value="{product.pk}"', body)
        # The option for this product is not disabled.
        start = body.index(f'value="{product.pk}"')
        segment = body[start:start + 400]
        self.assertNotIn('disabled', segment)


class SizeDataTests(PackagingRuleFormBase):

    def _sizes(self, response, product):
        return [
            entry['value']
            for entry in response.context['form'].size_data[str(product.pk)]['sizes']
        ]

    def test_meal_without_size_variations_offers_regular_only(self):
        product = _product(has_sizes=False)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(self._sizes(response, product), ['none'])
        data = response.context['form'].size_data[str(product.pk)]
        self.assertFalse(data['hasSizes'])
        self.assertEqual(data['sizes'][0]['label'], 'Regular')

    def test_beverage_offers_only_priced_sizes(self):
        soda = _product(drink=True, has_sizes=True, price='20.00',
                        price_medium=None, price_large='30.00')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        # Small uses the base price; Medium is blank, so it is not offered.
        self.assertEqual(self._sizes(response, soda), ['small', 'large'])

    def test_beverage_with_all_prices_offers_all_three(self):
        soda = _product(drink=True, has_sizes=True, price='20.00',
                        price_medium='25.00', price_large='30.00')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(self._sizes(response, soda), ['small', 'medium', 'large'])

    def test_size_data_is_keyed_by_product_size_and_order_type(self):
        product = _product()
        _rule(product, self.profile, size='small', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        combos = response.context['form'].size_data[str(product.pk)]['combos']
        self.assertEqual(combos['small:takeout'], 'has_rule')
        self.assertNotIn('none:takeout', combos)
        self.assertNotIn('small:dine_in', combos)

    def test_pending_proposal_appears_in_combination_data(self):
        product = _product()
        submit_packaging_rule(
            product_id=product.pk, size='none', order_type='dine_in',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        combos = response.context['form'].size_data[str(product.pk)]['combos']
        self.assertEqual(combos['none:dine_in'], 'pending')

    def test_edit_form_excludes_its_own_rule(self):
        product = _product()
        rule = _rule(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('inventory:packaging_rule_edit', args=[rule.pk])
        )
        self.assertEqual(response.status_code, 200)
        data = response.context['form'].size_data[str(product.pk)]
        self.assertNotIn('none:takeout', data['combos'])
        self.assertEqual(
            response.context['form']._product_status_labels[str(product.pk)],
            'No Rules',
        )

    def test_edit_form_still_shows_other_rules(self):
        product = _product()
        rule = _rule(product, self.profile, size='small', order_type='takeout')
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('inventory:packaging_rule_edit', args=[rule.pk])
        )
        combos = response.context['form'].size_data[str(product.pk)]['combos']
        self.assertEqual(combos['none:takeout'], 'has_rule')
        self.assertNotIn('small:takeout', combos)


def _configure_all(product, profile, order_types=('dine_in', 'takeout')):
    """Give the product an active rule for every valid size and order type."""
    from apps.inventory.packaging_configuration import valid_packaging_sizes

    for size in valid_packaging_sizes(product):
        for order_type in order_types:
            _rule(product, profile, size=size, order_type=order_type)


class FullyConfiguredProductTests(PackagingRuleFormBase):
    """Only a product with every valid combination covered is disabled."""

    def _form(self, user=None):
        establish_otp_proof(self.client, user or self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        self.assertEqual(response.status_code, 200)
        return response, response.context['form']

    def test_product_without_rules_is_selectable(self):
        product = _product()
        _response, form = self._form()
        self.assertNotIn(str(product.pk), form._fully_configured_pks)
        self.assertEqual(
            form._product_status_labels[str(product.pk)], 'No Rules',
        )

    def test_partially_configured_product_is_selectable(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='takeout')
        response, form = self._form()
        self.assertNotIn(str(product.pk), form._fully_configured_pks)
        self.assertEqual(
            form._product_status_labels[str(product.pk)], 'Has Rules',
        )
        body = response.content.decode()
        start = body.index(f'value="{product.pk}"')
        self.assertNotIn('disabled', body[start:start + 400])

    def test_fully_configured_product_is_labelled_and_disabled(self):
        product = _product()
        _configure_all(product, self.profile)
        response, form = self._form()
        self.assertIn(str(product.pk), form._fully_configured_pks)
        self.assertEqual(
            form._product_status_labels[str(product.pk)], 'Fully Configured',
        )
        body = response.content.decode()
        start = body.index(f'value="{product.pk}"')
        segment = body[start:start + 400]
        self.assertIn('disabled', segment)
        self.assertIn('Fully Configured', segment)

    def test_beverage_uses_only_priced_sizes(self):
        # Small and Large are priced, Medium is not, so only those two count.
        soda = _product(drink=True, has_sizes=True, price='20.00',
                        price_medium=None, price_large='30.00')
        for size in ('small', 'large'):
            for order_type in ('dine_in', 'takeout'):
                _rule(soda, self.profile, size=size, order_type=order_type)
        _response, form = self._form()
        self.assertIn(str(soda.pk), form._fully_configured_pks)

    def test_beverage_with_unpriced_size_stays_selectable(self):
        # Small is priced, Medium too, but Medium has no rule yet.
        soda = _product(drink=True, has_sizes=True, price='20.00',
                        price_medium='25.00', price_large='30.00')
        for order_type in ('dine_in', 'takeout'):
            _rule(soda, self.profile, size='small', order_type=order_type)
        _response, form = self._form()
        self.assertNotIn(str(soda.pk), form._fully_configured_pks)

    def test_product_without_size_variations_uses_regular_only(self):
        product = _product(has_sizes=False)
        _rule(product, self.profile, size='none', order_type='takeout')
        _response, form = self._form()
        # Dine-in is still missing, so the product is not complete.
        self.assertNotIn(str(product.pk), form._fully_configured_pks)
        _rule(product, self.profile, size='none', order_type='dine_in')
        _response, form = self._form()
        # Regular x both order types is the whole requirement.
        self.assertIn(str(product.pk), form._fully_configured_pks)

    def test_pending_proposals_do_not_make_a_product_complete(self):
        product = _product()
        for order_type in ('dine_in', 'takeout'):
            submit_packaging_rule(
                product_id=product.pk, size='none', order_type=order_type,
                profile_id=self.profile.pk, submitted_by=self.cashier,
            )
        _response, form = self._form()
        self.assertNotIn(str(product.pk), form._fully_configured_pks)
        self.assertEqual(
            form._product_status_labels[str(product.pk)], 'Pending',
        )

    def test_editing_a_rule_of_a_fully_configured_product_still_works(self):
        product = _product()
        _configure_all(product, self.profile)
        rule = ProductPackagingRule.objects.get(
            product=product, size='none', order_type='takeout',
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('inventory:packaging_rule_edit', args=[rule.pk])
        )
        self.assertEqual(response.status_code, 200)
        # The Edit form never applies the guard.
        self.assertEqual(
            response.context['form']._fully_configured_pks, set(),
        )
        response = self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(product, self.profile, size='none', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            PackagingRuleSubmission.objects.filter(
                product=product, size='none', order_type='takeout',
            ).exists()
        )

    def test_new_submission_for_fully_configured_product_is_refused(self):
        product = _product()
        _configure_all(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            # A crafted request for a combination, not an offered option.
            _payload(product, self.profile, size='hot', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(
            'already has an active packaging rule for every size and order '
            'type',
            body,
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=product).exists()
        )

    def test_service_refuses_a_new_proposal_for_a_complete_product(self):
        product = _product()
        _configure_all(product, self.profile)
        with self.assertRaises(PackagingConfigError):
            submit_packaging_rule(
                product_id=product.pk, size='hot', order_type='takeout',
                profile_id=self.profile.pk, submitted_by=self.cashier,
            )


class CombinationAvailabilityTests(PackagingRuleFormBase):
    """Size and Order Type availability, enforced by the form as well."""

    def test_both_order_types_of_one_size_are_marked(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='dine_in')
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        combos = response.context['form'].size_data[str(product.pk)]['combos']
        self.assertEqual(combos['none:dine_in'], 'has_rule')
        self.assertEqual(combos['none:takeout'], 'has_rule')

    def test_one_order_type_of_one_size_is_marked_only(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('inventory:packaging_rule_create'))
        combos = response.context['form'].size_data[str(product.pk)]['combos']
        self.assertEqual(combos['none:takeout'], 'has_rule')
        self.assertNotIn('none:dine_in', combos)

    def test_order_type_select_uses_the_model_choices(self):
        establish_otp_proof(self.client, self.cashier)
        body = self.client.get(
            reverse('inventory:packaging_rule_create')
        ).content.decode()
        for value, _label in ProductPackagingRule.ORDER_TYPE_CHOICES:
            self.assertIn(f'value="{value}"', body)

    def test_taken_combination_is_a_form_error(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile, size='none', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('order_type', response.context['form'].errors)
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=product).exists()
        )

    def test_pending_combination_is_a_form_error(self):
        product = _product()
        submit_packaging_rule(
            product_id=product.pk, size='none', order_type='takeout',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile, size='none', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('order_type', response.context['form'].errors)
        self.assertEqual(
            PackagingRuleSubmission.objects.filter(product=product).count(), 1,
        )

    def test_free_combination_of_a_partly_taken_size_is_allowed(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile, size='none', order_type='dine_in'),
        )
        self.assertEqual(response.status_code, 302)

    def test_edit_form_keeps_its_own_combination(self):
        product = _product()
        _configure_all(product, self.profile)
        rule = ProductPackagingRule.objects.get(
            product=product, size='none', order_type='takeout',
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(product, self.profile, size='none', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            PackagingRuleSubmission.objects.filter(
                target_rule=rule, size='none', order_type='takeout',
            ).exists()
        )

    def test_edit_form_ignores_another_rule_combination(self):
        # Product, size and order type are locked in Edit mode, so the rule
        # keeps its own combination instead of moving to the taken one.
        product = _product()
        rule = _rule(product, self.profile, size='none', order_type='takeout')
        _rule(product, self.profile, size='none', order_type='dine_in')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_edit', args=[rule.pk]),
            _payload(product, self.profile, size='none', order_type='dine_in'),
        )
        self.assertEqual(response.status_code, 302)
        submission = PackagingRuleSubmission.objects.get(target_rule=rule)
        self.assertEqual(submission.order_type, 'takeout')
        self.assertEqual(submission.size, 'none')

    def test_edit_and_approve_keeps_the_proposed_combination(self):
        product = _product()
        submission = submit_packaging_rule(
            product_id=product.pk, size='none', order_type='takeout',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        url = reverse(
            'inventory:packaging_rule_submission_edit_approve',
            args=[submission.pk],
        )
        establish_otp_proof(self.client, self.owner)
        get_response = self.client.get(url)
        self.assertEqual(get_response.status_code, 200)
        combos = get_response.context['form'].size_data[str(product.pk)]['combos']
        self.assertNotIn('none:takeout', combos,
                         'the proposal under review is not a duplicate')

        payload = _payload(product, self.profile)
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 302)
        submission.refresh_from_db()
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_APPROVED)
        self.assertTrue(
            ProductPackagingRule.objects.filter(
                product=product, size='none', order_type='takeout',
            ).exists()
        )


class ServerSideDuplicateTests(PackagingRuleFormBase):

    def test_duplicate_active_combination_is_refused(self):
        product = _product()
        _rule(product, self.profile)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile),
        )
        # The form is shown again with a message; nothing is written.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ProductPackagingRule.objects.filter(product=product).count(), 1,
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=product).exists()
        )

    def test_duplicate_pending_combination_is_refused(self):
        product = _product()
        submit_packaging_rule(
            product_id=product.pk, size='none', order_type='takeout',
            profile_id=self.profile.pk, submitted_by=self.cashier,
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile, size='none', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PackagingRuleSubmission.objects.filter(product=product).count(), 1,
        )

    def test_other_combination_of_same_product_is_allowed(self):
        product = _product()
        _rule(product, self.profile, size='none', order_type='takeout')
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            _payload(product, self.profile, size='small', order_type='takeout'),
        )
        self.assertEqual(response.status_code, 302)
        submission = PackagingRuleSubmission.objects.get(product=product)
        self.assertEqual(submission.size, 'small')
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)

    def test_cashier_submission_still_needs_approval(self):
        product = _product()
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_rule_create'), _payload(product, self.profile),
        )
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=product).exists()
        )
        submission = PackagingRuleSubmission.objects.get(product=product)
        self.assertEqual(submission.status, PackagingRuleSubmission.STATUS_PENDING)
        self.assertIsNone(submission.reviewed_at)
