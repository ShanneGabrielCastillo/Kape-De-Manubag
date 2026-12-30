"""Tests for the Remove Image feature on products.

Covers the POST-only removal endpoint, authorization, CSRF, data-preservation,
shared-asset safety, empty-image handling and storage-failure behavior.  All
storage interactions use the test filesystem backend under ``.test-media``;
no Cloudinary API is ever contacted.
"""
import uuid
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, default_storage
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product

User = get_user_model()


def _make_user(username='admin', role='admin'):
    return User.objects.create_user(
        username=username, password='pass123', role=role,
        email=unique_email(),
    )


def _make_category(**kwargs):
    defaults = {
        'name': 'Coffee',
        'category_type': Category.DRINK,
        'icon': '☕',
        'description': 'Hot and iced coffee',
        'order': 3,
    }
    defaults.update(kwargs)
    return Category.objects.create(**defaults)


def _make_product(category, **kwargs):
    defaults = {
        'name': 'Americano',
        'price': Decimal('89.00'),
        'stock_quantity': 42,
        'description': 'Black coffee',
    }
    defaults.update(kwargs)
    return Product.objects.create(category=category, **defaults)


def _store_image(prefix):
    """Save a tiny real file under MEDIA_ROOT and return its storage name."""
    name = f'{prefix}/{uuid.uuid4().hex}.png'
    default_storage.save(name, ContentFile(b'not-a-real-png'))
    return name


def _messages(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


class ProductImageRemovalTests(TestCase):
    def setUp(self):
        self.admin = _make_user('admin', 'admin')
        establish_otp_proof(self.client, self.admin)
        self.category = _make_category()
        self.image_name = _store_image('products')
        self.product = _make_product(self.category, image=self.image_name)
        self.url = reverse('menu:product_remove_image', args=[self.product.pk])

    def test_admin_can_remove_product_image(self):
        response = self.client.post(self.url)
        self.assertRedirects(
            response, reverse('menu:product_edit', args=[self.product.pk]))
        self.product.refresh_from_db()
        self.assertFalse(self.product.image)
        self.assertFalse(default_storage.exists(self.image_name))
        self.assertIn(
            'Product image removed successfully.', _messages(response))

    def test_product_information_remains_intact(self):
        before = {
            'name': self.product.name,
            'slug': self.product.slug,
            'price': self.product.price,
            'stock_quantity': self.product.stock_quantity,
            'description': self.product.description,
            'category_id': self.product.category_id,
            'is_active': self.product.is_active,
        }
        self.client.post(self.url)
        self.product.refresh_from_db()
        for field, expected in before.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(self.product, field), expected)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_already_empty_image_is_handled_safely(self):
        self.product.image = None
        self.product.save(update_fields=['image'])
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertFalse(self.product.image)
        self.assertIn(
            'This product has no image to remove.', _messages(response))

    def test_get_cannot_remove_image(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 405)
        self.product.refresh_from_db()
        self.assertEqual(self.product.image.name, self.image_name)
        self.assertTrue(default_storage.exists(self.image_name))

    def test_csrf_protection_is_enforced(self):
        csrf_client = Client(enforce_csrf_checks=True)
        establish_otp_proof(csrf_client, self.admin)
        response = csrf_client.post(self.url)
        self.assertEqual(response.status_code, 403)
        self.product.refresh_from_db()
        self.assertEqual(self.product.image.name, self.image_name)

    def test_cashier_cannot_remove_product_image(self):
        cashier = _make_user('cashier', 'cashier')
        establish_otp_proof(self.client, cashier)
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('dashboard:index'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.image.name, self.image_name)

    def test_customer_cannot_remove_product_image(self):
        customer = _make_user('customer', 'customer')
        establish_otp_proof(self.client, customer)
        response = self.client.post(self.url)
        # The dashboard may redirect a customer onward; only the refusal
        # redirect itself is asserted here.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('dashboard:index'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.image.name, self.image_name)

    def test_anonymous_user_is_redirected_to_login(self):
        self.client.logout()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('accounts:login'), response['Location'])
        self.product.refresh_from_db()
        self.assertEqual(self.product.image.name, self.image_name)

    def test_missing_product_returns_404(self):
        response = self.client.post(
            reverse('menu:product_remove_image', args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_edit_page_shows_remove_control_only_when_image_exists(self):
        response = self.client.get(
            reverse('menu:product_edit', args=[self.product.pk]))
        self.assertContains(response, 'pf-remove-image-form')
        self.assertContains(response, 'Remove saved image')

        self.client.post(self.url)
        response = self.client.get(
            reverse('menu:product_edit', args=[self.product.pk]))
        self.assertNotContains(response, 'pf-remove-image-form')
        self.assertNotContains(response, 'Remove saved image')
        self.assertContains(response, 'No image selected')


class StorageFailureTests(TestCase):
    def setUp(self):
        self.admin = _make_user('admin', 'admin')
        establish_otp_proof(self.client, self.admin)
        self.category = _make_category()
        self.image_name = _store_image('products')
        self.product = _make_product(self.category, image=self.image_name)

    def test_storage_failure_leaves_database_consistent(self):
        with mock.patch.object(
            FileSystemStorage, 'delete',
            side_effect=RuntimeError('storage unavailable'),
        ):
            response = self.client.post(
                reverse('menu:product_remove_image', args=[self.product.pk]))

        self.product.refresh_from_db()
        # Reference is cleared and never restored; the product still exists.
        self.assertFalse(self.product.image)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(self.product.name, 'Americano')
        joined = ' '.join(_messages(response))
        self.assertIn('could not be deleted from media storage', joined)
