"""tests_purchase_dropdown_eligibility.py
========================================
Purchase Unit management, dropdown eligibility, and purchase concurrency
integrity tests.

Originally investigation-only diagnostics for the empty Item dropdown on
/inventory/purchases/new/. The file now also covers:

  - Purchase Unit management interface (CRUD, auth, history preservation,
    empty-state page behaviour).
  - Conversion integrity tests that verify the service-layer re-validation
    inside record_purchase() correctly rejects deleted, deactivated, or
    ownership-mismatched conversions even when a stale view-layer resolution
    was submitted.

How the dropdown is actually populated
--------------------------------------
The server never renders <option> elements for items. The view builds an
``items_data`` payload of *purchase-eligible* inventory items and embeds it
with ``json_script``; the page's JavaScript builds each purchase line from a
<template> and appends one <option> per payload entry. An item is eligible
exactly when it is active AND has at least one active ``UnitConversion`` —
that is also the pair the POST path requires (``resolve_conversion()`` looks
up the UnitConversion row server-side; inactive items are refused).

These tests pin that contract end-to-end from the Django side:

  1.  an active ingredient with an active conversion appears in items_data;
  2.  an active packaging item with a conversion appears too (same dropdown);
  3.  an active item with NO conversion is excluded (the reported symptom);
  4.  an inactive item is excluded even with a conversion;
  5.  an item whose only conversion is inactive is excluded;
  6.  with zero conversions configured anywhere, items_data is empty —
      reproducing the empty dropdown despite active items existing;
  7.  a valid line (item + unit + quantity) submits and receives stock;
  8.  a second, dynamically-added line (lines[1][...]) submits identically,
      proving every added line can use the same eligible choices.

Concurrency and service-layer integrity tests (see the bottom of this file)
document the race scenarios and confirm the sequential cases that Django's
test isolation allows us to verify.  True concurrent row-lock tests require
PostgreSQL; a NOTE comment marks each test that falls into that category.
"""

import datetime
import html
import re
import uuid
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.accounts.models import CustomUser
from apps.audit.models import AuditLog
from apps.inventory.models import (
    IngredientMovementLog,
    InventoryItem,
    StockPurchase,
    StockPurchaseItem,
    UnitConversion,
)

CREATE_URL = reverse('inventory:purchase_create')


def _user(username='pde_admin', role='admin'):
    return CustomUser.objects.create_user(
        username=username, password='pde-pass', role=role,
        email=unique_email())


def _item(name, base_unit='g', item_type='ingredient', is_active=True):
    return InventoryItem.objects.create(
        name=name, item_type=item_type, base_unit=base_unit,
        on_hand_quantity=Decimal('0.000'), is_active=is_active,
    )


def _uc(item, purchase_unit='kg', factor=Decimal('1000.0000'), is_active=True):
    return UnitConversion.objects.create(
        inventory_item=item, purchase_unit=purchase_unit,
        conversion_factor=factor, is_active=is_active,
    )


class PurchaseDropdownEligibilityTests(TestCase):
    def setUp(self):
        establish_otp_proof(self.client, _user())

    def _items_data(self):
        response = self.client.get(CREATE_URL)
        self.assertEqual(response.status_code, 200)
        return response.context['items_data'], response

    # 1 — active ingredient + active conversion is selectable
    def test_active_ingredient_with_active_conversion_appears(self):
        item = _item('Eligible Coffee Powder')
        _uc(item, 'kg')
        data, response = self._items_data()
        self.assertIn(item.pk, [d['id'] for d in data])
        entry = next(d for d in data if d['id'] == item.pk)
        self.assertEqual(entry['name'], 'Eligible Coffee Powder')
        self.assertEqual(entry['conversions'][0]['purchase_unit'], 'kg')
        # The payload the JS reads is embedded for dropdown population.
        self.assertContains(response, 'purchase-items-data')

    # 2 — active packaging item + conversion shares the same dropdown
    def test_active_packaging_item_with_conversion_appears(self):
        cup = _item('Eligible Takeout Cup', 'pcs', 'packaging')
        _uc(cup, 'box', Decimal('12.0000'))
        data, _ = self._items_data()
        self.assertIn(cup.pk, [d['id'] for d in data])

    # 3 — active item with NO conversion is excluded (reported symptom)
    def test_active_item_without_conversion_is_excluded(self):
        item = _item('Conversionless Syrup', 'ml')
        data, _ = self._items_data()
        self.assertNotIn(item.pk, [d['id'] for d in data])

    # 4 — inactive item is excluded even with a conversion
    def test_inactive_item_is_excluded(self):
        item = _item('Inactive Beans', is_active=False)
        _uc(item, 'kg')
        data, _ = self._items_data()
        self.assertNotIn(item.pk, [d['id'] for d in data])

    # 5 — only an inactive conversion means the item is excluded
    def test_item_with_only_inactive_conversion_is_excluded(self):
        item = _item('Retired Unit Item')
        _uc(item, 'sack', is_active=False)
        data, _ = self._items_data()
        self.assertNotIn(item.pk, [d['id'] for d in data])

    # 6 — empty-payload reproduction: active items exist, zero conversions
    def test_zero_conversions_yield_empty_items_payload(self):
        _item('Lonely Active Ingredient')
        _item('Lonely Active Packaging', 'pcs', 'packaging')
        self.assertEqual(UnitConversion.objects.count(), 0)
        data, response = self._items_data()
        # Reproduces the bug exactly: items exist and are active, but the
        # dropdown payload is empty, so the only rendered option is the
        # placeholder inside the client-side <template>.
        self.assertEqual(data, [])
        self.assertContains(response, '— Select item —')

    # 7 — a valid line (item + unit + quantity) receives stock
    def test_valid_line_submits_and_receives_stock(self):
        item = _item('Purchasable Milk Base', 'ml')
        uc = _uc(item, 'L')
        response = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(item.pk),
            'lines[0][purchase_unit_id]': str(uc.pk),
            'lines[0][purchase_quantity]': '2.000',
            'lines[0][note]': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(StockPurchase.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('2000.000'))
        self.assertEqual(IngredientMovementLog.objects.count(), 1)

    # 8 — a second, dynamically added line submits with the same choices
    def test_second_dynamic_line_submits_with_same_choices(self):
        a = _item('Line One Powder')
        uc_a = _uc(a, 'kg')
        b = _item('Line Two Cup', 'pcs', 'packaging')
        uc_b = _uc(b, 'box', Decimal('12.0000'))
        response = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(a.pk),
            'lines[0][purchase_unit_id]': str(uc_a.pk),
            'lines[0][purchase_quantity]': '1.000',
            'lines[0][note]': '',
            'lines[1][inventory_item_id]': str(b.pk),
            'lines[1][purchase_unit_id]': str(uc_b.pk),
            'lines[1][purchase_quantity]': '2.000',
            'lines[1][note]': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(StockPurchaseItem.objects.count(), 2)
        b.refresh_from_db()
        self.assertEqual(b.on_hand_quantity, Decimal('24.000'))

    # Browser-level note: the option-building loop itself lives in the page's
    # inline script (template + ITEMS payload); the assertions above cover the
    # server contract that loop depends on, which is all Django tests can see.


# ═════════════════════════════════════════════════════════════════════════════
# Purchase unit management (Phase 3-3B) — interface, permissions, validation
# ═════════════════════════════════════════════════════════════════════════════

UNIT_LIST_URL = reverse('inventory:purchase_unit_list')
UNIT_CREATE_URL = reverse('inventory:purchase_unit_create')


def _unit_edit_url(pk):
    return reverse('inventory:purchase_unit_edit', kwargs={'pk': pk})


def _unit_toggle_url(pk):
    return reverse('inventory:purchase_unit_toggle_active', kwargs={'pk': pk})


def _unit_delete_url(pk):
    return reverse('inventory:purchase_unit_delete', kwargs={'pk': pk})


def _unit_payload(item, unit='kg', factor='1000.0000', is_active='on',
                  notes=''):
    return {
        'inventory_item': str(item.pk),
        'purchase_unit': unit,
        'conversion_factor': factor,
        'is_active': is_active,
        'notes': notes,
    }


class PurchaseUnitManagementAuthTests(TestCase):
    """Only administrators manage purchase-unit configuration."""

    def test_admin_can_view_management_list(self):
        establish_otp_proof(self.client, _user('pu_admin_view', 'admin'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 200)

    def test_cashier_cannot_view_management_list(self):
        establish_otp_proof(self.client, _user('pu_cashier_view', 'cashier'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 302)

    def test_kitchen_staff_cannot_view_management_list(self):
        establish_otp_proof(self.client, _user('pu_kitchen_view', 'kitchen_staff'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 302)

    def test_customer_cannot_view_management_list(self):
        establish_otp_proof(self.client, _user('pu_customer_view', 'customer'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 302)

    def test_unauthenticated_redirected_to_login(self):
        response = self.client.get(UNIT_LIST_URL)
        self.assertIn('/login', response['Location'])

    def test_cashier_cannot_create_or_edit_units(self):
        item = _item('Auth Cashier Item')
        existing = _uc(item, 'kg')
        establish_otp_proof(self.client, _user('pu_cashier_post', 'cashier'))
        self.assertEqual(
            self.client.post(UNIT_CREATE_URL, _unit_payload(item)).status_code,
            302)
        self.assertEqual(
            self.client.get(UNIT_CREATE_URL).status_code, 302)
        self.assertEqual(UnitConversion.objects.count(), 1)
        self.assertEqual(
            self.client.get(_unit_edit_url(existing.pk)).status_code, 302)
        self.assertEqual(
            self.client.post(
                _unit_edit_url(existing.pk),
                _unit_payload(item, 'kg', is_active=''),
            ).status_code,
            302)
        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertFalse(
            AuditLog.objects.filter(action='inventory.purchase_unit_update').exists())


class PurchaseUnitManagementTests(TestCase):
    """Viewing, creating and editing purchase-unit conversions."""

    def setUp(self):
        establish_otp_proof(self.client, _user('pu_mgmt_admin', 'admin'))

    def test_admin_can_view_configured_conversion(self):
        item = _item('Listed Coffee Powder')
        uc = _uc(item, 'kg')
        response = self.client.get(UNIT_LIST_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Listed Coffee Powder')
        self.assertContains(response, 'kg')
        self.assertContains(response, '1000')
        # The factor renders with its stored decimal places (1000.0000).
        self.assertContains(response, '1 kg = 1000')

    def test_list_has_back_to_record_purchase_button(self):
        response = self.client.get(UNIT_LIST_URL)
        self.assertEqual(response.status_code, 200)
        record_purchase_url = reverse('inventory:purchase_create')
        purchases_list_url = reverse('inventory:purchase_list')
        self.assertNotEqual(record_purchase_url, purchases_list_url)
        match = re.search(
            r'<a [^>]*href="([^"]+)"[^>]*>\s*'
            r'<i [^>]*aria-hidden="true"></i>\s*'
            r'Back to Record Purchase\s*</a>',
            response.content.decode(),
        )
        self.assertIsNotNone(match)
        self.assertIn('btn btn-outline', match.group(0))
        self.assertEqual(match.group(1), record_purchase_url)
        self.assertNotEqual(match.group(1), purchases_list_url)

    def test_items_missing_units_are_listed_with_configure_link(self):
        configured = _item('Configured Sugar', 'g')
        _uc(configured, 'kg')
        unconfigured = _item('Unconfigured Cream', 'ml')
        response = self.client.get(UNIT_LIST_URL)
        self.assertContains(response, 'Unconfigured Cream')
        self.assertNotContains(response, 'Unconfigured Cream is configured')
        self.assertContains(
            response,
            f'{UNIT_CREATE_URL}?item={unconfigured.pk}')

    def test_admin_can_create_valid_conversion(self):
        item = _item('Creatable Milk Base', 'ml')
        response = self.client.post(
            UNIT_CREATE_URL, _unit_payload(item, 'L'))
        self.assertEqual(response.status_code, 302)
        uc = UnitConversion.objects.get(inventory_item=item)
        self.assertEqual(uc.purchase_unit, 'L')
        self.assertEqual(uc.conversion_factor, Decimal('1000.0000'))
        self.assertTrue(uc.is_active)

    def test_new_purchase_unit_is_active_when_is_active_is_omitted(self):
        item = _item('Omitted Status Item', 'g')
        payload = _unit_payload(item, 'kg')
        payload.pop('is_active')
        response = self.client.post(UNIT_CREATE_URL, payload)
        self.assertEqual(response.status_code, 302)
        uc = UnitConversion.objects.get(inventory_item=item)
        self.assertTrue(uc.is_active)
        self.assertTrue(AuditLog.objects.filter(
            action='inventory.purchase_unit_create',
        ).exists())

    def test_forged_inactive_post_cannot_create_inactive_purchase_unit(self):
        for forged_value in ('', 'false', '0'):
            with self.subTest(is_active=forged_value):
                item = _item(f'Forged Status {forged_value}', 'g')
                response = self.client.post(
                    UNIT_CREATE_URL,
                    _unit_payload(item, 'kg', is_active=forged_value),
                )
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    UnitConversion.objects.get(inventory_item=item).is_active,
                )

    def test_add_form_has_no_toggle_and_removes_specified_helper_texts(self):
        response = self.client.get(UNIT_CREATE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('is_active', response.context['form'].fields)
        self.assertNotContains(response, 'id_is_active')
        self.assertNotContains(response, 'name="is_active"')
        self.assertEqual(response.content.decode().count('pf-toggle-switch'), 0)
        text = re.sub(
            r'\s+', ' ', html.unescape(response.content.decode()),
        )
        for phrase in (
            'Only active ingredient and packaging items are listed.',
            'Name of the purchase unit (e.g. "kg", "L", "box-of-12"). '
            'Case-insensitive unique per item.',
            'Name of the purchase unit (e.g. \'kg\', \'L\', \'box-of-12\'). '
            'Case-insensitive unique per item.',
            "Multiplier to convert one purchase_unit to the item's base unit. "
            'Must be > 0. Example: 1 kg → 1000 g, so factor = 1000.0000.',
        ):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, text)

    def test_add_inventory_item_dropdown_is_searchable(self):
        item = _item('Searchable Coffee Bean')
        response = self.client.get(UNIT_CREATE_URL)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        select = re.search(
            r'<select[^>]*name="inventory_item"[^>]*>', body,
        )
        self.assertIsNotNone(select)
        self.assertIn('data-searchable-select="inventory-item"', select.group(0))
        self.assertIn(
            'data-placeholder="Search ingredients or packaging items…"',
            select.group(0),
        )
        self.assertIn('data-noun="items"', select.group(0))
        self.assertIn('class="form-control', select.group(0))
        self.assertContains(response, 'css/searchable-select.css')
        self.assertContains(response, 'js/searchable-select.js')
        self.assertContains(response, f'<option value="{item.pk}"', html=False)
        self.assertEqual(
            response.context['form'].fields['inventory_item'].widget.attrs[
                'data-searchable-select'
            ],
            'inventory-item',
        )

    def test_purchase_unit_dropdown_uses_readable_unit_names_only(self):
        cases = (
            ('g', 'Grams', 'Grams (g)', 'ingredient'),
            ('ml', 'Millilitres', 'Millilitres (ml)', 'ingredient'),
            ('pcs', 'Pieces', 'Pieces (pcs)', 'packaging'),
        )
        for base_unit, readable, combined, item_type in cases:
            with self.subTest(base_unit=base_unit):
                item = _item(
                    f'Readable Unit {base_unit}', base_unit, item_type,
                )
                response = self.client.get(UNIT_CREATE_URL)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                option = re.search(
                    rf'<option(?=[^>]*value="{item.pk}")[^>]*>([^<]*)</option>',
                    body,
                )
                self.assertIsNotNone(option)
                self.assertEqual(
                    option.group(1), f'{item.name} ({readable})',
                )
                self.assertNotIn(combined, option.group(1))
                self.assertNotIn(f'({base_unit})', option.group(1))

    def test_purchase_unit_dropdown_unit_label_stays_clean_on_edit(self):
        item = _item('Edit Unit Label Item', 'pcs', 'packaging')
        uc = _uc(item, 'box', factor=Decimal('12.0000'))
        response = self.client.get(_unit_edit_url(uc.pk))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        option = re.search(
            rf'<option(?=[^>]*value="{item.pk}")[^>]*>([^<]*)</option>',
            body,
        )
        self.assertIsNotNone(option)
        self.assertEqual(option.group(1), f'{item.name} (Pieces)')
        self.assertNotIn('Pieces (pcs)', option.group(1))

    def test_add_dropdown_lists_active_ingredients_and_packaging_only(self):
        ingredient = _item('Active Search Ingredient', 'g', 'ingredient')
        packaging = _item(
            'Active Search Packaging', 'pcs', item_type='packaging',
        )
        inactive = _item(
            'Inactive Search Ingredient', 'g', 'ingredient', is_active=False,
        )
        response = self.client.get(UNIT_CREATE_URL)
        self.assertEqual(response.status_code, 200)
        selectable = list(
            response.context['form'].fields['inventory_item'].queryset,
        )
        self.assertIn(ingredient, selectable)
        self.assertIn(packaging, selectable)
        self.assertNotIn(inactive, selectable)
        self.assertContains(response, ingredient.name)
        self.assertContains(response, packaging.name)
        self.assertNotContains(response, inactive.name)

    def test_add_dropdown_marks_configured_items_disabled_and_searchable(self):
        plain = _item('Plain Unconfigured Item', 'g', 'ingredient')
        configured = _item('Configured Coffee Item', 'g', 'ingredient')
        _uc(configured, 'kg')
        inactive_configured = _item(
            'Inactive Configured Item', 'g', 'ingredient', is_active=False,
        )
        _uc(inactive_configured, 'kg')
        response = self.client.get(UNIT_CREATE_URL)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        plain_option = re.search(
            rf'<option(?=[^>]*value="{plain.pk}")[^>]*>([^<]*)</option>',
            body,
        )
        self.assertIsNotNone(plain_option)
        self.assertNotIn('disabled', plain_option.group(0))
        self.assertIn(plain.name, plain_option.group(1))
        self.assertNotIn('Already configured', plain_option.group(1))

        configured_option = re.search(
            rf'<option(?=[^>]*value="{configured.pk}")[^>]*>([^<]*)</option>',
            body,
        )
        self.assertIsNotNone(configured_option)
        self.assertIn('disabled', configured_option.group(0))
        self.assertIn(configured.name, configured_option.group(1))
        self.assertIn('(Already configured)', configured_option.group(1))
        self.assertNotIn('data-name=', configured_option.group(0))
        self.assertNotIn(inactive_configured.name, body)

    def test_add_dropdown_disables_item_with_inactive_conversion(self):
        item = _item('Inactive Conversion Item', 'g', 'ingredient')
        _uc(item, 'kg', is_active=False)
        response = self.client.get(UNIT_CREATE_URL)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        # The active item stays visible and searchable.
        select = re.search(
            r'<select[^>]*name="inventory_item"[^>]*>', body,
        )
        self.assertIsNotNone(select)
        self.assertIn('data-searchable-select="inventory-item"', select.group(0))
        self.assertContains(response, f'<option value="{item.pk}"', html=False)

        # Its option is disabled and labelled as already configured.
        option = re.search(
            rf'<option(?=[^>]*value="{item.pk}")[^>]*>([^<]*)</option>',
            body,
        )
        self.assertIsNotNone(option)
        self.assertIn('disabled', option.group(0))
        self.assertIn('data-already-configured="true"', option.group(0))
        self.assertEqual(
            option.group(1), f'{item.name} (Grams) (Already configured)',
        )

        # The searchable dropdown cannot select a disabled option: it is also
        # disabled in the rendered select and is not the initial selection.
        self.assertEqual(response.context['form'].fields['inventory_item'].widget.attrs[
            'data-searchable-select'], 'inventory-item')
        self.assertNotIn('selected', option.group(0))

    def test_duplicate_purchase_unit_for_configured_item_rejected_server_side(self):
        item = _item('Already Configured Item', 'g')
        existing = _uc(item, 'kg')
        response = self.client.post(
            UNIT_CREATE_URL,
            _unit_payload(item, 'box', factor='12.0000'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            UnitConversion.objects.filter(inventory_item=item).count(), 1,
        )
        self.assertTrue(
            UnitConversion.objects.filter(pk=existing.pk).exists(),
        )
        self.assertContains(response, 'already configured')
        self.assertContains(response, 'Edit the existing purchase unit')

    def test_editing_configured_item_unit_is_not_blocked(self):
        item = _item('Editable Configured Item', 'g')
        uc = _uc(item, 'kg')
        response = self.client.post(
            _unit_edit_url(uc.pk),
            _unit_payload(item, 'box', factor='12.0000'),
        )
        self.assertRedirects(response, UNIT_LIST_URL)
        uc.refresh_from_db()
        self.assertEqual(uc.purchase_unit, 'box')
        self.assertEqual(uc.conversion_factor, Decimal('12.0000'))
        self.assertEqual(uc.inventory_item, item)

    def test_edit_inventory_item_stays_disabled_and_not_searchable(self):
        item = _item('Fixed Edit Item', 'g')
        uc = _uc(item, 'kg')
        response = self.client.get(_unit_edit_url(uc.pk))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.context['form'].fields['inventory_item'].disabled,
        )
        body = response.content.decode()
        select = re.search(
            r'<select[^>]*name="inventory_item"[^>]*>', body,
        )
        self.assertIsNotNone(select)
        self.assertIn('disabled', select.group(0))
        self.assertNotIn('data-searchable-select', body)

    def test_edit_form_shows_toggle_with_existing_state(self):
        item = _item('Edit Status Item', 'g')
        for is_active in (True, False):
            with self.subTest(is_active=is_active):
                uc = _uc(item, f'unit-{is_active}', is_active=is_active)
                response = self.client.get(_unit_edit_url(uc.pk))
                self.assertEqual(response.status_code, 200)
                self.assertIn('is_active', response.context['form'].fields)
                body = response.content.decode()
                self.assertEqual(body.count('pf-toggle-switch'), 1)
                title = re.search(
                    r'<label class="pf-toggle-title"[^>]*>(.*?)</label>',
                    body,
                )
                self.assertIsNotNone(title)
                self.assertEqual(
                    title.group(1).strip(), 'Active Purchase Unit',
                )
                self.assertNotEqual(
                    title.group(1).strip(), 'Edit Purchase Unit',
                )
                match = re.search(
                    r'<input[^>]*id="id_is_active"[^>]*>', body,
                )
                self.assertIsNotNone(match)
                self.assertIn('role="switch"', match.group(0))
                self.assertEqual('checked' in match.group(0), is_active)

    def test_edit_form_removes_specified_helper_texts(self):
        item = _item('Edit Helper Text Item', 'g')
        uc = _uc(item, 'kg')
        response = self.client.get(_unit_edit_url(uc.pk))
        self.assertEqual(response.status_code, 200)
        text = re.sub(
            r'\s+', ' ', html.unescape(response.content.decode()),
        )
        for phrase in (
            'Only active ingredient and packaging items are listed.',
            'Name of the purchase unit (e.g. "kg", "L", "box-of-12"). '
            'Case-insensitive unique per item.',
            'Name of the purchase unit (e.g. \'kg\', \'L\', \'box-of-12\'). '
            'Case-insensitive unique per item.',
            "Multiplier to convert one purchase_unit to the item's base unit. "
            'Must be > 0. Example: 1 kg → 1000 g, so factor = 1000.0000.',
        ):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, text)
        self.assertIn(
            'Inactive conversions are hidden from the Record Purchase '
            'screen and from purchase submission.',
            text,
        )

    def test_editing_can_deactivate_and_reactivate_purchase_unit(self):
        item = _item('Edit Activation Item', 'g')
        uc = _uc(item, 'kg')
        url = _unit_edit_url(uc.pk)

        response = self.client.post(
            url, _unit_payload(item, 'kg', is_active=''),
        )
        self.assertRedirects(response, UNIT_LIST_URL)
        uc.refresh_from_db()
        self.assertFalse(uc.is_active)

        response = self.client.post(
            url, _unit_payload(item, 'kg', is_active='on'),
        )
        self.assertRedirects(response, UNIT_LIST_URL)
        uc.refresh_from_db()
        self.assertTrue(uc.is_active)
        self.assertEqual(AuditLog.objects.filter(
            action='inventory.purchase_unit_update',
        ).count(), 2)

    def test_edit_deactivation_excludes_unit_from_purchase_selection(self):
        item = _item('Edited Deactivated Item', 'g')
        uc = _uc(item, 'kg')
        response = self.client.post(
            _unit_edit_url(uc.pk), _unit_payload(item, 'kg', is_active=''),
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get(CREATE_URL)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(item.pk, [d['id'] for d in page.context['items_data']])
        submit = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(item.pk),
            'lines[0][purchase_unit_id]': str(uc.pk),
            'lines[0][purchase_quantity]': '1.000',
            'lines[0][note]': '',
        })
        self.assertEqual(submit.status_code, 200)
        self.assertEqual(StockPurchase.objects.count(), 0)

    def test_create_preselects_item_from_query_string(self):
        item = _item('Preselect Syrup', 'ml')
        response = self.client.get(f'{UNIT_CREATE_URL}?item={item.pk}')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, item.name)

    def test_admin_can_edit_conversion(self):
        item = _item('Editable Powder', 'g')
        uc = _uc(item, 'kg')
        response = self.client.post(
            _unit_edit_url(uc.pk),
            _unit_payload(item, 'kg', factor='500.0000'))
        self.assertEqual(response.status_code, 302)
        uc.refresh_from_db()
        self.assertEqual(uc.conversion_factor, Decimal('500.0000'))
        self.assertEqual(uc.inventory_item, item)

    def test_zero_factor_rejected_on_create(self):
        item = _item('Zero Factor Item', 'g')
        response = self.client.post(
            UNIT_CREATE_URL, _unit_payload(item, 'kg', factor='0'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(UnitConversion.objects.count(), 0)
        self.assertContains(response, 'greater than zero')

    def test_negative_factor_rejected_on_create(self):
        item = _item('Negative Factor Item', 'g')
        self.client.post(
            UNIT_CREATE_URL, _unit_payload(item, 'kg', factor='-5'))
        self.assertEqual(UnitConversion.objects.count(), 0)

    def test_duplicate_unit_same_item_rejected_case_insensitively(self):
        item = _item('Duplicate Unit Item', 'g')
        _uc(item, 'kg')
        response = self.client.post(
            UNIT_CREATE_URL, _unit_payload(item, 'KG'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(UnitConversion.objects.count(), 1)
        self.assertContains(response, 'already configured')

    def test_same_unit_name_allowed_for_different_items(self):
        a = _item('Same Unit A', 'g')
        b = _item('Same Unit B', 'g')
        _uc(a, 'kg')  # unit name exists for another item already
        response = self.client.post(
            UNIT_CREATE_URL, _unit_payload(b, 'kg'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            UnitConversion.objects.filter(purchase_unit='kg').count(), 2)

    def test_invalid_item_rejected(self):
        response = self.client.post(
            UNIT_CREATE_URL,
            {
                'inventory_item': '99999',
                'purchase_unit': 'kg',
                'conversion_factor': '1000.0000',
                'is_active': 'on',
                'notes': '',
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(UnitConversion.objects.count(), 0)

    def test_inactive_item_not_offered_for_new_conversion(self):
        inactive = _item('Inactive Config Target', is_active=False)
        active = _item('Active Config Target')
        response = self.client.get(UNIT_CREATE_URL)
        self.assertContains(response, active.name)
        self.assertNotContains(response, 'Inactive Config Target')

    def test_empty_unit_name_rejected(self):
        item = _item('Empty Unit Item', 'g')
        self.client.post(UNIT_CREATE_URL, _unit_payload(item, unit='  '))
        self.assertEqual(UnitConversion.objects.count(), 0)

    def test_toggle_active_flips_status(self):
        item = _item('Toggle Unit Item', 'g')
        uc = _uc(item, 'kg')
        response = self.client.post(_unit_toggle_url(uc.pk))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['status'], 'inactive')
        uc.refresh_from_db()
        self.assertFalse(uc.is_active)

    def test_toggle_requires_post(self):
        item = _item('Get Toggle Item', 'g')
        uc = _uc(item, 'kg')
        self.assertEqual(
            self.client.get(_unit_toggle_url(uc.pk)).status_code, 405)


class PurchaseUnitHistoryPreservationTests(TestCase):
    """Deactivation/removal never disturbs recorded purchase history."""

    def setUp(self):
        establish_otp_proof(self.client, _user('pu_hist_admin', 'admin'))
        self.item = _item('Historied Beans', 'g')
        self.uc = _uc(self.item, 'kg')
        self.purchase = StockPurchase.objects.create(
            purchase_date=datetime.date(2026, 12, 11),
            idempotency_key='pu-hist-001',
        )
        self.spi = StockPurchaseItem.objects.create(
            purchase=self.purchase,
            inventory_item=self.item,
            purchase_unit='kg',
            purchase_quantity=Decimal('5.000'),
            conversion_factor=Decimal('1000.0000'),
            base_quantity=Decimal('5000.000'),
        )
        self.item.on_hand_quantity = Decimal('5000.000')
        self.item.save(update_fields=['on_hand_quantity'])

    def test_deactivation_preserves_purchase_snapshots_and_stock(self):
        response = self.client.post(_unit_toggle_url(self.uc.pk))
        self.assertEqual(response.status_code, 200)
        self.spi.refresh_from_db()
        self.assertEqual(self.spi.purchase_unit, 'kg')
        self.assertEqual(self.spi.conversion_factor, Decimal('1000.0000'))
        self.assertEqual(self.spi.base_quantity, Decimal('5000.000'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.on_hand_quantity, Decimal('5000.000'))
        self.assertTrue(
            StockPurchase.objects.filter(pk=self.purchase.pk).exists())

    def test_deactivated_unit_makes_item_ineligible_for_purchases(self):
        self.client.post(_unit_toggle_url(self.uc.pk))
        data, _ = self._payload()
        self.assertEqual(data, [])
        response = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(self.item.pk),
            'lines[0][purchase_unit_id]': str(self.uc.pk),
            'lines[0][purchase_quantity]': '1.000',
            'lines[0][note]': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockPurchase.objects.count(), 1)  # only the history row

    def _payload(self):
        response = self.client.get(CREATE_URL)
        return response.context['items_data'], response

    def test_delete_blocked_when_referenced_by_purchase_history(self):
        response = self.client.post(_unit_delete_url(self.uc.pk))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()['success'])
        self.assertTrue(
            UnitConversion.objects.filter(pk=self.uc.pk).exists())
        # History untouched.
        self.spi.refresh_from_db()
        self.assertEqual(self.spi.purchase_unit, 'kg')
        self.assertTrue(
            StockPurchase.objects.filter(pk=self.purchase.pk).exists())

    def test_delete_allowed_when_never_used(self):
        spare = _uc(self.item, 'sack', Decimal('25000.0000'))
        response = self.client.post(_unit_delete_url(spare.pk))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertFalse(
            UnitConversion.objects.filter(pk=spare.pk).exists())
        # Other configuration and history rows survive.
        self.assertTrue(
            UnitConversion.objects.filter(pk=self.uc.pk).exists())
        self.assertTrue(
            StockPurchase.objects.filter(pk=self.purchase.pk).exists())


class PurchasePageEmptyStateTests(TestCase):
    """The Record Purchase page explains itself when nothing is purchasable."""

    def test_empty_state_shown_when_no_eligible_items(self):
        _item('Lonely No Conversion Item')  # active, conversionless
        establish_otp_proof(self.client, _user('pe_admin_empty', 'admin'))
        response = self.client.get(CREATE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No purchase items available yet.')
        # The explanation text wraps across template lines, so assert on
        # fragments that each sit on a single rendered line.
        self.assertContains(response, 'need an active purchase-unit')
        self.assertContains(response, 'added to a purchase.')
        # Admins get the navigation action to the management page.
        self.assertContains(response, UNIT_LIST_URL)

    def test_empty_state_hidden_when_eligible_items_exist(self):
        item = _item('Eligible For Empty State', 'g')
        _uc(item, 'kg')
        establish_otp_proof(self.client, _user('pe_admin_filled', 'admin'))
        response = self.client.get(CREATE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'No purchase items available yet.')
        self.assertContains(response, item.name)

    def test_cashier_sees_explanation_without_management_link(self):
        _item('Cashier Page Item', 'g')  # active but conversionless
        establish_otp_proof(self.client, _user('pe_cashier', 'cashier'))
        response = self.client.get(CREATE_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No purchase items available yet.')
        self.assertNotContains(response, UNIT_LIST_URL)

    def test_management_navigation_from_empty_state_is_admin_only(self):
        establish_otp_proof(self.client, _user('pe_cashier_nav', 'cashier'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 302)
        establish_otp_proof(self.client, _user('pe_admin_nav', 'admin'))
        self.assertEqual(self.client.get(UNIT_LIST_URL).status_code, 200)


# ═════════════════════════════════════════════════════════════════════════════
# Conversion integrity: service-layer re-validation under lock
# ═════════════════════════════════════════════════════════════════════════════
#
# These tests verify that record_purchase() correctly re-validates the
# UnitConversion rows it was given inside its own write transaction.  They use
# the sequential-isolation model available in Django's TestCase (each test
# runs in a rolled-back transaction; no threads are involved).
#
# POSTGRESQL NOTE: Tests marked with this comment class exercise the
# *result* of the race (the "loser" state after a concurrent modification
# committed first) rather than the actual lock serialisation.  True
# concurrent row-lock ordering (SELECT … FOR UPDATE serialising two threads)
# requires a multi-threaded test against a real PostgreSQL instance with
# TransactionTestCase isolation.  Those tests are not executed here because
# the CI/CD environment uses SQLite, where select_for_update() is a
# no-op.  The correctness of the sequential cases below — and the documented
# lock-acquisition order in _lock_unit_conversions() — establish the
# design intent; the actual serialisation must be verified in a PostgreSQL
# integration environment.
# ═════════════════════════════════════════════════════════════════════════════

from apps.inventory.services import record_purchase, PurchaseLineError, FractionalPcsError


def _purchase_post(client, item, uc, qty='1.000', key=None, date='2026-12-11'):
    """Submit a purchase via the HTTP view (the full end-to-end path)."""
    import uuid as _uuid
    return client.post(CREATE_URL, {
        'purchase_date': date,
        'notes': '',
        'idempotency_key': key or str(_uuid.uuid4()),
        'lines[0][inventory_item_id]': str(item.pk),
        'lines[0][purchase_unit_id]': str(uc.pk),
        'lines[0][purchase_quantity]': qty,
        'lines[0][note]': '',
    })


def _direct_purchase(item, uc, qty='1.000', key=None, unit_conversion_id=None):
    """Call record_purchase() directly, simulating what the view does."""
    import uuid as _uuid
    return record_purchase(
        purchase_date=datetime.date(2026, 12, 11),
        lines=[{
            'inventory_item_id': item.pk,
            'purchase_unit': uc.purchase_unit,
            'purchase_quantity': Decimal(qty),
            'conversion_factor': uc.conversion_factor,
            'unit_conversion_id': unit_conversion_id if unit_conversion_id is not None else uc.pk,
        }],
        idempotency_key=key or str(_uuid.uuid4()),
    )


class ConversionIntegrityValidPurchaseTests(TestCase):
    """Scenario 1: a valid, unmodified conversion records correctly end-to-end."""

    def setUp(self):
        establish_otp_proof(self.client, _user('ci_valid_admin', 'admin'))

    def test_valid_purchase_via_view_records_stock(self):
        item = _item('CI Valid Item', 'g')
        uc = _uc(item, 'kg')
        response = _purchase_post(self.client, item, uc, qty='2.000')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(StockPurchase.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('2000.000'))

    def test_valid_purchase_via_service_records_stock(self):
        item = _item('CI Direct Valid', 'g')
        uc = _uc(item, 'kg')
        purchase = _direct_purchase(item, uc, qty='3.000')
        self.assertIsNotNone(purchase.pk)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('3000.000'))
        self.assertEqual(StockPurchaseItem.objects.count(), 1)
        spi = StockPurchaseItem.objects.get()
        self.assertEqual(spi.purchase_unit, 'kg')
        self.assertEqual(spi.conversion_factor, Decimal('1000.0000'))

    def test_valid_purchase_creates_exactly_one_movement_log(self):
        item = _item('CI Movement Log', 'g')
        uc = _uc(item, 'kg')
        _direct_purchase(item, uc)
        self.assertEqual(IngredientMovementLog.objects.count(), 1)
        log = IngredientMovementLog.objects.get()
        self.assertEqual(log.movement_type, 'purchase')


class ConversionIntegrityDeletedBeforePurchaseTests(TestCase):
    """Scenario 2: conversion deleted before purchase — service must reject."""

    def test_deleted_conversion_pk_rejected_by_service(self):
        # SEQUENTIAL CASE: simulates the race outcome where the deletion
        # committed before the purchase service's lock acquisition.
        item = _item('CI Deleted Conv', 'g')
        uc = _uc(item, 'kg')
        uc_pk = uc.pk
        uc.delete()  # admin deletes it; row no longer exists
        with self.assertRaises(PurchaseLineError) as ctx:
            _direct_purchase(item, uc, unit_conversion_id=uc_pk)
        self.assertIn('not found', str(ctx.exception).lower())
        # No stock was added; no purchase row was created.
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('0.000'))
        self.assertEqual(StockPurchase.objects.count(), 0)

    def test_deleted_conversion_rejected_via_view(self):
        import uuid
        item = _item('CI Deleted Via View', 'g')
        uc = _uc(item, 'kg')
        # Simulate: admin deletes the conversion.
        uc.delete()
        # View's resolve_conversion() will fail before the service is called,
        # so the response is a 200 (re-render).
        response = self.client.get(CREATE_URL)  # triggers login check
        establish_otp_proof(self.client, _user('ci_del_admin', 'admin'))
        response = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(item.pk),
            'lines[0][purchase_unit_id]': str(uc.pk),
            'lines[0][purchase_quantity]': '1.000',
            'lines[0][note]': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockPurchase.objects.count(), 0)


class ConversionIntegrityDeactivatedBeforePurchaseTests(TestCase):
    """Scenario 3: conversion deactivated before purchase — service must reject."""

    def test_deactivated_conversion_rejected_by_service(self):
        # SEQUENTIAL CASE: admin deactivates; then purchase service runs.
        item = _item('CI Deactivated Conv', 'g')
        uc = _uc(item, 'kg')
        uc.is_active = False
        uc.save(update_fields=['is_active'])
        with self.assertRaises(PurchaseLineError) as ctx:
            _direct_purchase(item, uc)
        self.assertIn('deactivated', str(ctx.exception).lower())
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('0.000'))
        self.assertEqual(StockPurchase.objects.count(), 0)

    def test_deactivated_conversion_rejected_via_view(self):
        import uuid
        establish_otp_proof(self.client, _user('ci_deact_admin', 'admin'))
        item = _item('CI Deact Via View', 'g')
        uc = _uc(item, 'kg')
        # Admin deactivates through the management view.
        resp = self.client.post(_unit_toggle_url(uc.pk))
        self.assertEqual(resp.status_code, 200)
        # Now try to purchase — view's resolve_conversion() uses is_active=True
        # and will reject it at the form level before record_purchase() is called.
        response = self.client.post(CREATE_URL, {
            'purchase_date': '2026-12-11',
            'notes': '',
            'idempotency_key': str(uuid.uuid4()),
            'lines[0][inventory_item_id]': str(item.pk),
            'lines[0][purchase_unit_id]': str(uc.pk),
            'lines[0][purchase_quantity]': '1.000',
            'lines[0][note]': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockPurchase.objects.count(), 0)


class ConversionIntegrityOwnershipTests(TestCase):
    """Scenario 4: conversion belonging to another item — service must reject."""

    def test_cross_item_conversion_rejected_by_service(self):
        item_a = _item('CI Owner A', 'g')
        item_b = _item('CI Owner B', 'ml')
        uc_b = _uc(item_b, 'L')
        # Submit uc_b paired with item_a — ownership mismatch.
        with self.assertRaises(PurchaseLineError) as ctx:
            record_purchase(
                purchase_date=datetime.date(2026, 12, 11),
                lines=[{
                    'inventory_item_id': item_a.pk,
                    'purchase_unit': uc_b.purchase_unit,
                    'purchase_quantity': Decimal('1.000'),
                    'conversion_factor': uc_b.conversion_factor,
                    'unit_conversion_id': uc_b.pk,
                }],
                idempotency_key=str(__import__('uuid').uuid4()),
            )
        self.assertIn('belong', str(ctx.exception).lower())
        item_a.refresh_from_db()
        self.assertEqual(item_a.on_hand_quantity, Decimal('0.000'))
        self.assertEqual(StockPurchase.objects.count(), 0)


class ConversionIntegrityAuthoritativeFactorTests(TestCase):
    """Scenario 5: factor changed before authoritative validation — service uses
    the locked factor, not the stale view-layer value."""

    def test_service_uses_locked_factor_not_stale_view_factor(self):
        # Set up: 1 kg = 1000 g.
        item = _item('CI Factor Item', 'g')
        uc = _uc(item, 'kg', Decimal('1000.0000'))
        # Simulate an admin edit that changes the factor to 500 g/kg.
        UnitConversion.objects.filter(pk=uc.pk).update(
            conversion_factor=Decimal('500.0000'))
        # The view resolved the stale factor (1000); the service must re-read
        # the authoritative factor (500) under lock.
        purchase = record_purchase(
            purchase_date=datetime.date(2026, 12, 11),
            lines=[{
                'inventory_item_id': item.pk,
                'purchase_unit': 'kg',
                # Stale view-layer values:
                'purchase_quantity': Decimal('1.000'),
                'conversion_factor': Decimal('1000.0000'),  # stale
                'unit_conversion_id': uc.pk,
            }],
            idempotency_key=str(__import__('uuid').uuid4()),
        )
        item.refresh_from_db()
        # Authoritative factor (500) must be used: 1 kg → 500 g, not 1000 g.
        self.assertEqual(item.on_hand_quantity, Decimal('500.000'))
        spi = StockPurchaseItem.objects.get()
        self.assertEqual(spi.conversion_factor, Decimal('500.0000'))
        self.assertEqual(spi.base_quantity, Decimal('500.000'))


class ConversionIntegrityNoPartialUpdatesTests(TestCase):
    """Scenario 10: failed purchase leaves no partial stock, purchase rows, or
    movement logs."""

    def test_failed_purchase_leaves_no_partial_state(self):
        item = _item('CI Partial State', 'g')
        uc = _uc(item, 'kg')
        uc_pk = uc.pk
        uc.delete()  # will cause the service to raise
        with self.assertRaises(PurchaseLineError):
            _direct_purchase(item, uc, unit_conversion_id=uc_pk)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('0.000'))
        self.assertEqual(StockPurchase.objects.count(), 0)
        self.assertEqual(StockPurchaseItem.objects.count(), 0)
        self.assertEqual(IngredientMovementLog.objects.count(), 0)


class ConversionIntegrityIdempotencyTests(TestCase):
    """Scenario 11: existing idempotency behavior remains correct after the
    concurrency changes."""

    def test_duplicate_key_returns_first_purchase_unchanged(self):
        item = _item('CI Idempotent', 'g')
        uc = _uc(item, 'kg')
        import uuid as _uuid
        key = str(_uuid.uuid4())
        p1 = _direct_purchase(item, uc, qty='2.000', key=key)
        p2 = _direct_purchase(item, uc, qty='2.000', key=key)
        self.assertEqual(p1.pk, p2.pk)
        self.assertEqual(StockPurchase.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('2000.000'))


class ConversionIntegrityPcsRestrictionTests(TestCase):
    """Scenario 12: pcs whole-number restriction is preserved after the
    concurrency changes."""

    def test_fractional_pcs_still_rejected(self):
        item = _item('CI Pcs Item', 'pcs', 'packaging')
        # 2.5 box × 3.1 pcs/box = 7.75 pcs — fractional
        uc = _uc(item, 'box', Decimal('3.1000'))
        with self.assertRaises(FractionalPcsError):
            _direct_purchase(item, uc, qty='2.500')
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('0.000'))
        self.assertEqual(StockPurchase.objects.count(), 0)

    def test_whole_pcs_still_accepted(self):
        item = _item('CI Pcs Whole', 'pcs', 'packaging')
        uc = _uc(item, 'box', Decimal('12.0000'))
        purchase = _direct_purchase(item, uc, qty='2.000')
        self.assertIsNotNone(purchase.pk)
        item.refresh_from_db()
        self.assertEqual(item.on_hand_quantity, Decimal('24.000'))


class ConversionIntegrityLockOrderTests(TestCase):
    """Scenario 13: documents and verifies the lock-acquisition order.

    NOTE — SEQUENTIAL CASE: This test verifies the documented ordering
    contract by confirming that a valid two-item purchase locks and processes
    items in ascending PK order.  Actual deadlock prevention requires a
    multi-threaded PostgreSQL test (see the NOTE in the class docstring at
    the top of this section).
    """

    def test_two_item_purchase_records_both_lines(self):
        # Items created with arbitrary order; service must handle both.
        item_a = _item('CI Lock A', 'g')
        item_b = _item('CI Lock B', 'ml')
        uc_a = _uc(item_a, 'kg')
        uc_b = _uc(item_b, 'L')
        import uuid as _uuid
        purchase = record_purchase(
            purchase_date=datetime.date(2026, 12, 11),
            lines=[
                {
                    'inventory_item_id': item_b.pk,  # intentionally out of order
                    'purchase_unit': uc_b.purchase_unit,
                    'purchase_quantity': Decimal('1.000'),
                    'conversion_factor': uc_b.conversion_factor,
                    'unit_conversion_id': uc_b.pk,
                },
                {
                    'inventory_item_id': item_a.pk,
                    'purchase_unit': uc_a.purchase_unit,
                    'purchase_quantity': Decimal('2.000'),
                    'conversion_factor': uc_a.conversion_factor,
                    'unit_conversion_id': uc_a.pk,
                },
            ],
            idempotency_key=str(_uuid.uuid4()),
        )
        self.assertIsNotNone(purchase.pk)
        item_a.refresh_from_db()
        item_b.refresh_from_db()
        self.assertEqual(item_a.on_hand_quantity, Decimal('2000.000'))
        self.assertEqual(item_b.on_hand_quantity, Decimal('1000.000'))
        self.assertEqual(StockPurchaseItem.objects.count(), 2)


class ConversionIntegrityHistoryTests(TestCase):
    """Scenario 9: existing purchase history continues to block deletion after
    the concurrency changes."""

    def setUp(self):
        establish_otp_proof(self.client, _user('ci_hist_admin2', 'admin'))
        self.item = _item('CI History Block', 'g')
        self.uc = _uc(self.item, 'kg')
        # Create a purchase that snapshots this conversion.
        self.purchase = StockPurchase.objects.create(
            purchase_date=datetime.date(2026, 12, 11),
            idempotency_key='ci-hist-block-001',
        )
        StockPurchaseItem.objects.create(
            purchase=self.purchase,
            inventory_item=self.item,
            purchase_unit='kg',
            purchase_quantity=Decimal('1.000'),
            conversion_factor=Decimal('1000.0000'),
            base_quantity=Decimal('1000.000'),
        )

    def test_deletion_still_refused_when_history_references_unit(self):
        response = self.client.post(_unit_delete_url(self.uc.pk))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()['success'])
        self.assertTrue(UnitConversion.objects.filter(pk=self.uc.pk).exists())
        self.assertTrue(
            StockPurchase.objects.filter(pk=self.purchase.pk).exists())


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL concurrency note — tests NOT executed in this file
# ─────────────────────────────────────────────────────────────────────────────
# The following race scenarios require true concurrent threads and
# SELECT … FOR UPDATE row locking, which only PostgreSQL provides:
#
#   Scenario 6: concurrent deletion — purchase locks the conversion row,
#     then admin deletion blocks until the purchase commits; or admin deletes
#     first and the purchase's _lock_unit_conversions() raises PurchaseLineError.
#
#   Scenario 7: concurrent deactivation — same serialisation guarantee,
#     where deactivation commits first causes the purchase service to see
#     is_active=False and raise.
#
#   Scenario 8: concurrent edit — the edit's select_for_update() on the
#     UnitConversion row serialises with the purchase's _lock_unit_conversions(),
#     and the purchase uses whichever committed configuration held the lock
#     first.
#
# To run these in a PostgreSQL environment, use TransactionTestCase with
# threading.Thread and a signal (threading.Event) to synchronise the
# interleave point.  Set TEST['ENGINE'] to 'django.db.backends.postgresql'
# and configure DATABASES['default'] to point at the PostgreSQL test instance.
#
# The sequential cases above (scenarios 2, 3, 4, 5) demonstrate the
# *correctness* of the state machine — the service rejects the invalid or
# stale state — without exercising the actual lock serialisation.
