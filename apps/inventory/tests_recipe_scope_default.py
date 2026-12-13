"""
tests_recipe_scope_default.py
=============================
Default Order-Type Scope on the Add/Edit Recipe form.

A new recipe must start on "All order types" (Recipe.SCOPE_ALL) instead of the
blank option. An existing recipe must keep the scope it already has.

Covers:
  1. unbound new form: scope initial is SCOPE_ALL
  2. edit form: saved scope (dine-in) is kept, not replaced by SCOPE_ALL
  3. Add Recipe page renders All order types as the selected option
  4. choices still offer All order types, Dine-in only and Takeout only
  5. create with the default value saves "all"
  6. create with an explicit scope (dine_in / takeout) saves that value
  7. edit keeps a saved non-default scope
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.inventory.forms import RecipeForm
from apps.inventory.models import Recipe
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-scope-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _admin():
    return User.objects.create_user(
        username=f'u_{_uid()}', password=_PASSWORD, role='admin',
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


def _recipe(product, size=Recipe.SIZE_NONE, scope=Recipe.SCOPE_ALL, revision=1):
    return Recipe.objects.create(
        product=product, size=size, order_type_scope=scope,
        status=Recipe.STATUS_DRAFT, revision=revision,
    )


class RecipeScopeFormTests(TestCase):
    """Form-level default and preservation (no HTTP)."""

    def test_new_form_defaults_to_all(self):
        form = RecipeForm()
        self.assertEqual(
            form.fields['order_type_scope'].initial, Recipe.SCOPE_ALL,
        )
        self.assertEqual(form.initial['order_type_scope'], Recipe.SCOPE_ALL)

    def test_edit_form_keeps_saved_scope(self):
        recipe = _recipe(_product(), scope=Recipe.SCOPE_DINE_IN)
        form = RecipeForm(instance=recipe)
        self.assertEqual(
            form.initial['order_type_scope'], Recipe.SCOPE_DINE_IN,
        )

    def test_choices_are_unchanged(self):
        form = RecipeForm()
        choices = dict(form.fields['order_type_scope'].choices)
        self.assertEqual(choices[Recipe.SCOPE_ALL], 'All order types')
        self.assertEqual(choices[Recipe.SCOPE_DINE_IN], 'Dine-in only')
        self.assertEqual(choices[Recipe.SCOPE_TAKEOUT], 'Takeout only')


class RecipeScopeViewTests(TestCase):
    """recipe_create and recipe_edit."""

    def setUp(self):
        self.client.force_login(_admin())

    def test_add_page_selects_all(self):
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="all" selected')

    def test_create_with_default_scope_saves_all(self):
        product = _product()
        response = self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        recipe = Recipe.objects.get(product=product)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(recipe.order_type_scope, Recipe.SCOPE_ALL)

    def test_create_with_explicit_scope_saves_that_value(self):
        for scope in (Recipe.SCOPE_DINE_IN, Recipe.SCOPE_TAKEOUT):
            product = _product()
            self.client.post(reverse('inventory:recipe_create'), {
                'product':          product.pk,
                'order_type_scope': scope,
                'revision':         1,
            })
            self.assertEqual(
                Recipe.objects.get(product=product).order_type_scope, scope,
            )

    def test_edit_page_keeps_saved_scope_selected(self):
        recipe = _recipe(_product(), scope=Recipe.SCOPE_TAKEOUT)
        response = self.client.get(
            reverse('inventory:recipe_edit', args=[recipe.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'value="all" selected')
        self.assertContains(response, 'value="takeout" selected')

    def test_edit_keeps_saved_scope_when_unchanged(self):
        recipe = _recipe(_product(), scope=Recipe.SCOPE_DINE_IN)
        response = self.client.post(
            reverse('inventory:recipe_edit', args=[recipe.pk]),
            {
                'product':          recipe.product_id,
                'order_type_scope': Recipe.SCOPE_DINE_IN,
                'revision':         recipe.revision,
            },
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        recipe.refresh_from_db()
        self.assertEqual(recipe.order_type_scope, Recipe.SCOPE_DINE_IN)
