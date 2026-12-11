"""Tests for the complete removal of the Category image feature.

Verifies the field, form field, templates, URL and view are gone, that
categories can still be created and edited (icon, description and settings
included), and that Product image upload/replacement/removal is unaffected.
"""
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import NoReverseMatch, reverse
from PIL import Image as PILImage

from apps.menu.forms import CategoryForm, ProductForm
from apps.menu.models import Category, Product

User = get_user_model()


def _make_user(username='admin', role='admin'):
    return User.objects.create_user(username=username, password='pass123', role=role)


def _category_payload(**overrides):
    data = {
        'name': 'Coffee',
        'icon': '☕',
        'description': 'Hot and iced coffee',
        'category_type': Category.DRINK,
        'is_packaging_required': False,
        'is_active': True,
        'order': 4,
    }
    data.update(overrides)
    return data


def _png_upload(filename='upload.png'):
    buffer = BytesIO()
    PILImage.new('RGB', (4, 4), (200, 120, 40)).save(buffer, format='PNG')
    return SimpleUploadedFile(
        filename, buffer.getvalue(), content_type='image/png')


class CategoryImageFieldRemovedTests(TestCase):
    def test_category_model_has_no_image_field(self):
        with self.assertRaises(FieldDoesNotExist):
            Category._meta.get_field('image')
        self.assertNotIn('image', {field.name for field in Category._meta.fields})

    def test_category_form_has_no_image_field(self):
        form = CategoryForm()
        self.assertNotIn('image', form.fields)
        self.assertNotIn('image', CategoryForm.Meta.fields)

    def test_category_remove_image_url_is_gone(self):
        with self.assertRaises(NoReverseMatch):
            reverse('menu:category_remove_image', args=[1])


class CategoryCreateAndEditTests(TestCase):
    def setUp(self):
        self.admin = _make_user()
        self.client.force_login(self.admin)

    def test_category_can_be_created_without_an_image(self):
        response = self.client.post(
            reverse('menu:category_create'), _category_payload())

        self.assertEqual(response.status_code, 302)
        category = Category.objects.get(name='Coffee')
        self.assertEqual(category.icon, '☕')
        self.assertEqual(category.description, 'Hot and iced coffee')
        self.assertEqual(category.category_type, Category.DRINK)
        self.assertFalse(category.is_packaging_required)
        self.assertTrue(category.is_active)
        # Display order is automatic: the first category gets position 1 and
        # the 'order' key in the payload (like any crafted value) is ignored.
        self.assertEqual(category.order, 1)

    def test_category_can_be_edited_without_an_image(self):
        category = Category.objects.create(
            name='Old Name', icon='🍽️', description='Old description',
            category_type=Category.OTHER, is_active=True, order=1,
        )
        response = self.client.post(
            reverse('menu:category_edit', args=[category.pk]),
            _category_payload(
                name='New Name', icon='🍜', description='New description',
                category_type=Category.FOOD, is_packaging_required=True,
                is_active=False, order=7,
            ),
        )

        self.assertEqual(response.status_code, 302)
        category.refresh_from_db()
        self.assertEqual(category.name, 'New Name')
        self.assertEqual(category.icon, '🍜')
        self.assertEqual(category.description, 'New description')
        self.assertEqual(category.category_type, Category.FOOD)
        self.assertTrue(category.is_packaging_required)
        self.assertFalse(category.is_active)
        # Editing never moves the category, even with 'order': 7 in the POST.
        self.assertEqual(category.order, 1)
        self.assertTrue(Category.objects.filter(pk=category.pk).exists())

    def test_delete_and_toggle_still_work(self):
        category = Category.objects.create(
            name='Temporary', category_type=Category.OTHER,
        )
        response = self.client.post(
            reverse('menu:category_toggle_active', args=[category.pk]))
        self.assertEqual(response.status_code, 200)
        category.refresh_from_db()
        self.assertFalse(category.is_active)

        response = self.client.post(
            reverse('menu:category_delete', args=[category.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Category.objects.filter(pk=category.pk).exists())


class CategoryTemplatesHaveNoImageUiTests(TestCase):
    def setUp(self):
        self.admin = _make_user()
        self.client.force_login(self.admin)
        self.category = Category.objects.create(
            name='Coffee', category_type=Category.DRINK, icon='☕',
        )

    def _assert_no_image_ui(self, response):
        for marker in (
            'Category Image',
            'cf-upload-area',
            'cf-preview-img',
            'cf-current-image',
            'cf-remove-image-form',
            'id_image',
            'enctype="multipart/form-data"',
        ):
            with self.subTest(marker=marker):
                self.assertNotContains(response, marker)

    def test_create_template_has_no_category_image_ui(self):
        self._assert_no_image_ui(
            self.client.get(reverse('menu:category_create')))

    def test_edit_template_has_no_category_image_ui(self):
        self._assert_no_image_ui(
            self.client.get(reverse('menu:category_edit', args=[self.category.pk])))

    def test_customer_menu_renders_without_category_images(self):
        response = self.client.get(reverse('menu:index'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'cf-upload-area')


class ProductImageStillWorksTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name='Coffee', category_type=Category.DRINK,
        )

    def _form(self, upload, instance=None):
        return ProductForm(
            data={
                'category': self.category.pk,
                'name': 'Americano',
                'description': 'Black coffee',
                'price': '89.00',
                'has_sizes': '',
                'is_available': 'on',
                'is_featured': '',
            },
            files={'image': upload},
            instance=instance,
        )

    def test_product_image_upload_still_works(self):
        form = self._form(_png_upload())
        self.assertTrue(form.is_valid(), form.errors)
        product = form.save()

        self.assertTrue(product.image)
        self.assertTrue(default_storage.exists(product.image.name))
        default_storage.delete(product.image.name)

    def test_product_image_replacement_still_works(self):
        original = self._form(_png_upload('original.png'))
        self.assertTrue(original.is_valid(), original.errors)
        product = original.save()
        old_name = product.image.name

        replacement = self._form(_png_upload('replacement.png'), instance=product)
        self.assertTrue(replacement.is_valid(), replacement.errors)
        product = replacement.save()

        self.assertTrue(product.image)
        self.assertNotEqual(product.image.name, old_name)
        self.assertTrue(default_storage.exists(product.image.name))
        default_storage.delete(product.image.name)

    def test_product_image_removal_still_works(self):
        form = self._form(_png_upload())
        self.assertTrue(form.is_valid(), form.errors)
        product = form.save()
        image_name = product.image.name
        self.admin = _make_user()
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('menu:product_remove_image', args=[product.pk]))

        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertFalse(product.image)
        self.assertFalse(default_storage.exists(image_name))
