"""
tests_packaging_profile_components.py
=====================================
Packaging Profile component (recipe) workflow tests.

Covers:
  1.  Create a profile with one component.
  2.  Create a profile with multiple components.
  3.  The component dropdown lists only existing packaging inventory items.
  4.  Invalid, zero, and negative quantities are rejected.
  5.  Editing a profile shows and updates its saved components.
  6.  Components can be added and removed while editing.
  7.  The same inventory item cannot appear twice in one profile.
  8.  Submitted values survive a validation error.
  9.  Order placement deducts every component's quantity from its inventory item.
  10. Existing packaging rules and explicit No Packaging still resolve.

All fixtures are synthetic. No real inventory or order data is used.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction as db_transaction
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
from apps.inventory.services import COMPONENT_SOURCE_PACKAGING, resolve_plan
from apps.menu.models import Category, Product
from apps.orders.models import Order, OrderItem
from apps.orders.services import place_order_inventory

User = get_user_model()
_PASSWORD = 'test-ppcomp-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'ppcomp_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _category():
    name = f'PPCompCat_{_uid()}'
    return Category.objects.create(name=name, slug=name.lower())


def _product(name=None, fee='0.00'):
    return Product.objects.create(
        category=_category(),
        name=name or f'PPCompProd_{_uid()}',
        price=Decimal('65.00'),
        stock_quantity=0,
        takeout_packaging_fee=Decimal(fee),
    )


def _packaging(name=None, on_hand='500.000', is_active=True):
    return InventoryItem.objects.create(
        name=name or f'PPCompPkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal(on_hand),
        is_active=is_active,
    )


def _ingredient(name=None, on_hand='1000.000'):
    return InventoryItem.objects.create(
        name=name or f'PPCompIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal(on_hand),
    )


def _pending_profile(name=None, revision=1):
    return PackagingProfile.objects.create(
        name=name or f'PPCompProfile_{_uid()}',
        status=PackagingProfile.STATUS_PENDING,
        revision=revision,
    )


def _approved_profile(name=None, revision=1):
    return PackagingProfile.objects.create(
        name=name or f'PPCompProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=revision,
        approved_at=timezone.now(),
        approval_note='Synthetic component test',
    )


def _recipe_with_items(product, items):
    recipe = Recipe.objects.create(
        product=product,
        size='none',
        status=Recipe.STATUS_APPROVED,
        revision=1,
        approved_at=timezone.now(),
        approval_note='Synthetic component test',
    )
    for inv_item, qty in items:
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=inv_item, quantity=Decimal(qty),
        )
    return recipe


def _formset(rows, initial=0, prefix='items'):
    """Build the POST data for the profile component formset.

    rows: list of dicts with inventory_item / quantity, and optionally
          id (existing row) and DELETE.
    """
    data = {
        f'{prefix}-TOTAL_FORMS':   str(len(rows)),
        f'{prefix}-INITIAL_FORMS': str(initial),
        f'{prefix}-MIN_NUM_FORMS': '0',
        f'{prefix}-MAX_NUM_FORMS': '1000',
    }
    for index, row in enumerate(rows):
        if row.get('id'):
            data[f'{prefix}-{index}-id'] = str(row['id'])
        data[f'{prefix}-{index}-inventory_item'] = str(row['inventory_item'])
        data[f'{prefix}-{index}-quantity'] = str(row['quantity'])
        if row.get('DELETE'):
            data[f'{prefix}-{index}-DELETE'] = 'on'
    return data


class PackagingProfileComponentViewTests(TestCase):

    def setUp(self):
        self.user = _user()
        establish_otp_proof(self.client, self.user)

    # ── 1. One component ──────────────────────────────────────────────────────
    def test_create_profile_with_one_component(self):
        pkg = _packaging()
        data = {'name': f'Rice Meal Set {_uid()}', 'revision': '1'}
        data.update(_formset([{'inventory_item': pkg.pk, 'quantity': '1.000'}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        profile = PackagingProfile.objects.get(name=data['name'])
        self.assertRedirects(
            response, reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        self.assertEqual(profile.items.count(), 1)
        line = profile.items.get()
        self.assertEqual(line.inventory_item, pkg)
        self.assertEqual(line.quantity, Decimal('1.000'))
        # The test user is an Owner, so the saved profile is approved at once.
        self.assertEqual(profile.status, PackagingProfile.STATUS_APPROVED)

    # ── 2. Multiple components ────────────────────────────────────────────────
    def test_create_profile_with_multiple_components(self):
        styro = _packaging(name='Styrofoam Container')
        spoon = _packaging(name='Plastic Spoon')
        fork = _packaging(name='Plastic Fork')
        bag = _packaging(name='Plastic Bag')
        data = {'name': f'Rice Meal Takeout Set {_uid()}', 'revision': '1'}
        data.update(_formset([
            {'inventory_item': styro.pk, 'quantity': '1.000'},
            {'inventory_item': spoon.pk, 'quantity': '1.000'},
            {'inventory_item': fork.pk, 'quantity': '1.000'},
            {'inventory_item': bag.pk, 'quantity': '1.000'},
        ]))
        self.client.post(reverse('inventory:packaging_profile_create'), data)
        profile = PackagingProfile.objects.get(name=data['name'])
        self.assertEqual(profile.items.count(), 4)
        self.assertCountEqual(
            profile.items.values_list('inventory_item__name', flat=True),
            ['Styrofoam Container', 'Plastic Spoon', 'Plastic Fork', 'Plastic Bag'],
        )

    # ── 3. Only existing packaging items ──────────────────────────────────────
    def test_dropdown_lists_only_active_packaging_items(self):
        pkg = _packaging(name=f'OnlyPkg_{_uid()}')
        ingredient = _ingredient(name=f'NotPkg_{_uid()}')
        inactive = _packaging(name=f'InactivePkg_{_uid()}', is_active=False)
        response = self.client.get(reverse('inventory:packaging_profile_create'))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(str(pkg.pk), body)
        self.assertIn(pkg.name, body)
        self.assertNotIn(ingredient.name, body)
        self.assertNotIn(inactive.name, body)

    def test_create_rejects_ingredient_as_component(self):
        ingredient = _ingredient()
        data = {'name': f'Bad Component {_uid()}', 'revision': '1'}
        data.update(_formset([{'inventory_item': ingredient.pk, 'quantity': '1.000'}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())

    # ── 4. Invalid quantities and empty profile ───────────────────────────────
    def test_zero_quantity_rejected(self):
        pkg = _packaging()
        data = {'name': f'Zero Qty {_uid()}', 'revision': '1'}
        data.update(_formset([{'inventory_item': pkg.pk, 'quantity': '0'}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())
        self.assertContains(response, 'Quantity must be greater than zero.')

    def test_negative_quantity_rejected(self):
        pkg = _packaging()
        data = {'name': f'Negative Qty {_uid()}', 'revision': '1'}
        data.update(_formset([{'inventory_item': pkg.pk, 'quantity': '-2'}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())

    def test_missing_quantity_rejected(self):
        pkg = _packaging()
        data = {'name': f'No Qty {_uid()}', 'revision': '1'}
        data.update(_formset([{'inventory_item': pkg.pk, 'quantity': ''}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())

    def test_empty_profile_rejected(self):
        data = {'name': f'Empty Profile {_uid()}', 'revision': '1'}
        data.update(_formset([]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())
        self.assertContains(response, 'Add at least one packaging inventory item')

    # ── 5. Editing a profile ──────────────────────────────────────────────────
    def test_edit_page_shows_saved_components(self):
        profile = _pending_profile()
        pkg_a = _packaging(name=f'EditA_{_uid()}')
        pkg_b = _packaging(name=f'EditB_{_uid()}')
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=pkg_a, quantity=Decimal('2.000'))
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=pkg_b, quantity=Decimal('3.000'))
        response = self.client.get(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, pkg_a.name)
        self.assertContains(response, pkg_b.name)
        self.assertContains(response, 'value="2.000"')
        self.assertContains(response, 'value="3.000"')

    def test_edit_updates_existing_component_quantity(self):
        profile = _pending_profile()
        pkg = _packaging()
        line = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=pkg, quantity=Decimal('1.000'))
        data = {'name': profile.name, 'revision': str(profile.revision)}
        data.update(_formset(
            [{'id': line.pk, 'inventory_item': pkg.pk, 'quantity': '4.000'}],
            initial=1,
        ))
        response = self.client.post(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), data,
        )
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal('4.000'))
        self.assertEqual(profile.items.count(), 1)

    # ── 6. Add and remove components while editing ────────────────────────────
    def test_edit_adds_and_removes_components(self):
        profile = _pending_profile()
        keep = _packaging()
        drop = _packaging()
        add = _packaging()
        keep_line = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=keep, quantity=Decimal('1.000'))
        drop_line = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=drop, quantity=Decimal('1.000'))
        data = {'name': profile.name, 'revision': str(profile.revision)}
        data.update(_formset(
            [
                {'id': keep_line.pk, 'inventory_item': keep.pk, 'quantity': '5.000'},
                {'id': drop_line.pk, 'inventory_item': drop.pk,
                 'quantity': '1.000', 'DELETE': True},
                {'inventory_item': add.pk, 'quantity': '2.000'},
            ],
            initial=2,
        ))
        response = self.client.post(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), data,
        )
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        items = PackagingProfileItem.objects.filter(profile=profile)
        self.assertEqual(items.count(), 2)
        self.assertEqual(
            items.get(inventory_item=keep).quantity, Decimal('5.000'))
        self.assertFalse(items.filter(inventory_item=drop).exists())
        self.assertEqual(
            items.get(inventory_item=add).quantity, Decimal('2.000'))

    # ── 7. Duplicate components ───────────────────────────────────────────────
    def test_duplicate_component_in_create_rejected(self):
        pkg = _packaging()
        data = {'name': f'Duplicate Create {_uid()}', 'revision': '1'}
        data.update(_formset([
            {'inventory_item': pkg.pk, 'quantity': '1.000'},
            {'inventory_item': pkg.pk, 'quantity': '2.000'},
        ]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagingProfile.objects.filter(name=data['name']).exists())
        self.assertContains(response, 'appears more than once')

    def test_duplicate_component_in_edit_rejected(self):
        profile = _pending_profile()
        pkg_a = _packaging()
        pkg_b = _packaging()
        line_a = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=pkg_a, quantity=Decimal('1.000'))
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=pkg_b, quantity=Decimal('1.000'))
        data = {'name': profile.name, 'revision': str(profile.revision)}
        data.update(_formset(
            [
                {'id': line_a.pk, 'inventory_item': pkg_a.pk, 'quantity': '1.000'},
                {'inventory_item': pkg_a.pk, 'quantity': '2.000'},
            ],
            initial=2,
        ))
        response = self.client.post(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already has a line in this profile')
        self.assertEqual(profile.items.count(), 2)

    # ── 8. Submitted values preserved ─────────────────────────────────────────
    def test_values_preserved_after_validation_error(self):
        pkg = _packaging()
        name = f'Keep This Name {_uid()}'
        data = {'name': name, 'revision': '7'}
        data.update(_formset([{'inventory_item': pkg.pk, 'quantity': '0'}]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, name)
        # The revision field is not shown at all.
        self.assertNotContains(response, 'Revision Number')
        self.assertNotContains(response, 'id="id_revision"')
        self.assertContains(response, f'value="{pkg.pk}" selected')
        self.assertFalse(PackagingProfile.objects.filter(name=name).exists())


class PackagingProfileDeductionTests(TestCase):
    """Profile use during order processing and unchanged rule behaviour."""

    def _placeable_product(self, packaging_rows, fee='0.00', no_packaging=False):
        product = _product(fee=fee)
        product.inventory_tracking_mode = Product.INVENTORY_TRACKING_INGREDIENT
        product.save(update_fields=['inventory_tracking_mode'])
        ingredient = _ingredient(on_hand='1000.000')
        _recipe_with_items(product, [(ingredient, '10.000')])
        profile = _approved_profile()
        for inv_item, qty in packaging_rows:
            PackagingProfileItem.objects.create(
                profile=profile, inventory_item=inv_item, quantity=Decimal(qty),
            )
        ProductPackagingRule.objects.create(
            product=product, size='none', order_type='dine_in',
            profile=None if no_packaging else profile,
            no_packaging=no_packaging,
        )
        return product, ingredient, profile

    @staticmethod
    def _order(product, quantity=1):
        order = Order.objects.create(
            customer_name='PP Component Deduction', order_type='dine_in',
        )
        OrderItem.objects.create(
            order=order, product=product, product_name=product.name,
            category_name=product.category.name,
            packaging_eligible=False, size='none', quantity=quantity,
            unit_price=Decimal('65.00'), subtotal=Decimal('65.00') * quantity,
            inventory_mode=OrderItem.INVENTORY_MODE_INGREDIENT,
        )
        return order

    # ── 9. Correct deduction for every component ──────────────────────────────
    def test_order_deducts_each_component_quantity(self):
        container = _packaging(on_hand='100.000')
        spoon = _packaging(on_hand='100.000')
        product, ingredient, _ = self._placeable_product(
            [(container, '1.000'), (spoon, '2.000')], fee='0.00',
        )
        order = self._order(product, quantity=3)
        with db_transaction.atomic():
            place_order_inventory(order.pk)

        container.refresh_from_db()
        spoon.refresh_from_db()
        ingredient.refresh_from_db()
        # 1 per unit × 3 units, and 2 per unit × 3 units.
        self.assertEqual(container.reserved_quantity, Decimal('3.000'))
        self.assertEqual(spoon.reserved_quantity, Decimal('6.000'))
        self.assertEqual(ingredient.reserved_quantity, Decimal('30.000'))
        # A zero packaging fee must not block the deduction.
        product.refresh_from_db()
        self.assertEqual(product.takeout_packaging_fee, Decimal('0.00'))

    def test_zero_fee_does_not_block_packaging_deduction(self):
        cup = _packaging(on_hand='100.000')
        product, _, _ = self._placeable_product(
            [(cup, '1.000')], fee='0.00',
        )
        order = self._order(product, quantity=1)
        with db_transaction.atomic():
            place_order_inventory(order.pk)
        cup.refresh_from_db()
        self.assertEqual(cup.reserved_quantity, Decimal('1.000'))

    # ── 10. Existing rules and No Packaging behaviour ─────────────────────────
    def test_rule_with_profile_resolves_all_components(self):
        cup = _packaging()
        lid = _packaging()
        product, _, profile = self._placeable_product(
            [(cup, '1.000'), (lid, '1.000')],
        )
        plan = resolve_plan(product.pk, 'none', 'dine_in')
        packaging = [
            c for c in plan.components
            if c.component_source == COMPONENT_SOURCE_PACKAGING
        ]
        self.assertEqual(len(packaging), 2)
        self.assertEqual(plan.packaging_rule.profile_id, profile.pk)
        self.assertCountEqual(
            [c.inventory_item.pk for c in packaging], [cup.pk, lid.pk],
        )

    def test_no_packaging_rule_still_resolves_without_packaging(self):
        product, _, _ = self._placeable_product([], no_packaging=True)
        plan = resolve_plan(product.pk, 'none', 'dine_in')
        packaging = [
            c for c in plan.components
            if c.component_source == COMPONENT_SOURCE_PACKAGING
        ]
        self.assertEqual(packaging, [])
        self.assertTrue(plan.packaging_rule.no_packaging)

    def test_no_packaging_order_reserves_nothing(self):
        product, ingredient, _ = self._placeable_product([], no_packaging=True)
        order = self._order(product, quantity=2)
        with db_transaction.atomic():
            place_order_inventory(order.pk)
        ingredient.refresh_from_db()
        self.assertEqual(ingredient.reserved_quantity, Decimal('20.000'))


class PackagingProfileNavigationTests(TestCase):
    """The detail and list pages must expose a way to edit a profile."""

    def setUp(self):
        self.user = _user()
        establish_otp_proof(self.client, self.user)

    def test_detail_page_shows_edit_button_for_pending(self):
        profile = _pending_profile()
        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        body = response.content.decode()
        self.assertIn(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), body,
        )
        self.assertIn('Edit Profile', body)

    def test_list_page_shows_edit_link_for_pending(self):
        profile = _pending_profile()
        response = self.client.get(reverse('inventory:packaging_profile_list'))
        body = response.content.decode()
        self.assertIn(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), body,
        )

    def test_detail_page_shows_new_revision_for_approved(self):
        profile = _approved_profile()
        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        body = response.content.decode()
        self.assertIn(
            reverse('inventory:packaging_profile_revision_create',
                    args=[profile.pk]), body,
        )
        # An approved profile stays read-only: no direct edit link.
        self.assertNotIn(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), body,
        )

    def test_list_page_shows_new_revision_for_approved(self):
        profile = _approved_profile()
        response = self.client.get(reverse('inventory:packaging_profile_list'))
        body = response.content.decode()
        self.assertIn(
            reverse('inventory:packaging_profile_revision_create',
                    args=[profile.pk]), body,
        )

    def test_edit_url_loads_pending_profile(self):
        profile = _pending_profile()
        response = self.client.get(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, profile.name)

    def test_revision_creates_editable_pending_copy(self):
        # A Cashier's revision waits for the Owner and stays editable.
        establish_otp_proof(self.client, _user(role='cashier'))
        name = f'RevCopyProfile_{_uid()}'
        profile = _approved_profile(name=name, revision=1)
        cup = _packaging()
        lid = _packaging()
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=cup, quantity=Decimal('1.000'),
        )
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=lid, quantity=Decimal('2.000'),
        )

        response = self.client.post(
            reverse('inventory:packaging_profile_revision_create',
                    args=[profile.pk]),
        )
        draft = PackagingProfile.objects.get(name=name, revision=2)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[draft.pk]),
        )
        self.assertEqual(draft.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(draft.items.count(), 2)
        self.assertEqual(
            draft.items.get(inventory_item=lid).quantity, Decimal('2.000'),
        )
        # The source revision is unchanged.
        profile.refresh_from_db()
        self.assertEqual(profile.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(profile.items.count(), 2)

        # The copied pending profile is editable through the normal edit page.
        edit = self.client.get(
            reverse('inventory:packaging_profile_edit', args=[draft.pk]),
        )
        self.assertEqual(edit.status_code, 200)

    def test_revision_rejects_pending_profile(self):
        profile = _pending_profile()
        response = self.client.post(
            reverse('inventory:packaging_profile_revision_create',
                    args=[profile.pk]),
        )
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        self.assertEqual(
            PackagingProfile.objects.filter(name=profile.name).count(), 1,
        )

    def test_revision_number_is_max_plus_one(self):
        # Cashier: no automatic approval, so the copy is simply revision 3.
        establish_otp_proof(self.client, _user(role='cashier'))
        name = f'RevNumProfile_{_uid()}'
        approved = _approved_profile(name=name, revision=1)
        PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        self.client.post(
            reverse('inventory:packaging_profile_revision_create',
                    args=[approved.pk]),
        )
        self.assertTrue(
            PackagingProfile.objects.filter(name=name, revision=3).exists(),
        )
