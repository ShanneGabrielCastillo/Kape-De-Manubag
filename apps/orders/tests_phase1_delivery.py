"""Focused Phase 1 tests for guest delivery ordering."""
import json
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
)
from apps.menu.models import Category, Product
from apps.orders.models import (
    Cart,
    CartItem,
    DeliveryQuotation,
    Order,
    OrderIngredientReservation,
    OrderIngredientReservationItem,
    OrderItem,
)

User = get_user_model()
PASSWORD = 'kdm-delivery-test-1'

DELIVERY_DATA = {
    'customer_name': 'Delivery Customer',
    'customer_phone': '0917-123-4567',
    'order_type': 'delivery',
    'payment_method': 'cash',
    'delivery_address': '123 Mabini Street, Barangay Malinis, Quezon City',
    'barangay': 'Barangay Malinis',
    'landmark': 'Blue gate beside the sari-sari store',
}


def _uid():
    return uuid.uuid4().hex[:8]


def _category():
    name = f'DeliveryCat_{_uid()}'
    return Category.objects.create(name=name, slug=name.lower())


def _product(*, stock=20, mode=Product.INVENTORY_TRACKING_LEGACY,
             price='60.00', packaging_fee='0.00'):
    return Product.objects.create(
        category=_category(),
        name=f'DeliveryProd_{_uid()}',
        price=Decimal(price),
        stock_quantity=stock,
        inventory_tracking_mode=mode,
        takeout_packaging_fee=Decimal(packaging_fee),
    )


def _cart_with(client, product, quantity=2, size='none'):
    session = client.session
    session['_seed'] = 'x'
    session.save()
    cart, _ = Cart.objects.get_or_create(session_key=session.session_key)
    cart.cart_items.all().delete()
    CartItem.objects.create(
        cart=cart, product=product, size=size,
        quantity=quantity, unit_price=product.get_price_for_size(size),
    )
    return cart


def _post_delivery(client, **overrides):
    payload = dict(DELIVERY_DATA)
    payload.update(overrides)
    return client.post(reverse('orders:checkout'), payload)


class DeliveryCheckoutTests(TestCase):

    def setUp(self):
        self.product = _product(stock=20)

    def test_guest_delivery_checkout_without_login(self):
        _cart_with(self.client, self.product, quantity=2)
        response = _post_delivery(self.client)

        self.assertNotIn('_auth_user_id', self.client.session)
        order = Order.objects.get()
        self.assertRedirects(
            response,
            reverse('orders:payment_waiting', args=[order.tracking_token]),
        )
        self.assertEqual(order.order_type, 'delivery')
        self.assertEqual(order.customer_name, 'Delivery Customer')
        self.assertEqual(order.customer_phone, '09171234567')
        self.assertEqual(
            order.delivery_address,
            '123 Mabini Street, Barangay Malinis, Quezon City',
        )
        self.assertEqual(order.barangay, 'Barangay Malinis')
        self.assertEqual(order.landmark, 'Blue gate beside the sari-sari store')
        self.assertTrue(order.tracking_token)
        self.assertEqual(order.status, 'awaiting_payment')
        self.assertFalse(order.is_paid)
        self.assertEqual(order.subtotal, Decimal('120.00'))
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('120.00'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 18)
        self.assertEqual(CartItem.objects.count(), 0)

    def test_delivery_requires_name_phone_address_and_barangay(self):
        _cart_with(self.client, self.product, quantity=1)
        required = {
            'customer_name': 'Your Name',
            'customer_phone': '09171234567',
            'delivery_address': '123 Mabini Street',
            'barangay': 'Barangay Malinis',
        }
        for field, valid_value in required.items():
            with self.subTest(missing=field):
                overrides = dict(required)
                overrides.update({'order_type': 'delivery', 'payment_method': 'cash'})
                overrides[field] = ''
                response = self.client.post(reverse('orders:checkout'), overrides)
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context['form'].errors)
                self.assertEqual(Order.objects.count(), 0)
                self.product.refresh_from_db()
                self.assertEqual(self.product.stock_quantity, 20)

    def test_delivery_rejects_invalid_phone(self):
        _cart_with(self.client, self.product, quantity=1)
        for bad_phone in ('12345', '0917123456', '08171234567', 'not-a-number'):
            with self.subTest(phone=bad_phone):
                response = _post_delivery(self.client, customer_phone=bad_phone)
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    'customer_phone', response.context['form'].errors)
                self.assertEqual(Order.objects.count(), 0)

    def test_delivery_accepts_formatted_phone_and_optional_landmark(self):
        _cart_with(self.client, self.product, quantity=1)
        response = _post_delivery(
            self.client,
            customer_phone='+63 917 123 4567',
            landmark='',
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.customer_phone, '09171234567')
        self.assertEqual(order.landmark, '')

    def test_dine_in_and_takeout_checkout_unchanged(self):
        for order_type in ('dine_in', 'takeout'):
            with self.subTest(order_type=order_type):
                _cart_with(self.client, self.product, quantity=1)
                response = self.client.post(reverse('orders:checkout'), {
                    'customer_name': 'Regular Customer',
                    'order_type': order_type,
                    'payment_method': 'cash',
                })
                self.assertEqual(response.status_code, 302)
                order = Order.objects.order_by('-pk').first()
                self.assertEqual(order.order_type, order_type)
                self.assertEqual(order.delivery_address, '')
                self.assertEqual(order.barangay, '')
                self.assertEqual(order.landmark, '')
                self.assertEqual(order.customer_phone, '')

    def test_non_delivery_ignores_submitted_delivery_fields(self):
        _cart_with(self.client, self.product, quantity=1)
        response = self.client.post(reverse('orders:checkout'), {
            **DELIVERY_DATA,
            'order_type': 'dine_in',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.order_type, 'dine_in')
        self.assertEqual(order.customer_phone, '')
        self.assertEqual(order.delivery_address, '')
        self.assertEqual(order.barangay, '')
        self.assertEqual(order.landmark, '')

    def test_logged_in_customer_can_still_checkout(self):
        user = User.objects.create_user(
            username=f'delivery_user_{_uid()}',
            password=PASSWORD,
            role='customer',
            email=unique_email(),
        )
        establish_otp_proof(self.client, user)
        _cart_with(self.client, self.product, quantity=1)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Logged In Customer',
            'order_type': 'dine_in',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)

    def test_delivery_packaging_fee_remains_zero(self):
        self.product.takeout_packaging_fee = Decimal('6.00')
        self.product.save(update_fields=['takeout_packaging_fee'])

        preview = self.client.get(reverse('orders:packaging_fee_preview'), {
            'order_type': 'delivery',
            'items': json.dumps([{'product_id': self.product.pk, 'quantity': 2}]),
        })
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()['packaging_fee'], 0)

        _cart_with(self.client, self.product, quantity=2)
        response = _post_delivery(self.client)
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.packaging_fee, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('120.00'))

    def test_takeout_packaging_fee_still_applies(self):
        self.product.takeout_packaging_fee = Decimal('6.00')
        self.product.save(update_fields=['takeout_packaging_fee'])

        preview = self.client.get(reverse('orders:packaging_fee_preview'), {
            'order_type': 'takeout',
            'items': json.dumps([{'product_id': self.product.pk, 'quantity': 2}]),
        })
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()['packaging_fee'], 12.0)

        _cart_with(self.client, self.product, quantity=2)
        response = self.client.post(reverse('orders:checkout'), {
            'customer_name': 'Takeout Customer',
            'order_type': 'takeout',
            'payment_method': 'cash',
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get()
        self.assertEqual(order.packaging_fee, Decimal('12.00'))
        self.assertEqual(order.total, Decimal('132.00'))


class DeliveryIngredientInventoryTests(TestCase):

    def setUp(self):
        self.cashier = User.objects.create_user(
            username=f'delivery_cashier_{_uid()}',
            password=PASSWORD,
            role='cashier',
            email=unique_email(),
        )
        self.product = _product(
            mode=Product.INVENTORY_TRACKING_INGREDIENT,
            packaging_fee='6.00',
        )
        self.ingredient = InventoryItem.objects.create(
            name=f'DeliveryIng_{_uid()}',
            item_type='ingredient',
            base_unit='g',
            on_hand_quantity=Decimal('1000.000'),
            is_active=True,
        )
        self.packaging = InventoryItem.objects.create(
            name=f'DeliveryPack_{_uid()}',
            item_type='packaging',
            base_unit='pcs',
            on_hand_quantity=Decimal('100.000'),
            is_active=True,
        )
        recipe = Recipe.objects.create(
            product=self.product,
            size='none',
            status=Recipe.STATUS_APPROVED,
            revision=1,
            approved_at=timezone.now(),
            approval_note='Delivery test recipe',
        )
        RecipeItem.objects.create(
            recipe=recipe,
            inventory_item=self.ingredient,
            quantity=Decimal('50.000'),
        )
        profile = PackagingProfile.objects.create(
            name=f'DeliveryProfile_{_uid()}',
            status=PackagingProfile.STATUS_APPROVED,
            revision=1,
            approved_by=self.cashier,
            approved_at=timezone.now(),
            approval_note='Delivery test profile',
        )
        PackagingProfileItem.objects.create(
            profile=profile,
            inventory_item=self.packaging,
            quantity=Decimal('1.000'),
        )
        ProductPackagingRule.objects.create(
            product=self.product, size='none', order_type='dine_in',
            profile=None, no_packaging=True,
        )
        ProductPackagingRule.objects.create(
            product=self.product, size='none', order_type='takeout',
            profile=profile, no_packaging=False,
        )

    def _place_delivery_order(self):
        add = self.client.post(
            reverse('orders:add_to_cart', args=[self.product.pk]),
            {'quantity': 2, 'size': 'none'},
        )
        self.assertIn(add.status_code, (200, 302))
        response = _post_delivery(self.client)
        self.assertEqual(response.status_code, 302)
        return Order.objects.get()

    def test_delivery_uses_takeout_materials_and_keeps_zero_fee(self):
        order = self._place_delivery_order()
        self.assertEqual(order.order_type, 'delivery')
        self.assertEqual(order.packaging_fee, Decimal('0.00'))

        reservation = OrderIngredientReservation.objects.get(order=order)
        self.assertEqual(reservation.order_type_snapshot, 'delivery')
        self.ingredient.refresh_from_db()
        self.packaging.refresh_from_db()
        self.assertEqual(self.ingredient.reserved_quantity, Decimal('100.000'))
        self.assertEqual(self.packaging.reserved_quantity, Decimal('2.000'))

        pack_line = OrderIngredientReservationItem.objects.get(
            reservation=reservation,
            inventory_item=self.packaging,
        )
        self.assertEqual(pack_line.reserved_quantity, Decimal('2.000'))

    def test_cancelled_delivery_releases_ingredient_and_packaging(self):
        order = self._place_delivery_order()
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:update_status', args=[order.pk]),
            {'status': 'cancelled'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.ingredient.refresh_from_db()
        self.packaging.refresh_from_db()
        self.assertEqual(self.ingredient.reserved_quantity, Decimal('0.000'))
        self.assertEqual(self.packaging.reserved_quantity, Decimal('0.000'))
        reservation = OrderIngredientReservation.objects.get(order=order)
        self.assertEqual(reservation.status, 'released')


class DeliveryDisplayTests(TestCase):

    def setUp(self):
        self.cashier = User.objects.create_user(
            username=f'delivery_staff_{_uid()}',
            password=PASSWORD,
            role='cashier',
            email=unique_email(),
        )
        self.product = _product()
        self.order = Order.objects.create(
            customer_name='Delivery Display Customer',
            customer_phone='09171234567',
            delivery_address='123 Mabini Street, Quezon City',
            barangay='Barangay Malinis',
            landmark='Blue gate',
            order_type='delivery',
            status='preparing',
            payment_method='cash',
            is_paid=True,
            subtotal=Decimal('60.00'),
            total=Decimal('60.00'),
            amount_paid=Decimal('60.00'),
        )
        self.item = OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name=self.product.name,
            category_name=self.product.category.name,
            packaging_eligible=False,
            packaging_fee_unit=Decimal('0.00'),
            size='none',
            quantity=1,
            unit_price=Decimal('60.00'),
            subtotal=Decimal('60.00'),
        )
        # Phase 4 audit correction: a delivery order is eligible for the public
        # queue board only after quotation approval and staff confirmation.
        DeliveryQuotation.objects.create(
            order=self.order,
            version=1,
            status=DeliveryQuotation.STATUS_APPROVED,
            quoted_fee=Decimal('0.00'),
            approved_at=timezone.now(),
            created_by=self.cashier,
        )
        self.order.delivery_confirmed_at = timezone.now()
        self.order.delivery_confirmed_by = self.cashier
        self.order.save(update_fields=[
            'delivery_confirmed_at', 'delivery_confirmed_by',
        ])

    def test_tracker_displays_delivery_details(self):
        response = self.client.get(
            reverse('orders:order_tracker', args=[self.order.tracking_token]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery Details', content)
        self.assertIn('Mobile Number', content)
        self.assertIn('09171234567', content)
        self.assertIn('Delivery Address', content)
        self.assertIn('123 Mabini Street, Quezon City', content)
        self.assertIn('Barangay / Area', content)
        self.assertIn('Barangay Malinis', content)
        self.assertIn('Landmark', content)
        self.assertIn('Blue gate', content)

    def test_tracker_hides_landmark_when_not_provided(self):
        self.order.landmark = ''
        self.order.save(update_fields=['landmark'])
        response = self.client.get(
            reverse('orders:order_tracker', args=[self.order.tracking_token]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery Details', content)
        self.assertIn('Mobile Number', content)
        self.assertIn('09171234567', content)
        self.assertIn('Delivery Address', content)
        self.assertIn('123 Mabini Street, Quezon City', content)
        self.assertIn('Barangay / Area', content)
        self.assertIn('Barangay Malinis', content)
        self.assertNotIn('Landmark', content)
        self.assertNotIn('Blue gate', content)

    def test_tracker_hides_delivery_details_for_dine_in_and_takeout(self):
        for order_type in ('dine_in', 'takeout'):
            with self.subTest(order_type=order_type):
                self.order.order_type = order_type
                self.order.save(update_fields=['order_type'])
                response = self.client.get(
                    reverse('orders:order_tracker', args=[self.order.tracking_token]))
                self.assertEqual(response.status_code, 200)
                content = response.content.decode()
                self.assertNotIn('Delivery Details', content)
                self.assertNotIn('delivery-info-card', content)
                self.assertNotIn('Mobile Number', content)
                self.assertNotIn('09171234567', content)
                self.assertNotIn('Delivery Address', content)
                self.assertNotIn('123 Mabini Street, Quezon City', content)
                self.assertNotIn('Barangay / Area', content)
                self.assertNotIn('Barangay Malinis', content)
                self.assertNotIn('Blue gate', content)

    def test_tracker_api_reports_delivery_type_without_address(self):
        response = self.client.get(
            reverse('orders:api_track_order', args=[self.order.tracking_token]))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['order_type'], 'delivery')
        self.assertEqual(data['order_type_display'], 'Delivery')
        self.assertNotIn('delivery_address', data)
        self.assertNotIn('barangay', data)
        self.assertNotIn('landmark', data)
        self.assertNotIn('customer_phone', data)

    def test_staff_order_detail_displays_delivery_details(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('orders:order_detail', args=[self.order.pk]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery Address', content)
        self.assertIn('123 Mabini Street, Quezon City', content)
        self.assertIn('Barangay / Area', content)
        self.assertIn('Barangay Malinis', content)
        self.assertIn('Landmark', content)
        self.assertIn('Blue gate', content)
        self.assertIn('09171234567', content)

    def test_customer_receipt_and_pdf_template_show_delivery_details(self):
        response = self.client.get(
            reverse('orders:customer_receipt', args=[self.order.tracking_token]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery Address', content)
        self.assertIn('123 Mabini Street, Quezon City', content)
        self.assertIn('Barangay / Area', content)
        self.assertIn('Barangay Malinis', content)
        self.assertIn('Landmark', content)
        self.assertIn('Blue gate', content)

        pdf_response = self.client.get(
            reverse('orders:customer_receipt_pdf', args=[self.order.tracking_token]))
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_response.content.startswith(b'%PDF'))

        pdf_html = render_to_string(
            'orders/customer_receipt_pdf.html',
            {'order': self.order, 'items': [self.item]},
        )
        self.assertIn('123 Mabini Street, Quezon City', pdf_html)
        self.assertIn('Barangay Malinis', pdf_html)
        self.assertIn('Blue gate', pdf_html)

    def test_staff_print_receipt_shows_delivery_details(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('orders:print_receipt', args=[self.order.pk]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery', content)
        self.assertIn('123 Mabini Street, Quezon City', content)
        self.assertIn('Barangay Malinis', content)
        self.assertIn('Blue gate', content)

    def test_public_queue_board_labels_delivery_without_address(self):
        response = self.client.get(reverse('orders:queue_board'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Delivery', content)
        self.assertNotIn('123 Mabini Street, Quezon City', content)
        self.assertNotIn('Barangay Malinis', content)
        self.assertNotIn('Blue gate', content)
        self.assertNotIn('09171234567', content)

        api_response = self.client.get(reverse('orders:api_queue_board'))
        self.assertEqual(api_response.status_code, 200)
        data = api_response.json()
        tile = next(
            item for item in data['preparing']
            if item['order_number'] == self.order.order_number
        )
        self.assertEqual(tile['order_type'], 'delivery')
        self.assertNotIn('delivery_address', tile)
        self.assertNotIn('barangay', tile)
        self.assertNotIn('landmark', tile)
        self.assertNotIn('customer_phone', tile)
