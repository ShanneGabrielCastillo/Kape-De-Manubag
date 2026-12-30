"""Category-based Hot Price tests.

The Hot Price field is a drinks-only variant. The source of truth is the
existing ``Category.category_type`` classification (Food / Meal, Drink /
Beverage, Other) — no new field and no hardcoded category IDs.

Covers:
  1. Create Food/Meal product — hot price hidden, never saved.
  2. Create Drink product — hot price visible and saved.
  3. Switching categories in the form (server-rendered state follows the
     submitted category).
  4. Switching Drink → Food/Meal discards the submitted hot price.
  5. Edit an existing drink — saved hot price stays visible and intact.
  6. Edit an existing food product (legacy hot value) — field hidden and the
     invalid value cleared.
  7. Manipulated POST with a hot price for a Food/Meal product is prevented.
  8. Size-based pricing (medium / large) is unaffected.
"""
import json
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.forms import ProductForm
from apps.menu.models import Category, Product


def _uid():
    return uuid.uuid4().hex[:12]


def _admin_user():
    return get_user_model().objects.create_user(
        username=f'hotprice_admin_{_uid()}', password='hotprice-pass',
        role='admin',
        email=unique_email(),
    )


def _category(category_type, name=None):
    return Category.objects.create(
        name=name or f'HotPrice Cat {_uid()}',
        slug=f'hotprice-cat-{_uid()}',
        category_type=category_type,
    )


class HotPriceVisibilityTests(TestCase):
    def setUp(self):
        self.admin = _admin_user()
        establish_otp_proof(self.client, self.admin)
        self.food = _category(Category.FOOD)
        self.drink = _category(Category.DRINK)

    def _payload(self, category, name, **overrides):
        payload = {
            'category': category.pk,
            'name': name,
            'description': '',
            'price': '50.00',
            'price_medium': '',
            'price_large': '',
            'price_hot': '',
            'has_sizes': '',
            'is_available': 'on',
            'is_featured': '',
            'stock_quantity': '10',
            'low_stock_threshold': '5',
        }
        payload.update(overrides)
        return payload

    def _is_hot_group_visible(self, html):
        """True when the hot price group is rendered without [hidden]."""
        start = html.index('id="pf-price-hot-group"')
        div_start = html.rfind('<div', 0, start)
        tag = html[div_start:html.index('>', start)]
        return 'hidden' not in tag

    # ── Form page state ──────────────────────────────────────────────────────

    def test_create_page_hides_hot_price_by_default(self):
        response = self.client.get(reverse('menu:product_create'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self._is_hot_group_visible(response.content.decode()))

    def test_create_page_has_no_literal_template_comment(self):
        """Template comments must never be rendered as page text.

        ``{# ... #}`` is single-line only in Django; a multi-line one is not
        a comment and leaks into the HTML. This guards that regression.
        """
        html = self.client.get(reverse('menu:product_create')).content.decode()
        self.assertNotIn('{#', html)
        self.assertNotIn('Hot price — drinks only', html)

    def test_failed_post_preserves_entered_values(self):
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, '',  # missing name -> failed validation
                description='Kept description', price='45.75',
                price_hot='55.25',
            ),
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('Kept description', html)
        self.assertIn('value="45.75"', html)
        self.assertIn('value="55.25"', html)

    def test_create_page_exposes_category_type_map(self):
        response = self.client.get(reverse('menu:product_create'))
        html = response.content.decode()
        start = html.index('data-category-types="')
        raw = html[start + len('data-category-types="'):]
        raw = raw[:raw.index('"')]
        mapping = json.loads(raw.replace('&quot;', '"'))
        self.assertEqual(mapping[str(self.food.pk)], Category.FOOD)
        self.assertEqual(mapping[str(self.drink.pk)], Category.DRINK)

    def test_failed_post_shows_hot_price_for_selected_drink(self):
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(self.drink, ''),  # missing name -> invalid
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._is_hot_group_visible(response.content.decode()))

    def test_edit_page_shows_saved_hot_price_for_drink(self):
        product = Product.objects.create(
            category=self.drink, name=f'Hot Drink {_uid()}',
            price='50.00', price_hot='60.00',
        )
        response = self.client.get(
            reverse('menu:product_edit', args=[product.pk]))
        html = response.content.decode()
        self.assertTrue(self._is_hot_group_visible(html))
        self.assertIn('value="60.00"', html)

    def test_edit_page_hides_hot_price_for_food(self):
        product = Product.objects.create(
            category=self.food, name=f'Meal {_uid()}', price='80.00',
        )
        response = self.client.get(
            reverse('menu:product_edit', args=[product.pk]))
        self.assertFalse(self._is_hot_group_visible(response.content.decode()))

    # ── Create ───────────────────────────────────────────────────────────────

    def test_create_drink_saves_hot_price(self):
        name = f'Hot Latte {_uid()}'
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(self.drink, name, price_hot='65.00'),
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name=name)
        self.assertEqual(str(product.price_hot), '65.00')

    def test_create_food_never_saves_hot_price(self):
        name = f'Rice Meal {_uid()}'
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(self.food, name, price_hot='65.00'),
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name=name)
        self.assertIsNone(product.price_hot)

    def test_create_other_type_never_saves_hot_price(self):
        other = _category(Category.OTHER)
        name = f'Other {_uid()}'
        self.client.post(
            reverse('menu:product_create'),
            self._payload(other, name, price_hot='65.00'),
        )
        self.assertIsNone(Product.objects.get(name=name).price_hot)

    # ── Edit / category switch ───────────────────────────────────────────────

    def test_edit_drink_keeps_hot_price(self):
        product = Product.objects.create(
            category=self.drink, name=f'Drink Keep {_uid()}',
            price='50.00', price_hot='60.00',
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.drink, product.name, price_hot='70.00'),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(str(product.price_hot), '70.00')

    def test_switch_drink_to_food_discards_hot_price(self):
        product = Product.objects.create(
            category=self.drink, name=f'Switched {_uid()}',
            price='50.00', price_hot='60.00',
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.food, product.name, price_hot='60.00'),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.category_id, self.food.pk)
        self.assertIsNone(product.price_hot)

    def test_switch_food_to_drink_accepts_hot_price(self):
        product = Product.objects.create(
            category=self.food, name=f'Better Hot {_uid()}', price='50.00',
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.drink, product.name, price_hot='58.00'),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.category_id, self.drink.pk)
        self.assertEqual(str(product.price_hot), '58.00')

    def test_manipulated_food_post_cannot_store_hot_price(self):
        product = Product.objects.create(
            category=self.food, name=f'Manipulated {_uid()}', price='50.00',
        )
        self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.food, product.name, price_hot='999.00'),
        )
        product.refresh_from_db()
        self.assertIsNone(product.price_hot)

    def test_direct_form_validation_discards_hot_price_for_food(self):
        form = ProductForm(data={
            'category': self.food.pk,
            'name': f'Direct Form {_uid()}',
            'price': '20.00',
            'price_hot': '99.00',
            'is_available': 'on',
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data['price_hot'])

    # ── Size pricing unaffected ──────────────────────────────────────────────

    def test_drink_size_prices_still_saved(self):
        name = f'Sized Drink {_uid()}'
        self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, name, price='50.00', price_medium='55.00',
                price_large='60.00', price_hot='65.00', has_sizes='on',
            ),
        )
        product = Product.objects.get(name=name)
        self.assertTrue(product.has_sizes)
        self.assertEqual(str(product.price_medium), '55.00')
        self.assertEqual(str(product.price_large), '60.00')
        self.assertEqual(str(product.price_hot), '65.00')

    def test_food_size_prices_still_saved_without_hot(self):
        name = f'Sized Meal {_uid()}'
        self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.food, name, price='80.00', price_medium='90.00',
                price_large='100.00', price_hot='95.00', has_sizes='on',
            ),
        )
        product = Product.objects.get(name=name)
        self.assertTrue(product.has_sizes)
        self.assertEqual(str(product.price_medium), '90.00')
        self.assertEqual(str(product.price_large), '100.00')
        self.assertIsNone(product.price_hot)
