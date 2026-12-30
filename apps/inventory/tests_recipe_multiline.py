"""Multi-row recipe creation and editable revision tests.

Covers:

  1.  Creating a recipe with multiple ingredients in one submit.
  2.  Editing the quantities of several ingredients in a revision.
  3.  Adding and removing ingredients in a revision.
  4.  The revision form shows the copied ingredient lines (and creates nothing
      just by being opened).
  5.  The Owner submits a modified revision → approved, previous retired,
      older revisions kept.
  6.  The Cashier submits a modified revision → "Needs Approval", previous
      approved revision stays active.
  7.  Validation errors keep the entered rows.
  8.  A failed save or approval leaves the previous revision untouched.
  9.  No inventory stock is deducted by creating or revising a recipe.

All fixtures are synthetic. No real inventory or order data is used.
"""

from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import InventoryItem, Recipe, RecipeItem
from apps.inventory.services import RecipeConfigError
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-rows-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'rows_{role}_{_uid()}',
        password=_PASSWORD,
        role=role,
        email=unique_email(),
    )


def _product():
    name = f'RowsProd_{_uid()}'
    category = Category.objects.create(name=f'RowsCat_{_uid()}', slug=name.lower())
    return Product.objects.create(
        category=category, name=name, price=Decimal('50.00'), stock_quantity=0,
    )


def _ingredient(unit=InventoryItem.BASE_UNIT_G):
    return InventoryItem.objects.create(
        name=f'RowsIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=unit,
        on_hand_quantity=Decimal('1000.000'),
        reserved_quantity=Decimal('0.000'),
    )


def _recipe(product, status=Recipe.STATUS_DRAFT, revision=1):
    return Recipe.objects.create(
        product=product, size='none',
        status=status, revision=revision,
        approved_at=timezone.now() if status == Recipe.STATUS_APPROVED else None,
        approval_note='Synthetic' if status == Recipe.STATUS_APPROVED else '',
    )


def _line(recipe, ingredient, quantity='10.000'):
    return RecipeItem.objects.create(
        recipe=recipe, inventory_item=ingredient, quantity=Decimal(quantity),
    )


def _formset_data(rows, prefix='items', initial=0):
    data = {
        f'{prefix}-TOTAL_FORMS': str(len(rows)),
        f'{prefix}-INITIAL_FORMS': str(initial),
        f'{prefix}-MIN_NUM_FORMS': '0',
        f'{prefix}-MAX_NUM_FORMS': '1000',
    }
    for index, row in enumerate(rows):
        data[f'{prefix}-{index}-inventory_item'] = str(row['inventory_item'])
        data[f'{prefix}-{index}-quantity'] = str(row['quantity'])
    return data


class RecipeMultiRowCreateTests(TestCase):
    """Case 1 and 9: create a recipe with several ingredient rows."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.product = _product()
        self.ing_a = _ingredient()
        self.ing_b = _ingredient()
        self.ing_c = _ingredient(InventoryItem.BASE_UNIT_ML)

    def _payload(self, rows):
        data = {
            'product': self.product.pk,
            'size': 'none',
            'revision': '1',
        }
        data.update(_formset_data(rows))
        return data

    def test_owner_creates_recipe_with_multiple_ingredients(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(reverse('inventory:recipe_create'), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
            {'inventory_item': self.ing_b.pk, 'quantity': '5.500'},
            {'inventory_item': self.ing_c.pk, 'quantity': '250.000'},
        ]))

        recipe = Recipe.objects.get(product=self.product)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(recipe.status, Recipe.STATUS_APPROVED)
        quantities = {
            ri.inventory_item_id: ri.quantity for ri in recipe.items.all()
        }
        self.assertEqual(quantities, {
            self.ing_a.pk: Decimal('10.000'),
            self.ing_b.pk: Decimal('5.500'),
            self.ing_c.pk: Decimal('250.000'),
        })

    def test_cashier_create_with_multiple_ingredients_needs_approval(self):
        establish_otp_proof(self.client, self.cashier)
        self.client.post(reverse('inventory:recipe_create'), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
            {'inventory_item': self.ing_b.pk, 'quantity': '2.000'},
        ]))

        recipe = Recipe.objects.get(product=self.product)
        self.assertEqual(recipe.status, Recipe.STATUS_PENDING)
        self.assertEqual(recipe.items.count(), 2)

    def test_duplicate_ingredient_rows_are_refused(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(reverse('inventory:recipe_create'), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
            {'inventory_item': self.ing_a.pk, 'quantity': '3.000'},
        ]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'appears more than once')
        self.assertFalse(Recipe.objects.filter(product=self.product).exists())

    def test_recipe_creation_does_not_change_stock(self):
        before = {
            item.pk: (item.on_hand_quantity, item.reserved_quantity)
            for item in (self.ing_a, self.ing_b, self.ing_c)
        }
        establish_otp_proof(self.client, self.owner)
        self.client.post(reverse('inventory:recipe_create'), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
            {'inventory_item': self.ing_b.pk, 'quantity': '5.000'},
        ]))

        for item in (self.ing_a, self.ing_b, self.ing_c):
            item.refresh_from_db()
            self.assertEqual(
                (item.on_hand_quantity, item.reserved_quantity), before[item.pk],
            )

    def test_create_page_has_add_and_remove_controls(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(reverse('inventory:recipe_create'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Add Another Ingredient')
        self.assertContains(response, 'ri-remove')
        self.assertContains(response, 'recipe-unit-map')


class RecipeRevisionFormTests(TestCase):
    """Cases 2, 3, 4, 5 and 6: editable revisions."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.product = _product()
        self.ing_a = _ingredient()
        self.ing_b = _ingredient()
        self.ing_c = _ingredient()
        self.approved = _recipe(
            self.product, status=Recipe.STATUS_APPROVED, revision=1,
        )
        self.line_a = _line(self.approved, self.ing_a, '10.000')
        self.line_b = _line(self.approved, self.ing_b, '4.000')

    def _revision_url(self):
        return reverse('inventory:recipe_revision_create', args=[self.approved.pk])

    def _payload(self, rows):
        return _formset_data(rows)

    # ── 4. The form shows the copied lines and creates nothing ──────────────
    def test_revision_form_is_editable_and_shows_copied_lines(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(self._revision_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ing_a.name)
        self.assertContains(response, self.ing_b.name)
        self.assertContains(response, 'value="10"')
        self.assertContains(response, 'value="4"')
        self.assertContains(response, 'Add Another Ingredient')
        self.assertContains(response, 'Save and Approve Revision')
        # Opening the form stores nothing and approves nothing.
        self.assertEqual(Recipe.objects.filter(product=self.product).count(), 1)
        self.approved.refresh_from_db()
        self.assertEqual(self.approved.status, Recipe.STATUS_APPROVED)
        self.assertEqual(self.approved.revision, 1)

    def test_cashier_revision_form_label(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(self._revision_url())
        self.assertContains(response, 'Submit for Approval')

    # ── 2. Edit quantities of several ingredients ───────────────────────────
    def test_owner_changes_several_quantities(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '12.500'},
            {'inventory_item': self.ing_b.pk, 'quantity': '6.250'},
        ]))

        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, Recipe.STATUS_APPROVED)
        self.assertEqual(new.items.count(), 2)
        quantities = {
            ri.inventory_item_id: ri.quantity for ri in new.items.all()
        }
        self.assertEqual(quantities, {
            self.ing_a.pk: Decimal('12.500'),
            self.ing_b.pk: Decimal('6.250'),
        })

    # ── 3. Add and remove ingredients ───────────────────────────────────────
    def test_revision_adds_and_removes_ingredients(self):
        establish_otp_proof(self.client, self.cashier)
        self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
            {'inventory_item': self.ing_c.pk, 'quantity': '1.000'},
        ]))

        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertEqual(
            sorted(ri.inventory_item_id for ri in new.items.all()),
            sorted([self.ing_a.pk, self.ing_c.pk]),
        )
        # The source revision still has its own lines.
        self.assertEqual(
            sorted(ri.inventory_item_id for ri in self.approved.items.all()),
            sorted([self.ing_a.pk, self.ing_b.pk]),
        )

    # ── 5. Owner: approved at once, previous retired, history kept ─────────
    def test_owner_revision_is_approved_and_previous_retired(self):
        older = _recipe(self.product, status=Recipe.STATUS_RETIRED, revision=5)
        establish_otp_proof(self.client, self.owner)
        self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '11.000'},
        ]))

        new = Recipe.objects.get(product=self.product, revision=6)
        self.approved.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(new.status, Recipe.STATUS_APPROVED)
        self.assertEqual(new.approved_by, self.owner)
        self.assertEqual(self.approved.status, Recipe.STATUS_RETIRED)
        self.assertEqual(older.status, Recipe.STATUS_RETIRED)
        self.assertTrue(Recipe.objects.filter(pk=older.pk).exists())

    # ── 6. Cashier: pending, previous stays active ─────────────────────────
    def test_cashier_revision_is_pending_and_previous_stays_active(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_b.pk, 'quantity': '9.000'},
        ]))

        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, Recipe.STATUS_PENDING)
        self.approved.refresh_from_db()
        self.assertEqual(self.approved.status, Recipe.STATUS_APPROVED)
        self.assertEqual(
            Recipe.objects.filter(
                product=self.product, status=Recipe.STATUS_APPROVED,
            ).count(),
            1,
        )
        self.assertEqual(
            list(new.items.values_list('inventory_item_id', flat=True)),
            [self.ing_b.pk],
        )

    # ── 7. Validation errors keep the entered rows ─────────────────────────
    def test_validation_error_keeps_entered_values(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '3.000'},
            {'inventory_item': self.ing_a.pk, 'quantity': '7.000'},
        ]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'appears more than once')
        self.assertContains(response, 'value="3.000"')
        self.assertContains(response, 'value="7.000"')
        self.assertFalse(Recipe.objects.filter(product=self.product, revision=2).exists())
        self.approved.refresh_from_db()
        self.assertEqual(self.approved.status, Recipe.STATUS_APPROVED)

    def test_zero_quantity_is_refused_and_values_are_kept(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '0.000'},
        ]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'greater than zero')
        self.assertFalse(Recipe.objects.filter(product=self.product, revision=2).exists())

    def test_revision_without_rows_is_refused(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(self._revision_url(), self._payload([]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'at least one ingredient')
        self.assertFalse(Recipe.objects.filter(product=self.product, revision=2).exists())

    # ── 8. A failed save or approval changes nothing ───────────────────────
    def test_failed_approval_rolls_back_the_revision(self):
        establish_otp_proof(self.client, self.owner)
        with mock.patch(
            'apps.inventory.views.approve_recipe',
            side_effect=RecipeConfigError('Simulated approval failure'),
        ):
            response = self.client.post(self._revision_url(), self._payload([
                {'inventory_item': self.ing_a.pk, 'quantity': '13.000'},
            ]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Simulated approval failure')
        self.assertFalse(Recipe.objects.filter(product=self.product, revision=2).exists())
        self.approved.refresh_from_db()
        self.assertEqual(self.approved.status, Recipe.STATUS_APPROVED)
        self.assertEqual(self.approved.items.count(), 2)

    def test_second_submission_does_not_create_another_revision(self):
        establish_otp_proof(self.client, self.cashier)
        payload = self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '10.000'},
        ])
        self.client.post(self._revision_url(), payload)
        self.client.post(self._revision_url(), payload)

        self.assertEqual(
            Recipe.objects.filter(product=self.product, revision__gte=2).count(), 1,
        )

    # ── 9. No stock movement from a revision ───────────────────────────────
    def test_revision_does_not_change_stock(self):
        before = {
            item.pk: (item.on_hand_quantity, item.reserved_quantity)
            for item in (self.ing_a, self.ing_b, self.ing_c)
        }
        establish_otp_proof(self.client, self.owner)
        self.client.post(self._revision_url(), self._payload([
            {'inventory_item': self.ing_a.pk, 'quantity': '20.000'},
            {'inventory_item': self.ing_c.pk, 'quantity': '2.000'},
        ]))

        for item in (self.ing_a, self.ing_b, self.ing_c):
            item.refresh_from_db()
            self.assertEqual(
                (item.on_hand_quantity, item.reserved_quantity), before[item.pk],
            )
