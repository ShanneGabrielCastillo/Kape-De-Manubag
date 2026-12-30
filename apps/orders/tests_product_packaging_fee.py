"""Regression tests for the product-level packaging architecture.

Categories no longer carry any packaging setting. The takeout packaging fee
is a product setting (``Product.takeout_packaging_fee``) and the packaging
MATERIALS are still configured per product (PackagingProfile +
ProductPackagingRule). These tests pin the behaviour that replaced the
retired category flag.

Covered here:
 1. A meal product with a packaging profile and a ₱6 fee.
 2. A drink product with a packaging profile and a ₱0 fee.
 3. An explicit no-packaging product with a ₱0 fee.
 4. Materials are deducted even when the fee is ₱0.
 5. Explicit no-packaging rules deduct no packaging.
 6. Dine-In never pays the takeout fee.
 7. Two products in one category can charge different fees.
 8. Two products in different categories with the same configuration
    charge the same fee.
 9. A missing packaging rule blocks availability (no silent fallback).
10. A packaging stock shortage blocks availability.
11. Placed orders keep their original fees and totals.
12. Cart preview, checkout and POS use one fee calculation.
13. No double charging.
14. Category pages no longer expose any packaging setting.
"""
import itertools
import json
from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
)
from apps.inventory.services import (
    PackagingRuleMissingError,
    get_available_units,
    resolve_plan,
)
from apps.menu.forms import CategoryForm, ProductForm
from apps.menu.models import Category, Product
from apps.orders.models import Order, OrderItem
from apps.orders.services import (
    calculate_packaging_fee,
    calculate_packaging_fee_for_items,
    create_order_item,
)

FEE = Decimal('6.00')
ZERO = Decimal('0.00')


# ── Helpers ───────────────────────────────────────────────────────────────────

_counter = itertools.count(1)


def _category(name=None):
    """A category with a unique name and slug (both are unique columns)."""
    label = f'{name or "Category"} {next(_counter)}'
    return Category.objects.create(
        name=label, slug=label.lower().replace(' ', '-'),
    )


def _product(name, category=None, fee=ZERO, mode='legacy',
             price=Decimal('50.00'), stock=100):
    return Product.objects.create(
        category=category or _category(),
        name=name,
        price=price,
        stock_quantity=stock,
        inventory_tracking_mode=mode,
        takeout_packaging_fee=fee,
    )


def _order(order_type='takeout'):
    return Order.objects.create(customer_name='Test', order_type=order_type)


def _ingredient(on_hand=Decimal('1000.000')):
    return InventoryItem.objects.create(
        name=f'Ingredient {timezone.now().timestamp()}',
        item_type='ingredient',
        base_unit='g',
        on_hand_quantity=on_hand,
        reserved_quantity=Decimal('0.000'),
    )


def _packaging_item(on_hand=Decimal('10.000')):
    return InventoryItem.objects.create(
        name=f'Packaging {timezone.now().timestamp()}',
        item_type='packaging',
        base_unit='pcs',
        on_hand_quantity=on_hand,
        reserved_quantity=Decimal('0.000'),
    )


def _profile(packaging_item, quantity=Decimal('1.000')):
    profile = PackagingProfile.objects.create(
        name=f'Profile {timezone.now().timestamp()}',
        status=PackagingProfile.STATUS_PENDING,
        revision=1,
    )
    PackagingProfileItem.objects.create(
        profile=profile, inventory_item=packaging_item, quantity=quantity,
    )
    profile.status = PackagingProfile.STATUS_APPROVED
    profile.approved_at = timezone.now()
    profile.save(update_fields=['status', 'approved_at'])
    return profile


def _recipe(product):
    recipe = Recipe.objects.create(
        product=product,
        size=Recipe.SIZE_NONE,
        status=Recipe.STATUS_APPROVED,
        revision=1,
        approved_at=timezone.now(),
        approval_note='Test',
    )
    RecipeItem.objects.create(
        recipe=recipe,
        inventory_item=_ingredient(),
        quantity=Decimal('50.000'),
    )
    return recipe


def _rule(product, profile=None, no_packaging=True,
          order_type='takeout', size=Recipe.SIZE_NONE):
    return ProductPackagingRule.objects.create(
        product=product,
        size=size,
        order_type=order_type,
        profile=profile,
        no_packaging=no_packaging,
    )


# ── 1–3, 7, 8. Product-level fee configuration ───────────────────────────────

class ProductFeeConfigurationTests(TestCase):
    def test_new_product_defaults_to_zero_fee(self):
        product = _product('Plain Product')
        self.assertEqual(product.takeout_packaging_fee, ZERO)

    def test_negative_fee_is_rejected(self):
        product = _product('Negative Fee')
        product.takeout_packaging_fee = Decimal('-1.00')
        with self.assertRaises(ValidationError):
            product.full_clean()

    def test_meal_with_profile_and_six_peso_fee(self):
        """Rice meal: packaging profile + ₱6 fee."""
        category = _category('Rice Meals')
        product = _product('Rice Meal', category=category, fee=FEE)
        packaging = _packaging_item()
        _recipe(product)
        _rule(product, profile=_profile(packaging), no_packaging=False)

        order = _order('takeout')
        create_order_item(order, product, 'none', 1)
        order.calculate_total()

        self.assertEqual(order.packaging_fee, FEE)
        self.assertEqual(
            order.total, order.subtotal + FEE,
            'Takeout total must include the packaging fee exactly once',
        )

    def test_drink_with_profile_and_zero_fee(self):
        """Nestea: plastic bottle profile + ₱0 fee."""
        category = _category('Bottled Drinks')
        product = _product('Nestea', category=category, fee=ZERO)
        packaging = _packaging_item()
        _recipe(product)
        _rule(product, profile=_profile(packaging), no_packaging=False)

        plan = resolve_plan(product.pk, 'none', 'takeout')
        self.assertEqual(plan.packaging_rule.profile.status,
                         PackagingProfile.STATUS_APPROVED)

        order = _order('takeout')
        create_order_item(order, product, 'none', 2)
        order.calculate_total()
        self.assertEqual(order.packaging_fee, ZERO)
        self.assertEqual(order.total, order.subtotal)

    def test_explicit_no_packaging_with_zero_fee(self):
        product = _product('Tempura', fee=ZERO)
        _recipe(product)
        rule = _rule(product, profile=None, no_packaging=True)

        plan = resolve_plan(product.pk, 'none', 'takeout')
        self.assertEqual(plan.packaging_rule.pk, rule.pk)
        self.assertTrue(plan.packaging_rule.no_packaging)

        order = _order('takeout')
        create_order_item(order, product, 'none', 1)
        order.calculate_total()
        self.assertEqual(order.packaging_fee, ZERO)

    def test_two_products_in_one_category_charge_different_fees(self):
        category = _category('Mixed')
        charged = _product('Charged Meal', category=category, fee=FEE)
        free = _product('Free Meal', category=category, fee=ZERO)

        order = _order('takeout')
        create_order_item(order, charged, 'none', 1)
        create_order_item(order, free, 'none', 1)
        order.calculate_total()

        self.assertEqual(order.packaging_fee, FEE)

    def test_same_configuration_in_different_categories_charges_same_fee(self):
        first = _product('Meal A', category=_category('Category A'), fee=FEE)
        second = _product('Meal B', category=_category('Category B'), fee=FEE)

        total, charged = calculate_packaging_fee_for_items(
            [(first, 2), (second, 1)]
        )
        self.assertEqual(total, Decimal('18.00'))
        self.assertEqual(charged, 3)


# ── 4, 5. Materials are independent of the fee ───────────────────────────────

class FeeIndependentOfMaterialsTests(TestCase):
    def test_materials_are_used_even_when_fee_is_zero(self):
        product = _product('Free Packaging Meal', fee=ZERO)
        _recipe(product)
        _rule(product, profile=_profile(_packaging_item()), no_packaging=False)

        plan = resolve_plan(product.pk, 'none', 'takeout')
        packaging_components = [
            component for component in plan.components
            if component.inventory_item.item_type == 'packaging'
        ]
        self.assertEqual(len(packaging_components), 1)

        total_fee, _ = calculate_packaging_fee_for_items([(product, 1)])
        self.assertEqual(total_fee, ZERO)

    def test_explicit_no_packaging_deducts_no_packaging_material(self):
        product = _product('No Packaging Meal', fee=FEE)
        _recipe(product)
        _rule(product, profile=None, no_packaging=True)

        plan = resolve_plan(product.pk, 'none', 'takeout')
        packaging_components = [
            component for component in plan.components
            if component.inventory_item.item_type == 'packaging'
        ]
        self.assertEqual(packaging_components, [])

        # The fee does not depend on the materials.
        total_fee, _ = calculate_packaging_fee_for_items([(product, 1)])
        self.assertEqual(total_fee, FEE)


# ── 6. Dine-In never pays the fee ────────────────────────────────────────────

class DineInTests(TestCase):
    def test_dine_in_has_no_fee_but_takeout_does(self):
        product = _product('Meal', fee=FEE)

        dine_in = _order('dine_in')
        create_order_item(dine_in, product, 'none', 2)
        dine_in.calculate_total()
        self.assertEqual(dine_in.packaging_fee, ZERO)
        self.assertEqual(dine_in.total, dine_in.subtotal)

        takeout = _order('takeout')
        create_order_item(takeout, product, 'none', 2)
        takeout.calculate_total()
        self.assertEqual(takeout.packaging_fee, Decimal('12.00'))


# ── 9, 10. Availability still fails safely ───────────────────────────────────

class AvailabilityTests(TestCase):
    def test_missing_packaging_rule_blocks_availability(self):
        product = _product('Half Configured', mode='ingredient')
        _recipe(product)

        result = get_available_units(product, 'none', 'takeout')
        self.assertEqual(result.units, 0)
        self.assertFalse(result.configuration_complete)

        with self.assertRaises(PackagingRuleMissingError):
            resolve_plan(product.pk, 'none', 'takeout')

    def test_packaging_stock_shortage_blocks_availability(self):
        product = _product('Low Packaging', mode='ingredient')
        _recipe(product)
        _rule(product, profile=_profile(_packaging_item(on_hand=Decimal('0.500'))),
              no_packaging=False)

        self.assertEqual(get_available_units(product, 'none', 'takeout').units, 0)

    def test_explicit_no_packaging_needs_no_packaging_stock(self):
        product = _product('No Packaging', mode='ingredient')
        _recipe(product)
        _rule(product, profile=None, no_packaging=True)

        result = get_available_units(product, 'none', 'takeout')
        self.assertTrue(result.configuration_complete)
        self.assertGreater(result.units, 0)


# ── 11. Historical orders keep their fee ─────────────────────────────────────

class HistoricalOrderProtectionTests(TestCase):
    def _legacy_order(self, product, quantity=2, stored_fee=Decimal('12.00')):
        """Simulate a pre-snapshot order: fee columns forced to legacy values.

        A plain ``objects.create`` now stamps a snapshot, so the NULL state of
        real historical rows is reproduced with a queryset update (the same
        state migration 0029 left them in).
        """
        order = _order('takeout')
        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            category_name=product.category.name,
            packaging_eligible=True,
            size='none',
            quantity=quantity,
            unit_price=Decimal('50.00'),
            subtotal=Decimal('50.00'),
        )
        OrderItem.objects.filter(pk=item.pk).update(
            packaging_fee_unit=None, packaging_eligible=True,
        )
        Order.objects.filter(pk=order.pk).update(packaging_fee=stored_fee)
        order.refresh_from_db()
        return order, item

    def test_placed_order_keeps_fee_after_product_fee_change(self):
        product = _product('Meal', fee=FEE)
        order = _order('takeout')
        create_order_item(order, product, 'none', 1)
        order.calculate_total()
        self.assertEqual(order.packaging_fee, FEE)

        product.takeout_packaging_fee = Decimal('10.00')
        product.save(update_fields=['takeout_packaging_fee'])

        order.calculate_total()
        self.assertEqual(
            order.packaging_fee, FEE,
            'A placed order must keep the fee snapshot, not the new product fee',
        )

        order.refresh_from_db()
        self.assertEqual(order.packaging_fee, FEE)

    def test_legacy_order_keeps_its_stored_fee(self):
        """A line with no snapshot keeps the order's stored packaging total."""
        product = _product('Legacy Meal', fee=ZERO)
        order, _ = self._legacy_order(product)
        order.calculate_total()
        self.assertEqual(order.packaging_fee, Decimal('12.00'))

    def test_legacy_line_does_not_use_todays_product_fee(self):
        product = _product('Oldest Meal', fee=FEE)
        order, _ = self._legacy_order(product, quantity=1, stored_fee=ZERO)
        order.calculate_total()
        self.assertEqual(
            order.packaging_fee, ZERO,
            'A legacy order must not be repriced from the current product fee',
        )


# ── 12, 13. One calculation, no double charging ──────────────────────────────

class OrderEntryConsistencyTests(TestCase):
    def test_preview_api_matches_the_order_fee(self):
        product = _product('Meal', fee=FEE)

        response = self.client.get(
            reverse('orders:packaging_fee_preview'),
            {'order_type': 'takeout',
             'items': json.dumps([{'product_id': product.pk, 'quantity': 3}])},
        )
        self.assertEqual(response.status_code, 200)
        preview_fee = response.json()['packaging_fee']

        order = _order('takeout')
        create_order_item(order, product, 'none', 3)
        order.calculate_total()

        self.assertEqual(Decimal(str(preview_fee)), order.packaging_fee)
        self.assertEqual(order.packaging_fee, Decimal('18.00'))

    def test_no_double_charge_with_multiple_lines(self):
        first = _product('Meal A', fee=FEE)
        second = _product('Meal B', fee=FEE)
        order = _order('takeout')
        create_order_item(order, first, 'none', 1)
        create_order_item(order, second, 'none', 2)
        order.calculate_total()

        expected_subtotal = sum(item.subtotal for item in order.items.all())
        self.assertEqual(order.subtotal, expected_subtotal)
        self.assertEqual(order.packaging_fee, Decimal('18.00'))
        self.assertEqual(
            order.total,
            order.subtotal + order.packaging_fee - order.discount,
        )


# ── 14. Category-level configuration is retired ──────────────────────────────

class CategoryRetirementTests(TestCase):
    def setUp(self):
        from apps.accounts.models import CustomUser
        self.admin = CustomUser.objects.create_user(
            username='fee_admin', password='pass123', role='admin',
            email=unique_email(),
        )
        self.client = Client()
        establish_otp_proof(self.client, self.admin)

    def test_category_model_has_no_packaging_field(self):
        with self.assertRaises(FieldDoesNotExist):
            Category._meta.get_field('is_packaging_required')

    def test_category_form_has_no_packaging_field(self):
        self.assertNotIn('is_packaging_required', CategoryForm().fields)
        self.assertNotIn('is_packaging_required', CategoryForm.Meta.fields)

    def test_category_create_page_shows_no_packaging_setting(self):
        response = self.client.get(reverse('menu:category_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Packaging Required')
        self.assertNotContains(response, 'is_packaging_required')

    def test_category_edit_page_shows_no_packaging_setting(self):
        category = _category('Edit Me')
        response = self.client.get(
            reverse('menu:category_edit', args=[category.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'is_packaging_required')

    def test_staff_can_edit_the_fee_on_the_product_form(self):
        category = _category('Form Meals')
        payload = {
            'category': str(category.pk),
            'name': 'Form Meal',
            'description': '',
            'price': '60.00',
            'has_sizes': '',
            'takeout_packaging_fee': '6.00',
            'is_available': 'on',
            'stock_quantity': '10',
            'low_stock_threshold': '5',
        }
        response = self.client.post(reverse('menu:product_create'), payload)
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name='Form Meal')
        self.assertEqual(product.takeout_packaging_fee, FEE)
        self.assertIn('takeout_packaging_fee', ProductForm().fields)


# ── Phase 6: packaging management is discoverable ────────────────────────────

class PackagingUiTests(TestCase):
    def setUp(self):
        from apps.accounts.models import CustomUser
        self.admin = CustomUser.objects.create_user(
            username='ui_admin', password='pass123', role='admin',
            email=unique_email(),
        )
        self.client = Client()
        establish_otp_proof(self.client, self.admin)

        self.product = _product('Configured Meal', mode='ingredient', fee=FEE)
        _recipe(self.product)
        _rule(self.product, profile=_profile(_packaging_item()),
              no_packaging=False)

    def test_config_status_page_shows_fee_and_packaging_links(self):
        response = self.client.get(
            reverse('inventory:recipe_config_status', args=[self.product.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '6.00')
        self.assertContains(
            response, reverse('inventory:packaging_rule_list'))
        self.assertContains(response, 'Add Packaging Rule')

    def test_product_edit_page_links_to_config_status(self):
        response = self.client.get(
            reverse('menu:product_edit', args=[self.product.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'takeout_packaging_fee')
        self.assertContains(
            response,
            reverse('inventory:recipe_config_status', args=[self.product.pk]),
        )

    def test_sidebar_links_to_packaging_profiles_and_rules(self):
        response = self.client.get(reverse('menu:category_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, reverse('inventory:packaging_profile_list'))
        self.assertContains(response, reverse('inventory:packaging_rule_list'))
