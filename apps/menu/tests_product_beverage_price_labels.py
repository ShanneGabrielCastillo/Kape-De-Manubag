"""Product form beverage price labels.

Beverages are priced by size: ``Product.price`` is the Small price,
``Product.price_medium`` the Medium price and ``Product.price_large`` the
Large price -- the same mapping ``apps.inventory.recipe_sizes`` enforces for
recipes. Food/meal products keep the existing "Regular Price" labels.

Covers:
  1. Create page label defaults (no category selected).
  2. Edit page labels for a drink and for a food product.
  3. Failed POST keeps the labels for the submitted category.
  4. Switching categories on save keeps the price-to-field mapping intact.
  5. Beverage validation: Small optional, Medium required while sizes are
     enabled, Large optional, and no price substitution.
  6. Recipe size availability follows the beverage's configured prices.
"""
import re
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.recipe_sizes import available_recipe_sizes
from apps.menu.models import Category, Product


def _uid():
    return uuid.uuid4().hex[:12]


def _admin_user():
    return get_user_model().objects.create_user(
        username=f'bevlabel_admin_{_uid()}', password='bevlabel-pass',
        role='admin',
        email=unique_email(),
    )


def _category(category_type):
    return Category.objects.create(
        name=f'BevLabel Cat {_uid()}',
        slug=f'bevlabel-cat-{_uid()}',
        category_type=category_type,
    )


class BeveragePriceLabelTests(TestCase):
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

    def test_create_page_defaults_to_regular_label(self):
        html = self.client.get(reverse('menu:product_create')).content.decode()
        self.assertIn('>Regular Price</span>', html)
        self.assertNotIn('>Small Price</span>', html)

    def test_edit_drink_page_uses_small_medium_large_labels(self):
        product = Product.objects.create(
            category=self.drink, name=f'Label Drink {_uid()}',
            price='50.00', price_medium='55.00', price_large='60.00',
            has_sizes=True,
        )
        html = self.client.get(
            reverse('menu:product_edit', args=[product.pk])).content.decode()
        self.assertIn('>Small Price</span>', html)
        self.assertIn('Base selling price for the Small size.', html)
        self.assertIn('Required when sizes are enabled', html)
        self.assertIn('not available in Large', html)
        self.assertNotIn('>Regular Price</span>', html)

    def test_edit_food_page_keeps_regular_labels(self):
        product = Product.objects.create(
            category=self.food, name=f'Label Meal {_uid()}',
            price='80.00', price_medium='90.00', price_large='100.00',
            has_sizes=True,
        )
        html = self.client.get(
            reverse('menu:product_edit', args=[product.pk])).content.decode()
        self.assertIn('>Regular Price</span>', html)
        self.assertIn('Base selling price. Used when sizes are disabled.', html)
        self.assertIn('Leave blank to use the regular price.', html)
        self.assertNotIn('>Small Price</span>', html)

    def test_failed_post_keeps_labels_for_submitted_category(self):
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(self.drink, ''),  # missing name -> invalid
        )
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn('>Small Price</span>', html)

    def test_switching_food_to_drink_keeps_price_field_mapping(self):
        product = Product.objects.create(
            category=self.food, name=f'Switch Drink {_uid()}', price='50.00',
            has_sizes=True,
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(
                self.drink, product.name, price='45.00',
                price_medium='55.00', price_large='65.00', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.category_id, self.drink.pk)
        self.assertEqual(str(product.price), '45.00')          # Small
        self.assertEqual(str(product.price_medium), '55.00')   # Medium
        self.assertEqual(str(product.price_large), '65.00')    # Large

    # ── Beverage validation ─────────────────────────────────────────────────

    def test_beverage_medium_and_large_without_small_is_accepted(self):
        name = f'No Small {_uid()}'
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, name, price='', price_medium='55.00',
                price_large='65.00', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name=name)
        self.assertIsNone(product.price)
        self.assertEqual(str(product.price_medium), '55.00')
        self.assertEqual(str(product.price_large), '65.00')

    def test_beverage_small_and_medium_without_large_is_accepted(self):
        name = f'No Large {_uid()}'
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, name, price='45.00', price_medium='55.00',
                price_large='', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name=name)
        self.assertEqual(str(product.price), '45.00')
        self.assertEqual(str(product.price_medium), '55.00')
        self.assertIsNone(product.price_large)

    def test_beverage_only_medium_is_accepted(self):
        name = f'Only Medium {_uid()}'
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, name, price='', price_medium='55.00',
                price_large='', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product = Product.objects.get(name=name)
        self.assertIsNone(product.price)
        self.assertEqual(str(product.price_medium), '55.00')
        self.assertIsNone(product.price_large)

    def test_beverage_without_medium_rejected_when_sizes_enabled(self):
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, f'No Medium {_uid()}', price='45.00',
                price_medium='', price_large='65.00', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # The Medium field is required (HTML) and ProductForm.clean() rejects
        # a blank Medium server-side as well.
        self.assertIn('name="price_medium"', html)
        self.assertIn('required', html)
        self.assertFalse(Product.objects.filter(
            name__startswith='No Medium').exists())

    def test_direct_form_rejects_blank_medium_with_custom_message(self):
        from apps.menu.forms import ProductForm

        form = ProductForm(data={
            'category': self.drink.pk,
            'name': f'Direct No Medium {_uid()}',
            'price': '',
            'price_medium': '',
            'price_large': '',
            'has_sizes': 'on',
            'is_available': 'on',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('price_medium', form.errors)

    def test_beverage_without_small_rejected_when_sizes_disabled(self):
        response = self.client.post(
            reverse('menu:product_create'),
            self._payload(
                self.drink, f'Unsized No Small {_uid()}', price='',
                price_medium='55.00', has_sizes='',
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(
            name__startswith='Unsized No Small').exists())

    def test_food_without_price_is_still_rejected(self):
        product = Product.objects.create(
            category=self.food, name=f'Priceless Meal {_uid()}', price='80.00',
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.food, product.name, price=''),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('This field is required', response.content.decode())
        product.refresh_from_db()
        self.assertEqual(str(product.price), '80.00')

    def test_editing_existing_beverage_keeps_prices(self):
        product = Product.objects.create(
            category=self.drink, name=f'Edit Keep {_uid()}', price='45.00',
            price_medium='55.00', price_large='65.00', has_sizes=True,
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(
                self.drink, product.name, price='45.00',
                price_medium='55.00', price_large='65.00', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(str(product.price), '45.00')
        self.assertEqual(str(product.price_medium), '55.00')
        self.assertEqual(str(product.price_large), '65.00')

    def test_recipe_sizes_follow_beverage_prices(self):
        no_small = Product.objects.create(
            category=self.drink, name=f'Recipe Bev {_uid()}', price=None,
            price_medium='55.00', price_large='65.00', has_sizes=True,
        )
        self.assertEqual(
            [value for value, _label in available_recipe_sizes(no_small)],
            ['medium', 'large'],
        )

    def test_switching_drink_to_food_keeps_price_field_mapping(self):
        product = Product.objects.create(
            category=self.drink, name=f'Switch Meal {_uid()}', price='50.00',
            price_medium='55.00', price_large='60.00', has_sizes=True,
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(
                self.food, product.name, price='80.00',
                price_medium='90.00', price_large='100.00', has_sizes='on',
            ),
        )
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.category_id, self.food.pk)
        self.assertEqual(str(product.price), '80.00')
        self.assertEqual(str(product.price_medium), '90.00')
        self.assertEqual(str(product.price_large), '100.00')


class BeveragePriceRequiredIndicatorTests(TestCase):
    """Server-rendered asterisks for the size price fields.

    Beverage + sizes on: Small optional, Medium required, Large optional.
    Beverage + sizes off: Small required (it is the only price).
    Food/meal: unchanged (base required, Medium/Large optional).
    """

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

    def _indicator(self, html, element_id):
        """The opening <span> tag for an indicator, or None when absent."""
        match = re.search(
            r'<span[^>]*id="%s"[^>]*>' % re.escape(element_id), html,
        )
        return match.group(0) if match else None

    def _assert_hidden(self, html, element_id, hidden):
        tag = self._indicator(html, element_id)
        self.assertIsNotNone(tag, f'{element_id} missing from page')
        self.assertEqual(
            re.search(r'\shidden(?:[\s>=])', tag) is not None,
            hidden,
            f'{element_id} hidden state should be {hidden}: {tag}',
        )

    def test_create_page_shows_base_required_and_no_medium_asterisk(self):
        html = self.client.get(reverse('menu:product_create')).content.decode()
        self._assert_hidden(html, 'pf-base-price-required', hidden=False)
        self._assert_hidden(html, 'pf-price-medium-required', hidden=True)
        self.assertNotIn('pf-price-large-required', html)

    def test_beverage_with_sizes_hides_small_asterisk_shows_medium(self):
        product = Product.objects.create(
            category=self.drink, name=f'Indicator Bev {_uid()}', price=None,
            price_medium='55.00', price_large='65.00', has_sizes=True,
        )
        html = self.client.get(
            reverse('menu:product_edit', args=[product.pk])).content.decode()
        self._assert_hidden(html, 'pf-base-price-required', hidden=True)
        self._assert_hidden(html, 'pf-price-medium-required', hidden=False)
        self.assertNotIn('pf-price-large-required', html)

    def test_beverage_without_sizes_shows_small_asterisk_and_no_medium(self):
        product = Product.objects.create(
            category=self.drink, name=f'Unsized Indicator {_uid()}',
            price='45.00', has_sizes=False,
        )
        html = self.client.get(
            reverse('menu:product_edit', args=[product.pk])).content.decode()
        self._assert_hidden(html, 'pf-base-price-required', hidden=False)
        self._assert_hidden(html, 'pf-price-medium-required', hidden=True)

    def test_food_with_sizes_keeps_base_asterisk_and_no_medium(self):
        product = Product.objects.create(
            category=self.food, name=f'Indicator Meal {_uid()}', price='80.00',
            price_medium='90.00', has_sizes=True,
        )
        html = self.client.get(
            reverse('menu:product_edit', args=[product.pk])).content.decode()
        self._assert_hidden(html, 'pf-base-price-required', hidden=False)
        self._assert_hidden(html, 'pf-price-medium-required', hidden=True)

    def test_failed_post_uses_submitted_beverage_size_state(self):
        # The product saved as a drink without sizes, but this POST switches
        # sizes on. The indicators must follow the submitted state, not the
        # saved instance, so the user sees Medium as required.
        product = Product.objects.create(
            category=self.drink, name=f'Submitted Indicator {_uid()}',
            price='45.00', has_sizes=False,
        )
        response = self.client.post(
            reverse('menu:product_edit', args=[product.pk]),
            self._payload(self.drink, '', price_medium='55.00', has_sizes='on'),
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self._assert_hidden(html, 'pf-base-price-required', hidden=True)
        self._assert_hidden(html, 'pf-price-medium-required', hidden=False)

    def test_product_form_js_toggles_the_indicators(self):
        from django.conf import settings

        script = (settings.BASE_DIR / 'static' / 'js' / 'product-form.js').read_text()
        self.assertIn("getElementById('pf-base-price-required')", script)
        self.assertIn("getElementById('pf-price-medium-required')", script)
