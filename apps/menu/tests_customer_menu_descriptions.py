"""Customer menu description rendering tests.

Product and category descriptions are reused (no new fields). This module
guards that the public menu renders them only when present, keeps their line
breaks, escapes HTML, and leaves the cart controls untouched.
"""
import uuid

from django.test import TestCase
from django.urls import reverse

from apps.menu.models import Category, Product


def _uid():
    return uuid.uuid4().hex[:12]


def _category(description=''):
    return Category.objects.create(
        name=f'Menu Cat {_uid()}', slug=f'menu-cat-{_uid()}',
        description=description,
    )


class CustomerMenuDescriptionTests(TestCase):
    def _menu_html(self):
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_product_description_rendered_below_name(self):
        category = _category()
        Product.objects.create(
            category=category, name=f'Tempura {_uid()}',
            description='Crispy shrimp tempura', price='25.00',
        )
        html = self._menu_html()
        self.assertIn('Crispy shrimp tempura', html)
        name_pos = html.index('product-card-name')
        desc_pos = html.index('product-card-desc')
        self.assertLess(name_pos, desc_pos)

    def test_product_without_description_renders_no_placeholder(self):
        category = _category()
        Product.objects.create(
            category=category, name=f'Plain {_uid()}', price='25.00',
        )
        html = self._menu_html()
        self.assertNotIn('product-card-desc', html)

    def test_category_description_rendered_below_heading(self):
        category = _category(description='Hot and cold coffee drinks')
        Product.objects.create(
            category=category, name=f'Latte {_uid()}', price='50.00',
        )
        html = self._menu_html()
        self.assertIn('Hot and cold coffee drinks', html)
        title_pos = html.index('menu-section-title')
        desc_pos = html.index('menu-section-desc')
        self.assertLess(title_pos, desc_pos)

    def test_category_without_description_renders_no_placeholder(self):
        category = _category()
        Product.objects.create(
            category=category, name=f'Tea {_uid()}', price='30.00',
        )
        html = self._menu_html()
        self.assertNotIn('menu-section-desc', html)

    def test_description_line_breaks_are_preserved(self):
        category = _category()
        Product.objects.create(
            category=category, name=f'Breakfast {_uid()}',
            description='Eggs and rice\nWith coffee', price='80.00',
        )
        html = self._menu_html()
        self.assertIn('Eggs and rice<br>With coffee', html)

    def test_long_description_is_not_char_truncated(self):
        category = _category()
        long_text = 'Very long description ' * 10
        Product.objects.create(
            category=category, name=f'Long {_uid()}',
            description=long_text, price='40.00',
        )
        html = self._menu_html()
        self.assertIn(long_text.strip(), html)

    def test_descriptions_are_html_escaped(self):
        category = _category(description='<script>alert("cat")</script>')
        Product.objects.create(
            category=category, name=f'XSS {_uid()}',
            description='<script>alert("prod")</script>', price='40.00',
        )
        html = self._menu_html()
        self.assertNotIn('<script>alert("cat")</script>', html)
        self.assertNotIn('<script>alert("prod")</script>', html)
        self.assertIn('&lt;script&gt;alert(&quot;cat&quot;)&lt;/script&gt;', html)
        self.assertIn('&lt;script&gt;alert(&quot;prod&quot;)&lt;/script&gt;', html)

    def test_cart_and_pricing_still_render(self):
        category = _category()
        product = Product.objects.create(
            category=category, name=f'Orderable {_uid()}',
            description='Still orderable', price='55.00',
            inventory_tracking_mode=Product.INVENTORY_TRACKING_LEGACY,
            stock_quantity=10,
        )
        html = self._menu_html()
        self.assertIn(f'data-product-id="{product.pk}"', html)
        self.assertIn(f'₱{product.price}', html)
        self.assertIn(
            reverse('orders:add_to_cart', args=[product.pk]), html)
        self.assertIn('add-to-cart-form', html)
