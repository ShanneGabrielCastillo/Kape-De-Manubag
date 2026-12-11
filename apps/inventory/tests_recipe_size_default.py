"""
tests_recipe_size_default.py
============================
Automatic Regular-size assignment on the Add/Edit Recipe form.

A product without size variations (Product.has_sizes=False) has exactly one
recipe scope: the canonical Regular size (Recipe.SIZE_NONE = 'none'). The form
must not require — or let the user pick — a size for such a product, while
products with sizes keep the existing dropdown and validation.

Covers:

  Form behaviour
  ──────────────
  1.  unsized product: no size required, resolves to Recipe.SIZE_NONE
  2.  unsized product: a submitted size is normalised to Regular
  3.  unsized product: size_is_fixed / product_size_flags expose the toggle
  4.  sized product: size still required
  5.  sized product: submitted size preserved

  Create view
  ───────────
  6.  POST without a size creates a Regular recipe for an unsized product
  7.  POST with a hand-crafted size normalises to Regular for an unsized product
  8.  POST for a sized product saves the chosen size
  9.  POST for a sized product without a size is rejected
  10. duplicate revision is still rejected (uniqueness unchanged)

  Edit view
  ─────────
  11. unsized product: page renders "Regular (Default)" and hides the dropdown
  12. sized product: page keeps the dropdown visible
  13. changing an unsized draft to a sized product requires a size
  14. changing a sized draft to an unsized product saves Regular

All tests use synthetic fixtures.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.inventory.forms import RecipeForm
from apps.inventory.models import Recipe
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-size-pass'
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


class RecipeFormSizeTests(TestCase):
    """Form-level rules (no HTTP)."""

    def test_unsized_product_does_not_require_size(self):
        product = _product(has_sizes=False)
        form = RecipeForm(data={
            'product': product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision': 1,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['size'], Recipe.SIZE_NONE)
        recipe = form.save()
        self.assertEqual(recipe.size, Recipe.SIZE_NONE)

    def test_unsized_product_normalises_submitted_size(self):
        product = _product(has_sizes=False)
        form = RecipeForm(data={
            'product': product.pk,
            'size': Recipe.SIZE_LARGE,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision': 1,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['size'], Recipe.SIZE_NONE)

    def test_size_control_helpers_for_unsized_product(self):
        product = _product(has_sizes=False)
        form = RecipeForm(initial={'product': product.pk})
        self.assertFalse(form.product_has_sizes)
        self.assertTrue(form.size_is_fixed)
        self.assertFalse(form.fields['size'].required)
        self.assertEqual(form.fields['size'].initial, Recipe.SIZE_NONE)
        self.assertIs(form.product_size_flags[str(product.pk)], False)

    def test_sized_product_still_requires_size(self):
        product = _product(has_sizes=True)
        form = RecipeForm(data={
            'product': product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision': 1,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('size', form.errors)
        self.assertTrue(form.fields['size'].required)
        self.assertFalse(form.size_is_fixed)
        self.assertIs(form.product_size_flags[str(product.pk)], True)

    def test_sized_product_preserves_submitted_size(self):
        product = _product(has_sizes=True)
        form = RecipeForm(data={
            'product': product.pk,
            'size': Recipe.SIZE_LARGE,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision': 1,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['size'], Recipe.SIZE_LARGE)

    def test_no_product_selected_leaves_size_control_normal(self):
        form = RecipeForm()
        self.assertIsNone(form.product_has_sizes)
        self.assertFalse(form.size_is_fixed)
        self.assertTrue(form.fields['size'].required)


class RecipeCreateSizeTests(TestCase):
    """recipe_create view."""

    def setUp(self):
        self.client.force_login(_admin())

    def test_create_without_size_for_unsized_product(self):
        product = _product(has_sizes=False)
        response = self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        recipe = Recipe.objects.get(product=product)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(recipe.size, Recipe.SIZE_NONE)

    def test_create_with_crafted_size_is_normalised(self):
        product = _product(has_sizes=False)
        self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'size':             Recipe.SIZE_HOT,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        self.assertEqual(
            Recipe.objects.get(product=product).size, Recipe.SIZE_NONE,
        )

    def test_create_for_sized_product_keeps_chosen_size(self):
        product = _product(has_sizes=True)
        self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'size':             Recipe.SIZE_MEDIUM,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        self.assertEqual(
            Recipe.objects.get(product=product).size, Recipe.SIZE_MEDIUM,
        )

    def test_create_for_sized_product_without_size_rejected(self):
        product = _product(has_sizes=True)
        response = self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('size', response.context['form'].errors)
        self.assertFalse(Recipe.objects.filter(product=product).exists())

    def test_duplicate_revision_still_rejected_for_unsized_product(self):
        product = _product(has_sizes=False)
        _recipe(product, revision=1)
        response = self.client.post(reverse('inventory:recipe_create'), {
            'product':          product.pk,
            'order_type_scope': Recipe.SCOPE_ALL,
            'revision':         1,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Recipe.objects.filter(product=product).count(), 1)


class RecipeEditSizeTests(TestCase):
    """recipe_edit view rendering and product switching."""

    def setUp(self):
        self.client.force_login(_admin())

    def test_unsized_recipe_page_shows_regular_and_hides_dropdown(self):
        recipe = _recipe(_product(has_sizes=False))
        response = self.client.get(
            reverse('inventory:recipe_edit', args=[recipe.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Regular (Default)')
        self.assertContains(response, 'id="recipe-size-select-wrap" hidden')
        self.assertContains(response, 'recipe-product-size-flags')
        # Regular is pre-selected in the (hidden) select.
        self.assertEqual(
            response.context['form'].initial['size'], Recipe.SIZE_NONE,
        )

    def test_sized_recipe_page_keeps_dropdown(self):
        recipe = _recipe(_product(has_sizes=True), size=Recipe.SIZE_LARGE)
        response = self.client.get(
            reverse('inventory:recipe_edit', args=[recipe.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="recipe-size-select-wrap" hidden')
        self.assertContains(response, 'id="recipe-size-select-wrap"')

    def test_switching_unsized_to_sized_requires_size(self):
        draft = _recipe(_product(has_sizes=False))
        original_product_id = draft.product_id
        sized = _product(has_sizes=True)
        response = self.client.post(
            reverse('inventory:recipe_edit', args=[draft.pk]),
            {
                'product':          sized.pk,
                'order_type_scope': Recipe.SCOPE_ALL,
                'revision':         draft.revision,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('size', response.context['form'].errors)
        draft.refresh_from_db()
        self.assertEqual(draft.product_id, original_product_id)

    def test_switching_sized_to_unsized_saves_regular(self):
        unsized = _product(has_sizes=False)
        draft = _recipe(_product(has_sizes=True), size=Recipe.SIZE_LARGE)
        response = self.client.post(
            reverse('inventory:recipe_edit', args=[draft.pk]),
            {
                'product':          unsized.pk,
                'order_type_scope': Recipe.SCOPE_ALL,
                'revision':         draft.revision,
            },
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[draft.pk]),
        )
        draft.refresh_from_db()
        self.assertEqual(draft.product_id, unsized.pk)
        self.assertEqual(draft.size, Recipe.SIZE_NONE)
