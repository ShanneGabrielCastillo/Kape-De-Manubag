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

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.dashboard.models import GCashSettings
from apps.inventory.models import (
    IngredientMovementLog,
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    PackagingRuleSubmission,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
    StockPurchase,
    StockPurchaseItem,
    UnitConversion,
)
from apps.inventory.services import submit_packaging_rule
from apps.menu.models import Category, Product
from apps.orders.models import (
    Order,
    OrderIngredientReservation,
    OrderIngredientReservationItem,
    OrderItem,
)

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
        email=unique_email(),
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


def _purchase_item(item, user):
    purchase = StockPurchase.objects.create(
        purchase_date=timezone.localdate(),
        performed_by=user,
        idempotency_key=f'toggle-purchase-{_uid()}',
    )
    return StockPurchaseItem.objects.create(
        purchase=purchase,
        inventory_item=item,
        purchase_unit=item.base_unit,
        purchase_quantity=Decimal('1.000'),
        conversion_factor=Decimal('1.0000'),
        base_quantity=Decimal('1.000'),
    )


def _reservation_item(product, item, *, recipe=None, profile=None):
    order = Order.objects.create(
        customer_name=f'Toggle Order {_uid()}',
        order_type='dine_in',
        status='completed',
    )
    order_item = OrderItem.objects.create(
        order=order,
        product=product,
        size='none',
        quantity=1,
        unit_price=Decimal('50.00'),
        inventory_mode='ingredient',
    )
    reservation = OrderIngredientReservation.objects.create(
        order=order,
        status=OrderIngredientReservation.STATUS_RESERVED,
        order_type_snapshot='dine_in',
        settled_at=None,
    )
    if recipe is not None:
        component_source = OrderIngredientReservationItem.COMPONENT_SOURCE_RECIPE
        source_revision = recipe.revision
        quantity_per_unit = Decimal('10.000')
    else:
        component_source = OrderIngredientReservationItem.COMPONENT_SOURCE_PACKAGING
        source_revision = profile.revision
        quantity_per_unit = Decimal('1.000')
    return OrderIngredientReservationItem.objects.create(
        reservation=reservation,
        order_item=order_item,
        inventory_item=item,
        item_name=item.name,
        base_unit=item.base_unit,
        component_source=component_source,
        source_recipe=recipe,
        source_packaging_profile=profile,
        source_revision=source_revision,
        quantity_per_unit=quantity_per_unit,
        order_item_quantity=1,
        reserved_quantity=quantity_per_unit,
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
        establish_otp_proof(self.client, self.admin)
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
        establish_otp_proof(self.client, self.admin)
        body = self.client.get(reverse('menu:category_create')).content.decode()
        self._assert_toggle(body, 'id_is_active', 'is_active')
        self.assertRegex(body, r'role="switch"[^>]*id="id_is_active"')

    def test_purchase_unit_edit_renders_active_as_toggle_switch(self):
        establish_otp_proof(self.client, self.admin)
        item = _item()
        conversion = UnitConversion.objects.create(
            inventory_item=item,
            purchase_unit='kg',
            conversion_factor=Decimal('1000.0000'),
            is_active=False,
        )
        response = self.client.get(
            reverse('inventory:purchase_unit_edit', args=[conversion.pk]),
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertEqual(body.count('class="pf-toggle-switch"'), 1)
        self._assert_toggle(body, 'id_is_active', 'is_active')
        self.assertRegex(body, r'role="switch"[^>]*id="id_is_active"')
        self.assertNotIn('checked', body)

    def test_purchase_unit_create_has_no_active_toggle(self):
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(reverse('inventory:purchase_unit_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('is_active', response.context['form'].fields)
        body = response.content.decode()
        self.assertNotIn('id_is_active', body)
        self.assertNotIn('name="is_active"', body)
        self.assertNotIn('pf-toggle-switch', body)

    def test_inventory_create_forms_do_not_render_status_toggle(self):
        establish_otp_proof(self.client, self.admin)
        for url_name in (
            'inventory:ingredient_create',
            'inventory:packaging_create',
        ):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)
                self.assertNotIn('is_active', response.context['form'].fields)
                body = response.content.decode()
                self.assertNotIn('id_is_active', body)
                self.assertNotIn('name="is_active"', body)

    def test_inventory_edit_forms_render_status_toggle(self):
        establish_otp_proof(self.client, self.admin)
        ingredient = InventoryItem.objects.create(
            name=f'ToggleIngredient_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            is_active=False,
        )
        packaging = InventoryItem.objects.create(
            name=f'TogglePackaging_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            is_active=False,
        )
        for url in (
            reverse('inventory:ingredient_edit', args=[ingredient.pk]),
            reverse('inventory:packaging_edit', args=[packaging.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self.assertEqual(body.count('class="pf-toggle-switch"'), 1)
                self._assert_toggle(body, 'id_is_active', 'is_active')
                self.assertRegex(
                    body, r'role="switch"[^>]*id="id_is_active"',
                )
                self.assertNotIn('checked', body)

    def test_inventory_edit_forms_render_checked_toggle_for_active_items(self):
        establish_otp_proof(self.client, self.admin)
        ingredient = InventoryItem.objects.create(
            name=f'ToggleActiveIngredient_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            is_active=True,
        )
        packaging = InventoryItem.objects.create(
            name=f'ToggleActivePackaging_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            is_active=True,
        )
        for url in (
            reverse('inventory:ingredient_edit', args=[ingredient.pk]),
            reverse('inventory:packaging_edit', args=[packaging.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self._assert_toggle(body, 'id_is_active', 'is_active')
                self.assertRegex(
                    body,
                    r'<input[^>]*id="id_is_active"[^>]*checked',
                )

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
                establish_otp_proof(self.client, user)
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
        establish_otp_proof(self.client, self.admin)

    def test_inventory_creation_forces_active_even_with_posted_false(self):
        ingredient_name = f'ToggleIngredient_{_uid()}'
        response = self.client.post(
            reverse('inventory:ingredient_create'),
            {
                'name': ingredient_name,
                'base_unit': 'g',
                'on_hand_quantity': '10.000',
                'low_stock_threshold': '0.000',
                'description': '',
                'is_active': '',
            },
        )
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        self.assertTrue(
            InventoryItem.objects.get(name=ingredient_name).is_active
        )

        packaging_name = f'TogglePackaging_{_uid()}'
        response = self.client.post(
            reverse('inventory:packaging_create'),
            {
                'name': packaging_name,
                'base_unit': 'pcs',
                'on_hand_quantity': '10.000',
                'low_stock_threshold': '0.000',
                'description': '',
                'is_active': '',
            },
        )
        self.assertRedirects(response, reverse('inventory:packaging_list'))
        self.assertTrue(
            InventoryItem.objects.get(name=packaging_name).is_active
        )

    def test_edit_ingredient_status_preserves_inventory_records(self):
        from apps.inventory.services import record_adjustment

        item = InventoryItem.objects.create(
            name=f'ToggleEditIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            on_hand_quantity=Decimal('10.000'),
            low_stock_threshold=Decimal('2.000'),
        )
        record_adjustment(
            inventory_item_id=item.pk,
            new_on_hand=Decimal('20.000'),
            expected_on_hand=Decimal('10.000'),
            reason_code='stock_count_correction',
            performed_by=self.admin,
        )
        movement_count = IngredientMovementLog.objects.filter(
            inventory_item=item,
        ).count()
        url = reverse('inventory:ingredient_edit', args=[item.pk])

        response = self.client.post(url, {'is_active': ''})
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(item.on_hand_quantity, Decimal('20.000'))
        self.assertEqual(
            IngredientMovementLog.objects.filter(inventory_item=item).count(),
            movement_count,
        )

        response = self.client.post(url, {'is_active': 'on'})
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(item.on_hand_quantity, Decimal('20.000'))
        self.assertEqual(
            IngredientMovementLog.objects.filter(inventory_item=item).count(),
            movement_count,
        )

    def test_edit_packaging_status_preserves_inventory_records(self):
        from apps.inventory.services import record_adjustment

        item = InventoryItem.objects.create(
            name=f'ToggleEditPkg_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            on_hand_quantity=Decimal('10.000'),
            low_stock_threshold=Decimal('2.000'),
        )
        record_adjustment(
            inventory_item_id=item.pk,
            new_on_hand=Decimal('20.000'),
            expected_on_hand=Decimal('10.000'),
            reason_code='stock_count_correction',
            performed_by=self.admin,
        )
        movement_count = IngredientMovementLog.objects.filter(
            inventory_item=item,
        ).count()
        url = reverse('inventory:packaging_edit', args=[item.pk])

        response = self.client.post(url, {'is_active': ''})
        self.assertRedirects(response, reverse('inventory:packaging_list'))
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(item.on_hand_quantity, Decimal('20.000'))
        self.assertEqual(
            IngredientMovementLog.objects.filter(inventory_item=item).count(),
            movement_count,
        )

        response = self.client.post(url, {'is_active': 'on'})
        self.assertRedirects(response, reverse('inventory:packaging_list'))
        item.refresh_from_db()
        self.assertTrue(item.is_active)
        self.assertEqual(item.on_hand_quantity, Decimal('20.000'))
        self.assertEqual(
            IngredientMovementLog.objects.filter(inventory_item=item).count(),
            movement_count,
        )

    def test_edit_status_authorization_and_item_type_scope(self):
        ingredient = InventoryItem.objects.create(
            name=f'ToggleAuthIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
        )
        packaging = InventoryItem.objects.create(
            name=f'ToggleAuthPkg_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
        )
        ingredient_url = reverse('inventory:ingredient_edit', args=[ingredient.pk])
        packaging_url = reverse('inventory:packaging_edit', args=[packaging.pk])

        cashier = _user('cashier')
        establish_otp_proof(self.client, cashier)
        self.assertEqual(self.client.get(ingredient_url).status_code, 200)
        self.assertEqual(self.client.get(packaging_url).status_code, 200)

        establish_otp_proof(self.client, _user('kitchen_staff'))
        self.assertEqual(self.client.get(ingredient_url).status_code, 302)
        self.assertEqual(self.client.get(packaging_url).status_code, 302)

        establish_otp_proof(self.client, _user('customer'))
        self.assertEqual(self.client.get(ingredient_url).status_code, 302)
        self.assertEqual(self.client.get(packaging_url).status_code, 302)

        establish_otp_proof(self.client, self.admin)
        self.assertEqual(
            self.client.get(
                reverse('inventory:ingredient_edit', args=[packaging.pk])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse('inventory:packaging_edit', args=[ingredient.pk])
            ).status_code,
            404,
        )

    def test_edit_status_post_denied_for_unauthorized_roles(self):
        ingredient = InventoryItem.objects.create(
            name=f'ToggleDeniedIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            is_active=True,
        )
        packaging = InventoryItem.objects.create(
            name=f'ToggleDeniedPkg_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            is_active=False,
        )
        ingredient_url = reverse('inventory:ingredient_edit', args=[ingredient.pk])
        packaging_url = reverse('inventory:packaging_edit', args=[packaging.pk])

        for role in ('kitchen_staff', 'customer'):
            with self.subTest(role=role):
                establish_otp_proof(self.client, _user(role))
                ingredient_response = self.client.post(
                    ingredient_url, {'is_active': ''},
                )
                packaging_response = self.client.post(
                    packaging_url, {'is_active': 'on'},
                )
                self.assertEqual(ingredient_response.status_code, 302)
                self.assertEqual(packaging_response.status_code, 302)
                self.assertEqual(
                    ingredient_response['Location'], reverse('menu:index'),
                )
                self.assertEqual(
                    packaging_response['Location'], reverse('menu:index'),
                )
                ingredient.refresh_from_db()
                packaging.refresh_from_db()
                self.assertTrue(ingredient.is_active)
                self.assertFalse(packaging.is_active)

        self.assertFalse(AuditLog.objects.filter(
            action__in=[
                'inventory.ingredient_edit',
                'inventory.packaging_edit',
            ],
        ).exists())

    def test_edit_ingredient_status_creates_audit_records(self):
        item = InventoryItem.objects.create(
            name=f'ToggleAuditIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            is_active=True,
        )
        url = reverse('inventory:ingredient_edit', args=[item.pk])

        self.client.post(url, {'is_active': ''})
        self.client.post(url, {'is_active': 'on'})

        rows = list(
            AuditLog.objects.filter(
                action='inventory.ingredient_edit',
                user=self.admin,
                object_id=str(item.pk),
            ).order_by('pk')
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row.object_type, 'inventoryitem')
            self.assertIn(item.name, row.object_repr)
            self.assertIn(item.name, row.detail)
        self.assertIn('set inactive', rows[0].detail)
        self.assertIn('set active', rows[1].detail)

    def test_edit_packaging_status_creates_audit_records(self):
        item = InventoryItem.objects.create(
            name=f'ToggleAuditPkg_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            is_active=True,
        )
        url = reverse('inventory:packaging_edit', args=[item.pk])

        self.client.post(url, {'is_active': ''})
        self.client.post(url, {'is_active': 'on'})

        rows = list(
            AuditLog.objects.filter(
                action='inventory.packaging_edit',
                user=self.admin,
                object_id=str(item.pk),
            ).order_by('pk')
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row.object_type, 'inventoryitem')
            self.assertIn(item.name, row.object_repr)
            self.assertIn(item.name, row.detail)
        self.assertIn('set inactive', rows[0].detail)
        self.assertIn('set active', rows[1].detail)

    def test_deactivating_ingredient_preserves_historical_relationships(self):
        ingredient = InventoryItem.objects.create(
            name=f'ToggleHistIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            on_hand_quantity=Decimal('100.000'),
        )
        product = _product(_category())
        recipe = Recipe.objects.create(
            product=product,
            size='none',
            status=Recipe.STATUS_APPROVED,
            revision=1,
            approved_at=timezone.now(),
            approval_note='Toggle relationship test',
        )
        recipe_item = RecipeItem.objects.create(
            recipe=recipe,
            inventory_item=ingredient,
            quantity=Decimal('10.000'),
        )
        purchase_item = _purchase_item(ingredient, self.admin)
        reservation_item = _reservation_item(
            product, ingredient, recipe=recipe,
        )

        response = self.client.post(
            reverse('inventory:ingredient_edit', args=[ingredient.pk]),
            {'is_active': ''},
        )
        self.assertRedirects(response, reverse('inventory:ingredient_list'))
        ingredient.refresh_from_db()
        self.assertFalse(ingredient.is_active)

        self.assertTrue(Recipe.objects.filter(pk=recipe.pk).exists())
        self.assertTrue(RecipeItem.objects.filter(
            pk=recipe_item.pk, inventory_item=ingredient, recipe=recipe,
        ).exists())
        self.assertTrue(StockPurchaseItem.objects.filter(
            pk=purchase_item.pk,
            purchase=purchase_item.purchase,
            inventory_item=ingredient,
        ).exists())
        self.assertTrue(OrderIngredientReservationItem.objects.filter(
            pk=reservation_item.pk,
            inventory_item=ingredient,
            source_recipe=recipe,
        ).exists())

    def test_deactivating_packaging_preserves_historical_relationships(self):
        packaging = InventoryItem.objects.create(
            name=f'ToggleHistPkg_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit='pcs',
            on_hand_quantity=Decimal('100.000'),
        )
        profile = _profile()
        profile_item = PackagingProfileItem.objects.create(
            profile=profile,
            inventory_item=packaging,
            quantity=Decimal('1.000'),
        )
        product = _product(_category())
        purchase_item = _purchase_item(packaging, self.admin)
        reservation_item = _reservation_item(
            product, packaging, profile=profile,
        )

        response = self.client.post(
            reverse('inventory:packaging_edit', args=[packaging.pk]),
            {'is_active': ''},
        )
        self.assertRedirects(response, reverse('inventory:packaging_list'))
        packaging.refresh_from_db()
        self.assertFalse(packaging.is_active)

        self.assertTrue(PackagingProfileItem.objects.filter(
            pk=profile_item.pk,
            profile=profile,
            inventory_item=packaging,
        ).exists())
        self.assertTrue(StockPurchaseItem.objects.filter(
            pk=purchase_item.pk,
            purchase=purchase_item.purchase,
            inventory_item=packaging,
        ).exists())
        self.assertTrue(OrderIngredientReservationItem.objects.filter(
            pk=reservation_item.pk,
            inventory_item=packaging,
            source_packaging_profile=profile,
        ).exists())

    def test_purchase_unit_creation_forces_active_even_with_posted_false(self):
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
                'is_active': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(UnitConversion.objects.get(inventory_item=off_item).is_active)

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
        establish_otp_proof(self.client, cashier)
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
        establish_otp_proof(self.client, self.admin)
        body = self.client.get(
            reverse('dashboard:gcash_settings')
        ).content.decode()
        self.assertIn(
            '<input type="checkbox" name="clear_qr" value="1">', body,
        )
        self.assertNotIn('class="pf-toggle-switch"', body)

    def test_formset_delete_markers_remain_plain_checkboxes(self):
        establish_otp_proof(self.client, self.admin)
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
