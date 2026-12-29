"""Searchable Product field on the Add/Edit Recipe form.

The Product control is a native <select> upgraded in place by
static/js/searchable-select.js. These tests pin the server-rendered contract
the script relies on (searchable marker, per-option name/price attributes, the
preserved empty default) and the unchanged form/backend behaviour.

The Recipe Revision form has no Product selector -- it shows the revision's
product read-only -- so it keeps its existing markup and gets no script.
"""
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product

from .forms import RecipeForm
from .models import Recipe


def _uid():
    return uuid.uuid4().hex[:12]


def _user(role):
    return get_user_model().objects.create_user(
        username=f'recipe_search_{_uid()}', password='recipe-pass', role=role,
        email=unique_email(),
    )


def _category(category_type):
    return Category.objects.create(
        name=f'Recipe Search Cat {_uid()}',
        slug=f'recipe-search-cat-{_uid()}',
        category_type=category_type,
    )


def _product(category, **overrides):
    fields = {
        'category': category,
        'name': f'Recipe Search Product {_uid()}',
        'inventory_tracking_mode': Product.INVENTORY_TRACKING_LEGACY,
        'is_active': True,
    }
    fields.update(overrides)
    return Product.objects.create(**fields)


class RecipeProductSearchFormTests(TestCase):
    def setUp(self):
        self.admin = _user('admin')
        establish_otp_proof(self.client, self.admin)
        self.drink = _category(Category.DRINK)
        self.food = _category(Category.FOOD)
        self.add_url = reverse('inventory:recipe_create')

    def test_add_form_renders_the_searchable_control_and_assets(self):
        product = _product(self.food, name='Chicken Adobo', price='95.00')
        response = self.client.get(self.add_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-searchable-select="product"')
        self.assertContains(response, 'js/searchable-select.js')
        self.assertContains(response, 'css/searchable-select.css')
        self.assertContains(response, f'data-name="{product.name}"')
        self.assertContains(response, 'data-price="₱95.00"')
        # The existing empty/default selection is still the first option.
        self.assertContains(response, '<option value="" selected>---------</option>')
        # Keep the script that rebuilds beverage sizes when a product is picked.
        self.assertContains(response, 'js/recipe-form.js')
        self.assertContains(response, 'id="recipe-product-size-flags"')

    def test_beverage_option_shows_its_first_configured_price(self):
        product = _product(
            self.drink, name='Mango Shake', price=None,
            price_medium='55.00', price_large='65.00', has_sizes=True,
        )
        response = self.client.get(self.add_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-name="{product.name}"')
        # Only the price is shown; no size label sits beside it.
        self.assertContains(response, 'data-price="₱55.00"')
        self.assertContains(response, 'Mango Shake — ₱55.00')
        self.assertNotContains(response, '₱55.00 (Medium)')
        self.assertNotContains(response, '₱None')

    def test_food_option_keeps_the_base_price(self):
        product = _product(
            self.food, name='Pancit Bihon', price='85.00',
            price_medium='100.00', has_sizes=True,
        )
        response = self.client.get(self.add_url)

        self.assertContains(response, f'data-name="{product.name}"')
        self.assertContains(response, 'data-price="₱85.00"')

    def test_size_options_carry_one_price_per_size(self):
        product = _product(
            self.drink, name='Mango Shake', price=None,
            price_medium='55.00', price_large='65.00', has_sizes=True,
        )
        form = RecipeForm()
        sizes = form.size_options[str(product.pk)]['sizes']

        self.assertEqual(
            [(entry['value'], entry['price']) for entry in sizes],
            [('medium', '₱55.00'), ('large', '₱65.00')],
        )
        # The size label is not part of the price text.
        for entry in sizes:
            self.assertNotIn('(', entry['price'])

    def test_food_size_options_keep_the_base_price_for_every_size(self):
        product = _product(
            self.food, name='Pancit Bihon', price='85.00',
            price_medium='100.00', has_sizes=True,
        )
        form = RecipeForm()
        sizes = form.size_options[str(product.pk)]['sizes']

        self.assertTrue(sizes)
        self.assertEqual({entry['price'] for entry in sizes}, {'₱85.00'})

    def test_product_field_is_still_required_and_validates_the_chosen_id(self):
        product = _product(self.food, price='80.00')
        form = RecipeForm()

        self.assertTrue(form.fields['product'].required)
        self.assertIn(product, form.fields['product'].queryset)
        self.assertEqual(
            form.fields['product'].label_from_instance(product),
            f'{product.name} — ₱80.00',
        )

        # The submitted value is still the product id, validated by the form.
        bound = RecipeForm(data={
            'product': str(product.pk),
            'size': Recipe.SIZE_NONE,
            'revision': '1',
        })
        self.assertTrue(bound.is_valid(), bound.errors.as_json())
        self.assertEqual(bound.cleaned_data['product'], product)

    def test_inactive_products_stay_out_of_the_queryset(self):
        inactive = _product(self.food, price='70.00', is_active=False)
        form = RecipeForm()
        self.assertNotIn(inactive, form.fields['product'].queryset)

    def test_revision_form_has_no_product_selector(self):
        product = _product(self.food, name='Revision Food', price='90.00')
        recipe = Recipe.objects.create(
            product=product,
            size=Recipe.SIZE_NONE,
            revision=1,
            status=Recipe.STATUS_APPROVED,
            approved_at=timezone.now(),
        )
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[recipe.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, product.name)
        self.assertNotContains(response, 'id="id_product"')
        # No Product selector, but ingredient rows are searchable.
        self.assertNotContains(response, 'data-searchable-select="product"')
        self.assertContains(response, 'data-searchable-select="ingredient"')
