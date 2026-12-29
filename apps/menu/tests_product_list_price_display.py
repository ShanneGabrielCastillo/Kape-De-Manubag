"""Product Management listing price display.

Beverages may not price a Small size while pricing Medium/Large, so the
Products listing must fall back in Small -> Medium -> Large order instead of
rendering ``₱None``. Food/meal products keep their existing base-price
display. The price is shown without a size label.

Covered:
  1. Drink with blank Small shows the Medium price.
  2. Drink with blank Small and Medium shows the Large price.
  3. Drink with a Small price shows it.
  4. Food keeps its existing base-price display.
  5. A product with no configured price shows a clear placeholder.
  6. The desktop cell and the mobile card's data-price agree.
  7. No price carries a size label.
"""
import re
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product


def _uid():
    return uuid.uuid4().hex[:12]


def _admin_user():
    return get_user_model().objects.create_user(
        username=f'plist_admin_{_uid()}', password='plist-pass',
        role='admin',
        email=unique_email(),
    )


def _category(category_type):
    return Category.objects.create(
        name=f'PList Cat {_uid()}',
        slug=f'plist-cat-{_uid()}',
        category_type=category_type,
    )


def _product(category, **overrides):
    fields = {
        'category': category,
        'name': f'PList Product {_uid()}',
        'inventory_tracking_mode': Product.INVENTORY_TRACKING_LEGACY,
    }
    fields.update(overrides)
    return Product.objects.create(**fields)


class ProductListPriceDisplayTests(TestCase):
    def setUp(self):
        self.admin = _admin_user()
        establish_otp_proof(self.client, self.admin)
        self.drink = _category(Category.DRINK)
        self.food = _category(Category.FOOD)

    def _listing(self):
        response = self.client.get(reverse('menu:product_list'))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _row(self, html, product):
        match = re.search(
            r'<tr[^>]*data-product-id="%d".*?</tr>' % product.pk,
            html,
            re.S,
        )
        self.assertIsNotNone(match, f'row for product {product.pk} not found')
        return match.group(0)

    def _price_cell(self, html, product):
        row = self._row(html, product)
        match = re.search(
            r'<td style="font-weight:700;color:var\(--caramel\)">([^<]*)</td>',
            row,
        )
        self.assertIsNotNone(match, 'price cell not found')
        return match.group(1)

    def _data_price(self, html, product):
        row = self._row(html, product)
        match = re.search(r'data-price="([^"]*)"', row)
        self.assertIsNotNone(match, 'data-price not found')
        return match.group(1)

    def test_drink_blank_small_shows_medium_price(self):
        product = _product(
            self.drink, price=None, price_medium='55.00',
            price_large='65.00', has_sizes=True,
        )
        html = self._listing()
        self.assertEqual(self._price_cell(html, product), '₱55.00')
        self.assertEqual(self._data_price(html, product), '₱55.00')
        self.assertNotIn('(Medium)', html)
        self.assertNotIn('₱None', html)

    def test_drink_blank_small_and_medium_shows_large_price(self):
        product = _product(
            self.drink, price=None, price_medium=None,
            price_large='65.00', has_sizes=True,
        )
        html = self._listing()
        self.assertEqual(self._price_cell(html, product), '₱65.00')
        self.assertNotIn('(Large)', html)
        self.assertNotIn('₱None', html)

    def test_drink_with_small_price_shows_it_unlabelled(self):
        product = _product(
            self.drink, price='45.00', price_medium='55.00',
            price_large='65.00', has_sizes=True,
        )
        html = self._listing()
        self.assertEqual(self._price_cell(html, product), '₱45.00')
        self.assertNotIn('(Small)', self._price_cell(html, product))

    def test_price_column_never_shows_a_size_label(self):
        products = [
            _product(self.drink, price=None, price_medium='55.00',
                     price_large='65.00', has_sizes=True),
            _product(self.drink, price=None, price_medium=None,
                     price_large='75.00', has_sizes=True),
            _product(self.drink, price='45.00', price_medium='55.00',
                     price_large='65.00', has_sizes=True),
            _product(self.food, price='80.00', has_sizes=True),
        ]
        html = self._listing()
        for product in products:
            cell = self._price_cell(html, product)
            for label in ('Small', 'Medium', 'Large', 'Regular'):
                self.assertNotIn(f'({label})', cell)
            self.assertNotIn('(', cell)

    def test_food_price_display_is_unchanged(self):
        product = _product(
            self.food, price='80.00', price_medium='90.00',
            price_large='100.00', has_sizes=True,
        )
        html = self._listing()
        self.assertEqual(self._price_cell(html, product), '₱80.00')
        self.assertEqual(self._data_price(html, product), '₱80.00')

    def test_product_without_any_price_shows_placeholder(self):
        product = _product(
            self.drink, price=None, price_medium=None,
            price_large=None, has_sizes=True,
        )
        html = self._listing()
        self.assertEqual(self._price_cell(html, product), 'No price set')
        self.assertEqual(self._data_price(html, product), 'No price set')
        self.assertNotIn('₱None', html)

    def test_listing_price_helper_matches_template(self):
        drink = _product(
            self.drink, price=None, price_medium='55.00',
            price_large='65.00', has_sizes=True,
        )
        self.assertEqual(drink.listing_price, ('Medium', drink.price_medium))
        self.assertEqual(drink.listing_price_display, '₱55.00')
        food = _product(self.food, price='80.00')
        self.assertEqual(food.listing_price, (None, food.price))
        self.assertEqual(food.listing_price_display, '₱80.00')
