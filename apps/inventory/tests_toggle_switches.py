"""Toggle switch UI tests.

Binary ON/OFF settings use the shared toggle component in
templates/partials/toggle_switch.html with static/css/toggle-switch.css.
The real Django checkbox widget stays in place, so existing field names,
IDs, POST values, defaults, disabled state, validation, and JavaScript
event listeners continue to work.

Selection checkboxes (bulk/select-all, destructive action flags, formset
DELETE markers) must stay traditional checkboxes.

All fixtures are synthetic; no migrations are required.
"""

import re
from decimal import Decimal
from pathlib import Path

from django import forms
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.dashboard.models import GCashSettings
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingRuleSubmission,
    ProductPackagingRule,
    UnitConversion,
)
from apps.inventory.services import submit_packaging_rule
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-toggle-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'toggle_{role}_{_uid()}', password=_PASSWORD, role=role,
    )


def _category():
    name = f'ToggleCat_{_uid()}'
    return Category.objects.create(
        name=name, slug=name.lower(), category_type=Category.FOOD,
    )


def _product(category):
    return Product.objects.create(
        category=category,
        name=f'ToggleProd_{_uid()}',
        price=Decimal('50.00'),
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


def _rule(product, profile):
    return ProductPackagingRule.objects.create(
        product=product,
        size='none',
        order_type='takeout',
        profile=profile,
        no_packaging=False,
        confirmed_at=timezone.now(),
        updated_at=timezone.now(),
    )


def _item():
    return InventoryItem.objects.create(
        name=f'ToggleItem_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit='g',
        on_hand_quantity=Decimal('0.000'),
        low_stock_threshold=Decimal('0.000'),
        is_active=True,
    )


TOGGLE_CSS = Path(__file__).resolve().parents[2] / 'static' / 'css' / 'toggle-switch.css'


class ToggleMarkupTests(TestCase):
    """Binary settings render with the shared toggle component."""

    def setUp(self):
        self.admin = _user('admin')
        self.category = _category()
        self.product = _product(self.category)
        self.profile = _profile()

    def _assert_toggle(self, body, field_id, field_name):
        self.assertIn(f'id="{field_id}"', body)
        self.assertIn(f'name="{field_name}"', body)
        self.assertIn(f'for="{field_id}"', body)
        self.assertRegex(
            body,
            rf'<label class="pf-toggle-switch" for="{field_id}">\s*<input[^>]*'
            rf'id="{field_id}"[^>]*>',
        )

    def test_product_options_render_as_toggle_switches(self):
        self.client.force_login(self.admin)
        body = self.client.get(reverse('menu:product_create')).content.decode()
        self.assertIn('css/toggle-switch.css', body)
        self.assertEqual(body.count('class="pf-toggle-switch"'), 3)
        for field_id, field_name in (
            ('id_has_sizes', 'has_sizes'),
            ('id_is_available', 'is_available'),
            ('id_is_featured', 'is_featured'),
        ):
            self._assert_toggle(body, field_id, field_name)
            self.assertRegex(body, rf'role="switch"[^>]*id="{field_id}"')
        for title in ('Has Sizes', 'Is Available', 'Is Featured'):
            self.assertIn(title, body)
        self.assertIn('pf-toggle-track', body)
        self.assertIn('pf-toggle-thumb', body)

    def test_category_active_renders_as_toggle_switch(self):
        self.client.force_login(self.admin)
        body = self.client.get(reverse('menu:category_create')).content.decode()
        self._assert_toggle(body, 'id_is_active', 'is_active')
        self.assertRegex(body, r'role="switch"[^>]*id="id_is_active"')

    def test_inventory_binary_settings_render_as_toggle_switches(self):
        self.client.force_login(self.admin)
        for url_name in (
            'inventory:ingredient_create',
            'inventory:packaging_create',
            'inventory:purchase_unit_create',
        ):
            with self.subTest(url_name=url_name):
                body = self.client.get(
                    reverse(url_name)
                ).content.decode()
                self.assertEqual(body.count('class="pf-toggle-switch"'), 1)
                self._assert_toggle(body, 'id_is_active', 'is_active')
                self.assertRegex(body, r'role="switch"[^>]*id="id_is_active"')

    def test_use_packaging_profile_renders_as_toggle_on_all_four_forms(self):
        cashier = _user('cashier')
        rule = _rule(self.product, self.profile)
        submission = submit_packaging_rule(
            product_id=_product(self.category).pk,
            size='none',
            order_type='takeout',
            profile_id=self.profile.pk,
            submitted_by=cashier,
        )
        pages = [
            ('Add Packaging Rule', cashier,
             reverse('inventory:packaging_rule_create')),
            ('Edit Packaging Rule', cashier,
             reverse('inventory:packaging_rule_edit', args=[rule.pk])),
            ('Owner/Admin Review', self.admin,
             reverse('inventory:packaging_rule_submission_edit_approve',
                     args=[submission.pk])),
            ('Cashier Edit Pending Proposal', cashier,
             reverse('inventory:packaging_rule_submission_edit',
                     args=[submission.pk])),
        ]
        for label, user, url in pages:
            with self.subTest(form=label):
                self.client.force_login(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self._assert_toggle(
                    body, 'id_use_packaging_profile', 'use_packaging_profile',
                )
                self.assertRegex(
                    body,
                    r'role="switch"[^>]*id="id_use_packaging_profile"',
                )
                self.assertIn('id="packaging-rule-profile-group"', body)
                self.assertIn('packaging-rule-no-packaging.js', body)

    def test_disabled_toggle_keeps_disabled_attribute(self):
        class DisabledToggleForm(forms.Form):
            flag = forms.BooleanField(
                required=False, disabled=True, label='Locked Flag',
            )

        html = render_to_string(
            'partials/toggle_switch.html',
            {'field': DisabledToggleForm()['flag']},
        )
        self.assertIn('id="id_flag"', html)
        self.assertIn('name="flag"', html)
        self.assertIn('disabled', html)
        self.assertIn('class="pf-toggle-switch"', html)

    def test_toggle_css_has_focus_and_disabled_states(self):
        css = TOGGLE_CSS.read_text(encoding='utf-8')
        self.assertIn(':focus-visible + .pf-toggle-track', css)
        self.assertIn(':disabled + .pf-toggle-track', css)
        self.assertIn('width: 46px', css)
        self.assertIn('height: 26px', css)
        self.assertIn('border-radius: 13px', css)
        # The real checkbox stays in the accessibility tree (not display:none).
        self.assertNotIn('display: none', css.split('input[type="checkbox"]')[1].split('}')[0])
        self.assertIn('transition:', css)


class ToggleSubmitAndValidationTests(TestCase):
    """ON/OFF values and existing Django validation keep working."""

    def setUp(self):
        self.admin = _user('admin')
        self.client.force_login(self.admin)

    def test_ingredient_toggle_on_and_off_submit_correct_values(self):
        base = {
            'base_unit': 'g',
            'on_hand_quantity': '10.000',
            'low_stock_threshold': '0.000',
            'description': '',
        }
        on_name = f'ToggleOn_{_uid()}'
        response = self.client.post(
            reverse('inventory:ingredient_create'),
            dict(base, name=on_name, is_active='on'),
        )
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        self.assertTrue(InventoryItem.objects.get(name=on_name).is_active)

        off_name = f'ToggleOff_{_uid()}'
        response = self.client.post(
            reverse('inventory:ingredient_create'),
            dict(base, name=off_name),
        )
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        self.assertFalse(InventoryItem.objects.get(name=off_name).is_active)

    def test_purchase_unit_toggle_on_and_off_submit_correct_values(self):
        on_item = _item()
        response = self.client.post(
            reverse('inventory:purchase_unit_create'),
            {
                'inventory_item': str(on_item.pk),
                'purchase_unit': 'kg',
                'conversion_factor': '1000.0000',
                'notes': '',
                'is_active': 'on',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(UnitConversion.objects.get(inventory_item=on_item).is_active)

        off_item = _item()
        response = self.client.post(
            reverse('inventory:purchase_unit_create'),
            {
                'inventory_item': str(off_item.pk),
                'purchase_unit': 'kg',
                'conversion_factor': '1000.0000',
                'notes': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(UnitConversion.objects.get(inventory_item=off_item).is_active)

    def test_unchecked_checkbox_keeps_existing_false_semantics(self):
        category = _category()
        response = self.client.post(
            reverse('menu:product_create'),
            {
                'category': str(category.pk),
                'name': f'ToggleBool_{_uid()}',
                'description': '',
                'price': '50.00',
                'has_sizes': '',
                'is_available': 'on',
                'is_featured': '',
                'stock_quantity': '0',
                'low_stock_threshold': '0',
            },
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.latest('pk')
        self.assertTrue(product.is_available)
        self.assertFalse(product.has_sizes)
        self.assertFalse(product.is_featured)

    def test_use_packaging_profile_maps_to_no_packaging(self):
        category = _category()
        product = _product(category)
        profile = _profile()
        cashier = _user('cashier')
        self.client.force_login(cashier)
        url = reverse('inventory:packaging_rule_create')

        missing_profile = self.client.post(url, {
            'product_id': product.pk,
            'size': 'none',
            'order_type': 'dine_in',
            'use_packaging_profile': 'on',
            'profile_id': '',
        })
        self.assertEqual(missing_profile.status_code, 200)
        self.assertIn(
            'Select an approved packaging profile',
            str(missing_profile.context['form'].errors),
        )
        self.assertFalse(
            PackagingRuleSubmission.objects.filter(product=product).exists()
        )

        # Toggle OFF wins over a stale posted profile and saves no packaging.
        off = self.client.post(url, {
            'product_id': product.pk,
            'size': 'none',
            'order_type': 'dine_in',
            'use_packaging_profile': '',
            'profile_id': profile.pk,
        })
        self.assertEqual(off.status_code, 302)
        submission = PackagingRuleSubmission.objects.get(product=product)
        self.assertTrue(submission.no_packaging)
        self.assertIsNone(submission.profile_id)


class SelectionCheckboxRetentionTests(TestCase):
    """Selection checkboxes must NOT become toggle switches."""

    def setUp(self):
        self.admin = _user('admin')

    def test_gcash_clear_qr_remains_a_plain_checkbox(self):
        GCashSettings.objects.create(pk=1, qr_image='gcash_qr/test.png')
        self.client.force_login(self.admin)
        body = self.client.get(
            reverse('dashboard:gcash_settings')
        ).content.decode()
        self.assertIn(
            '<input type="checkbox" name="clear_qr" value="1">', body,
        )
        self.assertNotIn('class="pf-toggle-switch"', body)

    def test_formset_delete_markers_remain_plain_checkboxes(self):
        self.client.force_login(self.admin)
        body = self.client.get(
            reverse('inventory:packaging_profile_create')
        ).content.decode()
        self.assertIn('-DELETE', body)
        self.assertIn('type="checkbox"', body)
        self.assertNotIn('class="pf-toggle-switch"', body)

    def test_no_select_all_or_bulk_toggle_conversion_exists(self):
        # The project has no select-all/bulk-action checkbox controls.
        # Confirm templates do not introduce a toggle around selection names.
        templates_dir = Path(__file__).resolve().parents[2] / 'templates'
        for path in templates_dir.rglob('*.html'):
            text = path.read_text(encoding='utf-8')
            for match in re.finditer(
                r'name="(select_all|select-all|bulk[^"]*)"', text,
            ):
                self.fail(f'Unexpected selection control in {path}: {match.group(0)}')
