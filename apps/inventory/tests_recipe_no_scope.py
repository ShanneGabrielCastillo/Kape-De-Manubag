"""Recipe Order-Type Scope is removed.

A recipe now depends only on Product + Size.  The same approved recipe serves
dine-in and takeout, revision numbers run per Product + Size, and packaging
still differs by order type.

Covers:
  1. the Recipe form has no order-type scope field;
  2. the Add Recipe page shows no order-type control;
  3. creating a recipe saves Product + Size without a scope;
  4. revision numbers follow Product + Size only (size A and size B each have
     their own sequence);
  5. resolve_plan() returns the same recipe and ingredient quantities for
     dine-in and takeout;
  6. packaging still differs between dine-in and takeout.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.forms import RecipeForm
from apps.inventory.models import (
    InventoryItem, PackagingProfile, PackagingProfileItem,
    ProductPackagingRule, Recipe, RecipeItem,
)
from apps.inventory.services import resolve_plan
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-scope-removed'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _admin():
    return User.objects.create_user(
        username=f'u_{_uid()}', password=_PASSWORD, role='admin',
        email=unique_email(),
    )


def _product(has_sizes=False):
    n = f'Prod_{_uid()}'
    return Product.objects.create(
        category=Category.objects.create(name=f'Cat_{n}', slug=f'cat-{n.lower()}'),
        name=n,
        price=Decimal('65.00'),
        has_sizes=has_sizes,
        price_medium=Decimal('75.00') if has_sizes else None,
        price_large=Decimal('85.00') if has_sizes else None,
        stock_quantity=100,
        inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
    )


def _recipe(product, size=Recipe.SIZE_NONE, status=Recipe.STATUS_DRAFT,
            revision=1):
    approved = status == Recipe.STATUS_APPROVED
    return Recipe.objects.create(
        product=product, size=size, status=status, revision=revision,
        approved_at=timezone.now() if approved else None,
        approval_note='Synthetic' if approved else '',
    )


def _ingredient(name=None, on_hand='1000.000'):
    return InventoryItem.objects.create(
        name=name or f'Ing_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal(on_hand),
    )


class RecipeScopeRemovedFormTests(TestCase):
    """The form and pages no longer expose an order type."""

    def test_form_has_no_scope_field(self):
        form = RecipeForm()
        self.assertNotIn('order_type_scope', form.fields)

    def test_form_fields_are_product_and_size(self):
        form = RecipeForm()
        self.assertEqual(set(form.fields), {'product', 'size'})

    def test_duplicate_guard_data_has_no_scope_payload(self):
        form = RecipeForm()
        data = form.duplicate_guard_data
        self.assertNotIn('validScopes', data)
        self.assertNotIn('scopeLabels', data)
        self.assertNotIn('defaultScope', data)
        self.assertNotIn('defaultScope', form.revision_data)

    def test_add_page_has_no_order_type_control(self):
        establish_otp_proof(self.client, _admin())
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Order-Type Scope')
        self.assertNotContains(response, 'order_type_scope')
        self.assertNotContains(response, 'recipe-scope-note')

    def test_create_saves_product_and_size(self):
        establish_otp_proof(self.client, _admin())
        product = _product()
        response = self.client.post(reverse('inventory:recipe_create'), {
            'product': product.pk,
        })
        recipe = Recipe.objects.get(product=product)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(recipe.size, Recipe.SIZE_NONE)


class RecipeScopeRemovedRevisionTests(TestCase):
    """Revision numbers follow Product + Size."""

    def setUp(self):
        establish_otp_proof(self.client, _admin())

    def test_revisions_follow_product_and_size(self):
        product = _product(has_sizes=True)
        ingredient = _ingredient()
        small = _recipe(product, size=Recipe.SIZE_SMALL,
                        status=Recipe.STATUS_APPROVED, revision=1)
        RecipeItem.objects.create(
            recipe=small, inventory_item=ingredient, quantity=Decimal('10.000'),
        )
        large = _recipe(product, size=Recipe.SIZE_LARGE,
                        status=Recipe.STATUS_APPROVED, revision=1)
        RecipeItem.objects.create(
            recipe=large, inventory_item=ingredient, quantity=Decimal('20.000'),
        )

        # No formset fields: the revision copies the source lines unchanged.
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[small.pk]), {},
        )
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[large.pk]), {},
        )

        self.assertTrue(
            Recipe.objects.filter(product=product, size=Recipe.SIZE_SMALL,
                                  revision=2).exists())
        self.assertTrue(
            Recipe.objects.filter(product=product, size=Recipe.SIZE_LARGE,
                                  revision=2).exists())
        # No scope column remains, and no third revision was made.
        self.assertEqual(Recipe.objects.filter(product=product).count(), 4)
        self.assertNotIn('order_type_scope',
                         [field.name for field in Recipe._meta.fields])


class SameRecipeForBothOrderTypesTests(TestCase):
    """Dine-in and takeout resolve the same recipe; packaging still differs."""

    def setUp(self):
        self.product = _product()
        self.ingredient = _ingredient(name=f'SameRecIng_{_uid()}')
        self.recipe = _recipe(self.product, status=Recipe.STATUS_APPROVED)
        RecipeItem.objects.create(
            recipe=self.recipe, inventory_item=self.ingredient,
            quantity=Decimal('15.000'),
        )

        self.packaging = InventoryItem.objects.create(
            name=f'Cup_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_PACKAGING,
            base_unit=InventoryItem.BASE_UNIT_PCS,
            on_hand_quantity=Decimal('500.000'),
        )
        profile = PackagingProfile.objects.create(
            name=f'Takeout Cup Set {_uid()}', status=PackagingProfile.STATUS_APPROVED,
            revision=1, approved_at=timezone.now(), approval_note='Synthetic',
        )
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=self.packaging,
            quantity=Decimal('1.000'),
        )
        ProductPackagingRule.objects.create(
            product=self.product, size=Recipe.SIZE_NONE,
            order_type=ProductPackagingRule.ORDER_TYPE_DINE_IN,
            no_packaging=True,
        )
        ProductPackagingRule.objects.create(
            product=self.product, size=Recipe.SIZE_NONE,
            order_type=ProductPackagingRule.ORDER_TYPE_TAKEOUT,
            profile=profile, no_packaging=False,
        )

    def test_both_order_types_use_the_same_recipe(self):
        dine_in = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'dine_in')
        takeout = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'takeout')
        self.assertEqual(dine_in.recipe.pk, self.recipe.pk)
        self.assertEqual(takeout.recipe.pk, self.recipe.pk)

    def test_both_order_types_use_the_same_ingredient_quantities(self):
        dine_in = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'dine_in')
        takeout = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'takeout')
        dine_recipe = [
            (c.inventory_item.pk, c.quantity_per_unit)
            for c in dine_in.components if c.inventory_item.pk == self.ingredient.pk
        ]
        take_recipe = [
            (c.inventory_item.pk, c.quantity_per_unit)
            for c in takeout.components if c.inventory_item.pk == self.ingredient.pk
        ]
        self.assertEqual(dine_recipe, take_recipe)
        self.assertEqual(dine_recipe[0][1], Decimal('15.000'))

    def test_packaging_still_differs_by_order_type(self):
        dine_in = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'dine_in')
        takeout = resolve_plan(self.product.pk, Recipe.SIZE_NONE, 'takeout')
        dine_pack = [c for c in dine_in.components
                     if c.inventory_item.pk == self.packaging.pk]
        take_pack = [c for c in takeout.components
                     if c.inventory_item.pk == self.packaging.pk]
        self.assertEqual(dine_pack, [])
        self.assertEqual(len(take_pack), 1)
        self.assertEqual(take_pack[0].quantity_per_unit, Decimal('1.000'))
