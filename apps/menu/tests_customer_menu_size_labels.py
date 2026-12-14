"""Customer menu beverage size labels.

The public menu card renders a size dropdown from the product's configured
prices. For a Beverage/Drink product the base price (``Product.price``) is the
Small size, so the option must read "Small" -- never "Regular". Food/meal
products keep their existing Regular/Medium/Large labels.

Covered:
  1. Drink with Small + Medium + Large shows exactly those labels.
  2. Drink without a Small price shows no Small (and no Regular) option.
  3. Drink with only a Medium price shows only Medium.
  4. Food keeps Regular/Medium/Large and never shows Small.
  5. The card's initial price/size match the first configured size.
"""
import re
import uuid

from django.test import TestCase
from django.urls import reverse

from apps.menu.models import Category, Product


def _uid():
    return uuid.uuid4().hex[:12]


def _category(category_type, name=None):
    return Category.objects.create(
        name=name or f'Menu Label Cat {_uid()}',
        slug=f'menu-label-cat-{_uid()}',
        category_type=category_type,
    )


def _product(category, **overrides):
    fields = {
        'category': category,
        'name': f'Menu Label {_uid()}',
        'is_available': True,
        'is_active': True,
        # Legacy tracking keeps the add-to-cart form (and its hidden size
        # input) rendered; ingredient products default to out of stock in
        # these fixtures because no ingredient plan exists.
        'inventory_tracking_mode': Product.INVENTORY_TRACKING_LEGACY,
    }
    fields.update(overrides)
    return Product.objects.create(**fields)


def _size_options(response, product):
    """Map of size value -> option text for one product's card selector."""
    html = response.content.decode()
    match = re.search(
        r'<select[^>]*id="size-select-%d"[^>]*>(.*?)</select>' % product.pk,
        html,
        re.S,
    )
    if match is None:
        return None
    return dict(re.findall(r'<option value="([^"]+)">([^<]*)</option>',
                           match.group(1)))


def _hidden_size(response, product):
    html = response.content.decode()
    match = re.search(
        r'<input[^>]*id="size-input-%d"[^>]*value="([^"]*)"' % product.pk,
        html,
    )
    return match.group(1) if match else None


def _displayed_price(response, product):
    html = response.content.decode()
    match = re.search(
        r'<span class="product-price" id="price-%d">([^<]*)</span>' % product.pk,
        html,
    )
    return match.group(1) if match else None


class CustomerMenuSizeLabelTests(TestCase):
    def setUp(self):
        self.drink_cat = _category(Category.DRINK)
        self.food_cat = _category(Category.FOOD)

    def _menu(self):
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        return response

    def test_drink_shows_small_medium_large_never_regular(self):
        product = _product(
            self.drink_cat, price='45.00', price_medium='55.00',
            price_large='65.00', has_sizes=True,
        )
        options = _size_options(self._menu(), product)
        self.assertIsNotNone(options)
        self.assertEqual(
            options,
            {
                'none': 'Small — ₱45.00',
                'medium': 'Medium — ₱55.00',
                'large': 'Large — ₱65.00',
            },
        )
        self.assertNotIn('Regular', ' '.join(options.values()))

    def test_drink_without_small_hides_small_and_regular(self):
        product = _product(
            self.drink_cat, price=None, price_medium='55.00',
            price_large='65.00', has_sizes=True,
        )
        response = self._menu()
        options = _size_options(response, product)
        self.assertEqual(options, {
            'medium': 'Medium — ₱55.00',
            'large': 'Large — ₱65.00',
        })
        self.assertNotIn('Regular', ' '.join(options.values()))
        self.assertNotIn('Small — ', ' '.join(options.values()))
        # The card defaults to the first configured size, not a missing Small.
        self.assertEqual(_hidden_size(response, product), 'medium')
        self.assertEqual(_displayed_price(response, product), '₱55.00')

    def test_drink_with_only_medium_shows_only_medium(self):
        product = _product(
            self.drink_cat, price=None, price_medium='55.00',
            price_large=None, has_sizes=True,
        )
        options = _size_options(self._menu(), product)
        self.assertEqual(options, {'medium': 'Medium — ₱55.00'})

    def test_drink_with_small_only_shows_only_small(self):
        product = _product(
            self.drink_cat, price='45.00', price_medium=None,
            price_large=None, has_sizes=True,
        )
        response = self._menu()
        options = _size_options(response, product)
        self.assertEqual(options, {'none': 'Small — ₱45.00'})
        self.assertEqual(_hidden_size(response, product), 'none')
        self.assertEqual(_displayed_price(response, product), '₱45.00')

    def test_food_keeps_regular_medium_large_labels(self):
        product = _product(
            self.food_cat, price='80.00', price_medium='90.00',
            price_large='100.00', has_sizes=True,
        )
        options = _size_options(self._menu(), product)
        self.assertEqual(options, {
            'none': 'Regular — ₱80.00',
            'medium': 'Medium — ₱90.00',
            'large': 'Large — ₱100.00',
        })
        self.assertNotIn('Small', ' '.join(options.values()))

    def test_food_without_sizes_has_no_selector_or_regular_label(self):
        product = _product(self.food_cat, price='80.00', has_sizes=False)
        response = self._menu()
        self.assertIsNone(_size_options(response, product))
        self.assertEqual(_displayed_price(response, product), '₱80.00')
