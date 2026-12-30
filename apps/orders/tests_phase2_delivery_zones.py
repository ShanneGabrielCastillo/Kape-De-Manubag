"""Phase 2 focused tests for staff-managed delivery zones."""
from decimal import Decimal
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.orders.admin import (
    OrderAdmin,
    _ORDER_READONLY_BASE,
    _ORDER_READONLY_TERMINAL,
)
from apps.orders.forms import DeliveryZoneForm
from apps.orders.models import (
    DeliveryZone,
    DeliveryZoneArea,
    Order,
    normalize_area_name,
)

User = get_user_model()
PASSWORD = 'kdm-zone-test-1'


def _user(username, role):
    return User.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=unique_email(),
    )


def _form_data(**overrides):
    data = {
        'name': 'Zone A',
        'default_fee': '25.00',
        'minimum_order_amount': '',
        'areas': 'Barangay Malinis\nBarangay Mabini',
        'is_active': 'on',
        'reassign_areas': '',
    }
    data.update(overrides)
    return data


class DeliveryZoneModelTests(TestCase):

    def test_normalization_trims_and_ignores_case(self):
        self.assertEqual(
            normalize_area_name('  Barangay   Malinis  '),
            'barangay malinis',
        )

    def test_normalized_area_name_is_unique_across_zones(self):
        zone_a = DeliveryZone.objects.create(name='Zone A')
        zone_b = DeliveryZone.objects.create(name='Zone B')
        DeliveryZoneArea.objects.create(
            zone=zone_a, area_name='Barangay Malinis',
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryZoneArea.objects.create(
                    zone=zone_b, area_name='  barangay   malinis ',
                )

    def test_negative_fee_and_minimum_are_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryZone.objects.create(
                    name='Bad Fee', default_fee=Decimal('-1.00'),
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DeliveryZone.objects.create(
                    name='Bad Minimum',
                    minimum_order_amount=Decimal('-5.00'),
                )

    def test_zone_with_areas_cannot_be_hard_deleted(self):
        zone = DeliveryZone.objects.create(name='Protected Zone')
        DeliveryZoneArea.objects.create(zone=zone, area_name='Area One')
        with self.assertRaises(ProtectedError):
            zone.delete()


class DeliveryZoneFormTests(TestCase):

    def test_duplicate_areas_are_rejected(self):
        form = DeliveryZoneForm(data=_form_data(
            areas='Poblacion\nPOBLACION\nPoblacion',
        ))
        self.assertFalse(form.is_valid())
        self.assertIn('areas', form.errors)
        message = ' '.join(form.errors['areas'])
        self.assertIn('Duplicate area names are not allowed', message)
        self.assertIn('POBLACION', message)

    def test_duplicate_areas_mixed_with_valid_areas_are_rejected(self):
        form = DeliveryZoneForm(data=_form_data(
            areas='Brgy  Uno\nbrgy uno, BRGY UNO\n\nBrgy Dos',
        ))
        self.assertFalse(form.is_valid())
        self.assertIn('areas', form.errors)
        self.assertEqual(DeliveryZoneArea.objects.count(), 0)

    def test_negative_amounts_are_invalid(self):
        form = DeliveryZoneForm(data=_form_data(default_fee='-1'))
        self.assertFalse(form.is_valid())
        self.assertIn('default_fee', form.errors)

        form = DeliveryZoneForm(data=_form_data(minimum_order_amount='-1'))
        self.assertFalse(form.is_valid())
        self.assertIn('minimum_order_amount', form.errors)

    def test_blank_minimum_order_amount_is_allowed(self):
        form = DeliveryZoneForm(data=_form_data(minimum_order_amount=''))
        self.assertTrue(form.is_valid(), form.errors)
        zone = form.save()
        self.assertIsNone(zone.minimum_order_amount)

    def test_overlapping_area_requires_explicit_reassign(self):
        zone_a = DeliveryZone.objects.create(name='Zone A')
        DeliveryZoneArea.objects.create(
            zone=zone_a, area_name='Barangay Malinis',
        )
        form = DeliveryZoneForm(data=_form_data(
            name='Zone B', areas='Barangay Malinis', reassign_areas='',
        ))
        self.assertFalse(form.is_valid())
        self.assertIn('areas', form.errors)
        self.assertEqual(zone_a.areas.count(), 1)

    def test_reassign_moves_area_from_old_zone(self):
        zone_a = DeliveryZone.objects.create(name='Zone A')
        DeliveryZoneArea.objects.create(
            zone=zone_a, area_name='Barangay Malinis',
        )
        form = DeliveryZoneForm(data=_form_data(
            name='Zone B', areas='barangay malinis', reassign_areas='on',
        ))
        self.assertTrue(form.is_valid(), form.errors)
        zone_b = form.save()
        area = DeliveryZoneArea.objects.get(normalized_name='barangay malinis')
        self.assertEqual(area.zone_id, zone_b.pk)
        self.assertEqual(zone_a.areas.count(), 0)
        self.assertEqual(zone_b.areas.count(), 1)

    def test_reassignment_rolls_back_when_save_fails_midway(self):
        zone_a = DeliveryZone.objects.create(name='Zone A')
        zone_b = DeliveryZone.objects.create(name='Zone B')
        DeliveryZoneArea.objects.create(zone=zone_a, area_name='Area Keep')
        DeliveryZoneArea.objects.create(zone=zone_b, area_name='Area Moved')
        form = DeliveryZoneForm(
            data=_form_data(
                name='Zone A', areas='Area Moved', reassign_areas='on',
            ),
            instance=zone_a,
        )
        self.assertTrue(form.is_valid(), form.errors)
        original_save = DeliveryZoneArea.save

        def failing_save(area, *args, **kwargs):
            if area.area_name == 'Area Moved':
                raise IntegrityError('simulated failure')
            return original_save(area, *args, **kwargs)

        with mock.patch.object(DeliveryZoneArea, 'save', failing_save):
            with self.assertRaises(IntegrityError):
                form.save()

        self.assertTrue(
            DeliveryZoneArea.objects.filter(
                zone=zone_a, normalized_name='area keep',
            ).exists()
        )
        self.assertTrue(
            DeliveryZoneArea.objects.filter(
                zone=zone_b, normalized_name='area moved',
            ).exists()
        )

    def test_edit_can_remove_and_reuse_area_in_another_zone(self):
        zone_a = DeliveryZone.objects.create(name='Zone A')
        DeliveryZoneArea.objects.create(zone=zone_a, area_name='Area One')
        form = DeliveryZoneForm(
            data=_form_data(name='Zone A', areas='Area Two'),
            instance=zone_a,
        )
        self.assertTrue(form.is_valid(), form.errors)
        zone_a = form.save()
        self.assertEqual(
            list(zone_a.areas.values_list('area_name', flat=True)),
            ['Area Two'],
        )

        zone_b = DeliveryZone.objects.create(name='Zone B')
        form = DeliveryZoneForm(
            data=_form_data(name='Zone B', areas='Area One'),
            instance=zone_b,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(zone_b.areas.get().area_name, 'Area One')


class DeliveryZonePermissionTests(TestCase):

    def setUp(self):
        self.admin = _user('zone_admin', 'admin')
        self.cashier = _user('zone_cashier', 'cashier')
        self.kitchen = _user('zone_kitchen', 'kitchen_staff')
        self.customer = _user('zone_customer', 'customer')
        self.zone = DeliveryZone.objects.create(name='Zone A', default_fee=20)
        DeliveryZoneArea.objects.create(zone=self.zone, area_name='Area One')

    def test_admin_and_cashier_can_view_zone_list(self):
        list_url = reverse('orders:delivery_zone_list')
        for user in (self.admin, self.cashier):
            establish_otp_proof(self.client, user)
            response = self.client.get(list_url)
            self.assertEqual(response.status_code, 200, user.role)
            self.assertContains(response, 'Zone A')
            self.assertContains(response, 'Area One')
            self.assertContains(response, '&#8369;20.00')

    def test_admin_sees_manage_controls_cashier_does_not(self):
        list_url = reverse('orders:delivery_zone_list')
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(list_url)
        self.assertContains(response, 'Add Delivery Zone')
        self.assertContains(response, 'Edit')

        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(list_url)
        self.assertNotContains(response, 'Add Delivery Zone')
        self.assertNotContains(
            response, reverse('orders:delivery_zone_edit', args=[self.zone.pk]),
        )
        self.assertNotContains(
            response,
            reverse('orders:delivery_zone_toggle_active', args=[self.zone.pk]),
        )

    def test_cashier_cannot_create_edit_or_toggle_zone(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('orders:delivery_zone_create'), _form_data(name='New Zone'),
        )
        self.assertRedirects(
            response, reverse('dashboard:index'), fetch_redirect_response=False,
        )
        self.assertFalse(DeliveryZone.objects.filter(name='New Zone').exists())

        response = self.client.post(
            reverse('orders:delivery_zone_edit', args=[self.zone.pk]),
            _form_data(name='Changed Zone'),
        )
        self.assertRedirects(
            response, reverse('dashboard:index'), fetch_redirect_response=False,
        )
        self.zone.refresh_from_db()
        self.assertEqual(self.zone.name, 'Zone A')

        response = self.client.post(
            reverse('orders:delivery_zone_toggle_active', args=[self.zone.pk]),
        )
        self.assertRedirects(
            response, reverse('dashboard:index'), fetch_redirect_response=False,
        )
        self.zone.refresh_from_db()
        self.assertTrue(self.zone.is_active)

    def test_kitchen_and_customer_cannot_access_zone_pages(self):
        zone = self.zone
        edit_url = reverse('orders:delivery_zone_edit', args=[zone.pk])
        toggle_url = reverse('orders:delivery_zone_toggle_active', args=[zone.pk])
        for user in (self.kitchen, self.customer):
            establish_otp_proof(self.client, user)
            self.assertRedirects(
                self.client.get(reverse('orders:delivery_zone_list')),
                reverse('menu:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
            self.assertRedirects(
                self.client.get(reverse('orders:delivery_zone_create')),
                reverse('dashboard:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
            self.assertRedirects(
                self.client.get(edit_url),
                reverse('dashboard:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
            self.assertRedirects(
                self.client.post(edit_url, _form_data()),
                reverse('dashboard:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
            self.assertRedirects(
                self.client.post(toggle_url),
                reverse('dashboard:index'), fetch_redirect_response=False,
                msg_prefix=user.role,
            )
        zone.refresh_from_db()
        self.assertTrue(zone.is_active)
        self.assertEqual(zone.name, 'Zone A')

    def test_kitchen_sidebar_has_no_delivery_zones_link(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(reverse('kitchen:orders'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Delivery Zones')

    def test_cashier_sidebar_has_delivery_zones_link(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('orders:delivery_zone_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Delivery Zones"')
        html = response.content.decode()
        anchor = re.search(
            r'<a [^>]*aria-label="Delivery Zones"[^>]*>', html,
        ).group(0)
        self.assertIn('sidebar-link active', anchor)

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(reverse('orders:delivery_zone_list'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])


class DeliveryZoneViewTests(TestCase):

    def setUp(self):
        self.admin = _user('zone_view_admin', 'admin')
        establish_otp_proof(self.client, self.admin)

    def test_admin_can_create_zone_and_audit_log_is_written(self):
        response = self.client.post(
            reverse('orders:delivery_zone_create'),
            _form_data(name='Zone North', default_fee='35.00', areas='North One'),
        )
        self.assertRedirects(response, reverse('orders:delivery_zone_list'))
        zone = DeliveryZone.objects.get(name='Zone North')
        self.assertEqual(zone.default_fee, Decimal('35.00'))
        self.assertEqual(zone.created_by_id, self.admin.pk)
        self.assertEqual(zone.updated_by_id, self.admin.pk)
        self.assertEqual(zone.areas.get().area_name, 'North One')
        self.assertTrue(AuditLog.objects.filter(action='delivery_zone.create').exists())

    def test_invalid_create_form_shows_errors_and_saves_nothing(self):
        response = self.client.post(
            reverse('orders:delivery_zone_create'),
            _form_data(name='Bad Zone', default_fee='-5'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DeliveryZone.objects.filter(name='Bad Zone').exists())

    def test_admin_can_edit_zone_and_audit_log_is_written(self):
        zone = DeliveryZone.objects.create(name='Zone A', default_fee=20)
        DeliveryZoneArea.objects.create(zone=zone, area_name='Area One')
        response = self.client.post(
            reverse('orders:delivery_zone_edit', args=[zone.pk]),
            _form_data(
                name='Zone A Updated', default_fee='30.00',
                areas='Area One\nArea Two',
            ),
        )
        self.assertRedirects(response, reverse('orders:delivery_zone_list'))
        zone.refresh_from_db()
        self.assertEqual(zone.name, 'Zone A Updated')
        self.assertEqual(zone.default_fee, Decimal('30.00'))
        self.assertEqual(
            set(zone.areas.values_list('area_name', flat=True)),
            {'Area One', 'Area Two'},
        )
        self.assertTrue(AuditLog.objects.filter(action='delivery_zone.update').exists())

    def test_admin_can_deactivate_and_activate_zone_with_audit(self):
        zone = DeliveryZone.objects.create(name='Zone A')
        toggle_url = reverse('orders:delivery_zone_toggle_active', args=[zone.pk])

        response = self.client.post(toggle_url)
        self.assertRedirects(response, reverse('orders:delivery_zone_list'))
        zone.refresh_from_db()
        self.assertFalse(zone.is_active)
        self.assertTrue(AuditLog.objects.filter(action='delivery_zone.deactivate').exists())

        response = self.client.post(toggle_url)
        self.assertRedirects(response, reverse('orders:delivery_zone_list'))
        zone.refresh_from_db()
        self.assertTrue(zone.is_active)
        self.assertTrue(AuditLog.objects.filter(action='delivery_zone.activate').exists())

    def test_toggle_requires_post(self):
        zone = DeliveryZone.objects.create(name='Zone A')
        response = self.client.get(
            reverse('orders:delivery_zone_toggle_active', args=[zone.pk]),
        )
        self.assertEqual(response.status_code, 405)

    def test_toggle_rolls_back_when_audit_log_fails(self):
        zone = DeliveryZone.objects.create(name='Zone A')
        toggle_url = reverse('orders:delivery_zone_toggle_active', args=[zone.pk])
        with mock.patch(
            'apps.orders.views.log_action', side_effect=RuntimeError('boom'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(toggle_url)
        zone.refresh_from_db()
        self.assertTrue(zone.is_active)
        self.assertFalse(
            AuditLog.objects.filter(action='delivery_zone.deactivate').exists()
        )

    def test_sidebar_link_is_active_on_all_zone_routes(self):
        zone = DeliveryZone.objects.create(name='Zone A')
        urls = [
            reverse('orders:delivery_zone_list'),
            reverse('orders:delivery_zone_create'),
            reverse('orders:delivery_zone_edit', args=[zone.pk]),
        ]
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            html = response.content.decode()
            anchor = re.search(
                r'<a [^>]*aria-label="Delivery Zones"[^>]*>', html,
            ).group(0)
            self.assertIn('sidebar-link active', anchor, url)

    def test_sidebar_link_recognizes_toggle_route_name(self):
        from django.template.loader import render_to_string
        from django.urls import resolve
        from django.test import RequestFactory
        request = RequestFactory().post(
            reverse('orders:delivery_zone_toggle_active', args=[1]),
        )
        request.user = self.admin
        request.resolver_match = resolve(
            reverse('orders:delivery_zone_toggle_active', args=[1]),
        )
        html = render_to_string('base_admin.html', {}, request=request)
        anchor = re.search(
            r'<a [^>]*aria-label="Delivery Zones"[^>]*>', html,
        ).group(0)
        self.assertIn('sidebar-link active', anchor)


class DeliveryZoneHistoryTests(TestCase):

    def setUp(self):
        self.admin = _user('zone_history_admin', 'admin')
        establish_otp_proof(self.client, self.admin)

    def _order(self, zone):
        return Order.objects.create(
            customer_name='Delivery Customer',
            customer_phone='09171234567',
            order_type='delivery',
            delivery_address='123 Mabini Street',
            barangay='Barangay Malinis',
            delivery_zone=zone,
            delivery_zone_name=zone.name if zone else '',
            delivery_zone_area='Barangay Malinis',
            quoted_delivery_fee=Decimal('25.00'),
            delivery_fee=Decimal('25.00'),
            subtotal=Decimal('100.00'),
            total=Decimal('125.00'),
        )

    def test_editing_zone_does_not_change_order_snapshot_or_total(self):
        zone = DeliveryZone.objects.create(name='Zone A', default_fee=25)
        order = self._order(zone)

        self.client.post(
            reverse('orders:delivery_zone_edit', args=[zone.pk]),
            _form_data(
                name='Zone A Renamed', default_fee='60.00',
                areas='Barangay Malinis',
            ),
        )

        order.refresh_from_db()
        self.assertEqual(order.delivery_zone_name, 'Zone A')
        self.assertEqual(order.delivery_zone_area, 'Barangay Malinis')
        self.assertEqual(order.quoted_delivery_fee, Decimal('25.00'))
        self.assertEqual(order.delivery_fee, Decimal('25.00'))
        self.assertEqual(order.total, Decimal('125.00'))

    def test_deleting_empty_zone_keeps_order_snapshot_fields(self):
        zone = DeliveryZone.objects.create(name='Zone Empty', default_fee=25)
        order = self._order(zone)
        zone.delete()
        order.refresh_from_db()
        self.assertIsNone(order.delivery_zone_id)
        self.assertEqual(order.delivery_zone_name, 'Zone Empty')
        self.assertEqual(order.delivery_zone_area, 'Barangay Malinis')
        self.assertEqual(order.total, Decimal('125.00'))

    def test_new_order_fields_default_to_zero_even_for_old_style_orders(self):
        order = Order.objects.create(
            customer_name='Walk-in',
            order_type='dine_in',
            subtotal=Decimal('50.00'),
            total=Decimal('50.00'),
        )
        self.assertEqual(order.quoted_delivery_fee, Decimal('0'))
        self.assertEqual(order.delivery_fee, Decimal('0'))
        self.assertEqual(order.delivery_zone_name, '')
        self.assertEqual(order.delivery_zone_area, '')

    def test_delivery_fields_are_read_only_in_order_admin(self):
        fields = {
            'delivery_zone', 'delivery_zone_name', 'delivery_zone_area',
            'quoted_delivery_fee', 'delivery_fee',
            'delivery_fee_adjusted_by', 'delivery_fee_adjustment_reason',
        }
        self.assertTrue(fields.issubset(set(_ORDER_READONLY_BASE)))
        self.assertTrue(fields.issubset(set(_ORDER_READONLY_TERMINAL)))

        model_admin = OrderAdmin(Order, None)
        active_order = Order(
            customer_name='Active', order_type='dine_in',
            status='preparing',
        )
        self.assertTrue(fields.issubset(
            set(model_admin.get_readonly_fields(None, obj=active_order))
        ))
        terminal_order = Order(
            customer_name='Done', order_type='dine_in', status='completed',
        )
        self.assertTrue(fields.issubset(
            set(model_admin.get_readonly_fields(None, obj=terminal_order))
        ))
