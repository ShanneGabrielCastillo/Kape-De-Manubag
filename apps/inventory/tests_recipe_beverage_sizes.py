"""Beverage recipe size rules.

Covers:

  1.  Beverage with all three sizes priced.
  2.  Beverage with only Small and Large priced.
  3.  Beverage with only Medium priced.
  4.  Beverage with no separately priced sizes.
  5.  The beverage dropdown never offers Regular.
  6.  Changing the selected product changes the available sizes.
  7.  An unpriced size is rejected by backend validation.
  8.  A disabled size is rejected.
  9.  A size that belongs to another product is rejected.
 10.  The Recipe revision form follows the same rules.
 11.  Existing food recipe behaviour is unchanged.

All fixtures are synthetic. No real inventory or order data is used.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.forms import RecipeForm
from apps.inventory.models import InventoryItem, Recipe, RecipeItem
from apps.inventory.recipe_sizes import (
    BEVERAGE_REGULAR_ERROR,
    BEVERAGE_SIZE_UNAVAILABLE_ERROR,
    available_recipe_sizes,
)
from apps.inventory.services import RecipeConfigError, create_recipe_revision
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-bev-sizes-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'bevsize_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _category(category_type='drink'):
    return Category.objects.create(
        name=f'BevCat_{_uid()}', category_type=category_type,
    )


def _beverage(price='29.00', medium='39.00', large='49.00', has_sizes=True,
              category=None):
    return Product.objects.create(
        category=category or _category('drink'),
        name=f'BevProd_{_uid()}',
        price=Decimal(price),
        price_medium=None if medium is None else Decimal(medium),
        price_large=None if large is None else Decimal(large),
        has_sizes=has_sizes,
        stock_quantity=0,
    )


def _food(price='80.00', medium=None, large=None, has_sizes=False,
          category=None):
    return Product.objects.create(
        category=category or _category('food'),
        name=f'FoodProd_{_uid()}',
        price=Decimal(price),
        price_medium=None if medium is None else Decimal(medium),
        price_large=None if large is None else Decimal(large),
        has_sizes=has_sizes,
        stock_quantity=0,
    )


def _ingredient():
    return InventoryItem.objects.create(
        name=f'BevIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal('1000.000'),
    )


def _approved_beverage_recipe(product, size=Recipe.SIZE_SMALL, revision=1):
    recipe = Recipe.objects.create(
        product=product, size=size,
        status=Recipe.STATUS_APPROVED, revision=revision,
        approved_at=timezone.now(), approval_note='Synthetic',
    )
    RecipeItem.objects.create(
        recipe=recipe, inventory_item=_ingredient(),
        quantity=Decimal('10.000'),
    )
    return recipe


def _form_data(product, size, revision='1'):
    return {
        'product': product.pk,
        'size': size,
        'revision': revision,
    }


def _size_values(product):
    return [value for value, _label in available_recipe_sizes(product)]


class BeverageSizeListTests(TestCase):
    """Cases 1-6: which sizes a beverage offers."""

    def test_all_three_sizes_priced(self):
        product = _beverage(price='29.00', medium='39.00', large='49.00')

        self.assertEqual(
            available_recipe_sizes(product),
            [('small', 'Small'), ('medium', 'Medium'), ('large', 'Large')],
        )
        for size in ('small', 'medium', 'large'):
            form = RecipeForm(data=_form_data(product, size))
            self.assertTrue(form.is_valid(), form.errors)

    def test_only_small_and_large_priced(self):
        product = _beverage(price='29.00', medium=None, large='49.00')

        self.assertEqual(_size_values(product), ['small', 'large'])
        self.assertTrue(
            RecipeForm(data=_form_data(product, 'large')).is_valid(),
        )
        form = RecipeForm(data=_form_data(product, 'medium'))
        self.assertFalse(form.is_valid())
        self.assertIn(
            BEVERAGE_SIZE_UNAVAILABLE_ERROR, form.errors['size'][0],
        )

    def test_only_medium_priced(self):
        product = _beverage(price='29.00', medium='39.00', large=None)

        # Small uses the product's base price, so it stays available.
        self.assertEqual(_size_values(product), ['small', 'medium'])
        form = RecipeForm(data=_form_data(product, 'large'))
        self.assertFalse(form.is_valid())
        self.assertIn('size', form.errors)

    def test_no_separately_priced_sizes(self):
        product = _beverage(price='29.00', medium=None, large=None)

        self.assertEqual(_size_values(product), ['small'])
        for size in ('none', 'medium', 'large'):
            form = RecipeForm(data=_form_data(product, size))
            self.assertFalse(form.is_valid(), size)
            self.assertIn('size', form.errors)

    def test_beverage_dropdown_never_offers_regular(self):
        product = _beverage()
        form = RecipeForm()

        options = form.size_options[str(product.pk)]
        values = [size['value'] for size in options['sizes']]
        self.assertTrue(options['beverage'])
        self.assertNotIn('none', values)
        self.assertNotIn('hot', values)
        self.assertEqual(values, ['small', 'medium', 'large'])

    def test_food_unsized_still_offers_regular(self):
        product = _food(has_sizes=False)
        form = RecipeForm()

        options = form.size_options[str(product.pk)]
        self.assertFalse(options['beverage'])
        self.assertEqual(
            [size['value'] for size in options['sizes']], ['none'],
        )
        self.assertTrue(RecipeForm(data=_form_data(product, 'none')).is_valid())

    def test_changing_product_changes_available_sizes(self):
        full = _beverage(price='29.00', medium='39.00', large='49.00')
        small_only = _beverage(price='25.00', medium=None, large=None)
        form = RecipeForm()

        self.assertEqual(
            [s['value'] for s in form.size_options[str(full.pk)]['sizes']],
            ['small', 'medium', 'large'],
        )
        self.assertEqual(
            [s['value'] for s in form.size_options[str(small_only.pk)]['sizes']],
            ['small'],
        )
        # The page renders the map the script uses to rebuild the dropdown.
        establish_otp_proof(self.client, _user())
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'recipe-size-options')

    def test_beverage_never_uses_regular_even_if_size_variations_are_off(self):
        product = _beverage(price='29.00', medium='39.00', large='49.00',
                            has_sizes=False)

        self.assertEqual(_size_values(product), ['small'])
        form = RecipeForm(data=_form_data(product, 'none'))
        self.assertFalse(form.is_valid())
        self.assertIn(BEVERAGE_REGULAR_ERROR, form.errors['size'][0])


class BeverageBackendValidationTests(TestCase):
    """Cases 7-9 and 4: view-level rejection, nothing saved."""

    def setUp(self):
        self.owner = _user('admin')

    def test_unpriced_size_rejected_by_create_view(self):
        product = _beverage(price='29.00', medium=None, large='49.00')
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:recipe_create'), _form_data(product, 'medium'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, BEVERAGE_SIZE_UNAVAILABLE_ERROR)
        self.assertFalse(Recipe.objects.filter(product=product).exists())

    def test_regular_size_rejected_by_create_view(self):
        product = _beverage()
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:recipe_create'), _form_data(product, 'none'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, BEVERAGE_REGULAR_ERROR)
        self.assertFalse(Recipe.objects.filter(product=product).exists())

    def test_disabled_size_rejected(self):
        # Size variations are off, so the product does not sell Medium,
        # even though a Medium price is stored.
        product = _beverage(price='29.00', medium='39.00', large='49.00',
                            has_sizes=False)
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:recipe_create'), _form_data(product, 'medium'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, BEVERAGE_SIZE_UNAVAILABLE_ERROR)
        self.assertFalse(Recipe.objects.filter(product=product).exists())

    def test_size_of_another_product_rejected(self):
        own = _beverage(price='29.00', medium=None, large=None)
        other = _beverage(price='29.00', medium='39.00', large='49.00')
        establish_otp_proof(self.client, self.owner)

        # 'large' exists on `other`, not on `own`.
        response = self.client.post(
            reverse('inventory:recipe_create'), _form_data(own, 'large'),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, BEVERAGE_SIZE_UNAVAILABLE_ERROR)
        self.assertFalse(Recipe.objects.filter(product=own).exists())
        self.assertIn('large', _size_values(other))

    def test_valid_beverage_size_is_accepted(self):
        product = _beverage()
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:recipe_create'), _form_data(product, 'medium'),
        )

        self.assertEqual(response.status_code, 302)
        recipe = Recipe.objects.get(product=product)
        self.assertEqual(recipe.size, 'medium')


class BeverageRevisionRulesTests(TestCase):
    """Case 10: the editable revision form follows the same size rules."""

    def setUp(self):
        self.owner = _user('admin')

    def _revision_url(self, recipe):
        return reverse('inventory:recipe_revision_create', args=[recipe.pk])

    def test_revision_with_priced_size_is_allowed(self):
        product = _beverage(price='29.00', medium='39.00', large='49.00')
        recipe = _approved_beverage_recipe(product, size=Recipe.SIZE_MEDIUM)
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(self._revision_url(recipe))

        self.assertEqual(response.status_code, 200)
        # The size is copied from the approved revision, never re-chosen.
        self.assertContains(response, 'Medium')

    def test_revision_refused_when_size_price_was_removed(self):
        product = _beverage(price='29.00', medium='39.00', large='49.00')
        recipe = _approved_beverage_recipe(product, size=Recipe.SIZE_MEDIUM)
        Product.objects.filter(pk=product.pk).update(price_medium=None)
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(self._revision_url(recipe))

        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(Recipe.objects.filter(product=product).count(), 1)
        with self.assertRaises(RecipeConfigError):
            create_recipe_revision(recipe.pk, user=self.owner)

    def test_revision_refused_when_size_variations_are_off(self):
        product = _beverage(price='29.00', medium='39.00', large='49.00')
        recipe = _approved_beverage_recipe(product, size=Recipe.SIZE_MEDIUM)
        Product.objects.filter(pk=product.pk).update(has_sizes=False)
        establish_otp_proof(self.client, self.owner)

        with self.assertRaises(RecipeConfigError):
            create_recipe_revision(recipe.pk, user=self.owner)


class FoodRecipeBehaviourUnchangedTests(TestCase):
    """Case 11: food and meal products keep their old rules."""

    def test_unsized_food_is_pinned_to_regular(self):
        product = _food(has_sizes=False)
        form = RecipeForm(instance=None, data=_form_data(product, 'none'))

        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.size_is_fixed)
        self.assertEqual(form.cleaned_data['size'], 'none')

    def test_sized_food_keeps_all_existing_sizes(self):
        product = _food(price='80.00', medium='90.00', large='100.00',
                        has_sizes=True)

        self.assertEqual(
            _size_values(product),
            ['none', 'small', 'medium', 'large', 'hot'],
        )
        for size in ('none', 'small', 'medium', 'large', 'hot'):
            form = RecipeForm(data=_form_data(product, size))
            self.assertTrue(form.is_valid(), (size, form.errors))

    def test_food_without_size_is_still_rejected_when_sized(self):
        product = _food(price='80.00', has_sizes=True)
        form = RecipeForm(data=_form_data(product, ''))

        self.assertFalse(form.is_valid())
        self.assertIn('size', form.errors)
