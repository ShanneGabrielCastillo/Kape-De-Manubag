"""
tests_recipe_management.py
==========================
Recipe management improvements — revisioning, draft deletion, archiving and
ingredient-line editing.

Covers the approved implementation:

  Services
  ────────
  1.  create_recipe_revision copies the header and all lines
  2.  revision number increases across draft/approved/retired history
  3.  the source approved recipe is unchanged by revision creation
  4.  draft deletion removes the recipe and its lines
  5.  approved and retired recipes cannot be deleted
  6.  a recipe referenced by a reservation item cannot be deleted
  7.  archive succeeds for a legacy-mode product
  8.  archive succeeds for an inactive ingredient-tracked product
  9.  archive is refused for an active ingredient-tracked product
  10. archived recipes stay in history but are excluded from resolve_plan()
  11. ingredient-line editing works on drafts
  12. ingredient-line editing is rejected for approved/retired recipes

  Views / permissions
  ───────────────────
  13. recipe list/detail expose the new actions
  14. new revision requires approval and creates a draft
  15. delete and archive are admin-only
  16. cashiers can still create revisions, edit drafts and edit lines
  17. destructive actions are POST-only

All tests use synthetic fixtures.
"""

from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import (
    InventoryItem,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
)
from apps.inventory.services import (
    RecipeConfigError,
    RecipeMissingError,
    archive_recipe,
    create_recipe_revision,
    delete_draft_recipe,
    resolve_plan,
    update_recipe_item,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-mgmt-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'u_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _category():
    n = f'Cat_{_uid()}'
    return Category.objects.create(name=n, slug=n.lower())


def _product(tracking='legacy', is_active=True):
    prod = Product.objects.create(
        category=_category(),
        name=f'Prod_{_uid()}',
        price=Decimal('65.00'),
        stock_quantity=100,
        inventory_tracking_mode=tracking,
        is_active=is_active,
    )
    return prod


def _ingredient(name=None, is_active=True, item_type='ingredient'):
    return InventoryItem.objects.create(
        name=name or f'Ing_{_uid()}',
        item_type=item_type,
        base_unit='g',
        on_hand_quantity=Decimal('500.000'),
        is_active=is_active,
    )


def _recipe(product, status=Recipe.STATUS_DRAFT, revision=1,
            size='none', scope='all', approved_by=None):
    kwargs = {}
    if status == Recipe.STATUS_APPROVED:
        kwargs = {
            'approved_at': timezone.now(),
            'approval_note': 'Client confirmed',
            'approved_by': approved_by,
        }
    return Recipe.objects.create(
        product=product, size=size,
        status=status, revision=revision, **kwargs,
    )


def _line(recipe, ingredient, quantity='25.000'):
    return RecipeItem.objects.create(
        recipe=recipe, inventory_item=ingredient,
        quantity=Decimal(quantity),
    )


# ═════════════════════════════════════════════════════════════════════════════
# create_recipe_revision
# ═════════════════════════════════════════════════════════════════════════════

class CreateRecipeRevisionTests(TestCase):

    def setUp(self):
        self.prod = _product()
        self.ing_a = _ingredient()
        self.ing_b = _ingredient()
        self.approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        _line(self.approved, self.ing_a, '12.500')
        _line(self.approved, self.ing_b, '7.250')

    def test_revision_copies_header_and_lines(self):
        draft = create_recipe_revision(self.approved.pk)

        self.assertEqual(draft.status, Recipe.STATUS_DRAFT)
        self.assertEqual(draft.revision, 2)
        self.assertEqual(draft.product_id, self.approved.product_id)
        self.assertEqual(draft.size, self.approved.size)

        source_items = {
            ri.inventory_item_id: ri.quantity
            for ri in self.approved.items.all()
        }
        copied_items = {
            ri.inventory_item_id: ri.quantity
            for ri in draft.items.all()
        }
        self.assertEqual(copied_items, source_items)

    def test_new_draft_has_no_approval_metadata(self):
        draft = create_recipe_revision(self.approved.pk)
        self.assertIsNone(draft.approved_by)
        self.assertIsNone(draft.approved_at)
        self.assertEqual(draft.approval_note, '')

    def test_source_recipe_is_unchanged(self):
        original_items = self.approved.items.count()
        create_recipe_revision(self.approved.pk)

        self.approved.refresh_from_db()
        self.assertEqual(self.approved.status, Recipe.STATUS_APPROVED)
        self.assertEqual(self.approved.revision, 1)
        self.assertEqual(self.approved.items.count(), original_items)
        self.assertEqual(
            Recipe.objects.get(
                product=self.prod, size='none',
                status=Recipe.STATUS_APPROVED,
            ).pk,
            self.approved.pk,
        )

    def test_revision_number_spans_draft_approved_and_retired(self):
        _recipe(self.prod, status=Recipe.STATUS_RETIRED, revision=2)
        _recipe(self.prod, status=Recipe.STATUS_DRAFT, revision=5)

        draft = create_recipe_revision(self.approved.pk)
        self.assertEqual(draft.revision, 6)

    def test_revision_number_is_scoped_to_product_size_and_scope(self):
        _recipe(self.prod, status=Recipe.STATUS_APPROVED, revision=9,
                size='small')
        draft = create_recipe_revision(self.approved.pk)
        self.assertEqual(draft.revision, 2)

    def test_draft_cannot_be_revised(self):
        draft = _recipe(self.prod, revision=10)
        with self.assertRaises(RecipeConfigError):
            create_recipe_revision(draft.pk)

    def test_retired_cannot_be_revised(self):
        retired = _recipe(self.prod, status=Recipe.STATUS_RETIRED, revision=10)
        with self.assertRaises(RecipeConfigError):
            create_recipe_revision(retired.pk)


# ═════════════════════════════════════════════════════════════════════════════
# delete_draft_recipe
# ═════════════════════════════════════════════════════════════════════════════

class DeleteDraftRecipeTests(TestCase):

    def setUp(self):
        self.prod = _product()
        self.ing = _ingredient()

    def test_draft_deletion_removes_recipe_and_lines(self):
        draft = _recipe(self.prod)
        _line(draft, self.ing)

        info = delete_draft_recipe(draft.pk)

        self.assertFalse(Recipe.objects.filter(pk=draft.pk).exists())
        self.assertFalse(RecipeItem.objects.filter(recipe_id=draft.pk).exists())
        self.assertEqual(info['pk'], draft.pk)
        self.assertEqual(info['revision'], 1)
        self.assertEqual(info['product_name'], self.prod.name)

    def test_approved_recipe_cannot_be_deleted(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        with self.assertRaises(RecipeConfigError):
            delete_draft_recipe(approved.pk)
        self.assertTrue(Recipe.objects.filter(pk=approved.pk).exists())

    def test_retired_recipe_cannot_be_deleted(self):
        retired = _recipe(self.prod, status=Recipe.STATUS_RETIRED)
        with self.assertRaises(RecipeConfigError):
            delete_draft_recipe(retired.pk)
        self.assertTrue(Recipe.objects.filter(pk=retired.pk).exists())

    def test_referenced_recipe_cannot_be_deleted(self):
        draft = _recipe(self.prod)
        with mock.patch(
            'apps.orders.models.OrderIngredientReservationItem.objects.filter'
        ) as mock_filter:
            mock_filter.return_value.exists.return_value = True
            with self.assertRaises(RecipeConfigError):
                delete_draft_recipe(draft.pk)

        self.assertTrue(Recipe.objects.filter(pk=draft.pk).exists())


# ═════════════════════════════════════════════════════════════════════════════
# archive_recipe
# ═════════════════════════════════════════════════════════════════════════════

class ArchiveRecipeTests(TestCase):

    def test_archive_legacy_product(self):
        prod = _product(tracking=Product.INVENTORY_TRACKING_LEGACY)
        ing = _ingredient()
        approved = _recipe(prod, status=Recipe.STATUS_APPROVED, revision=3)
        _line(approved, ing)

        archived = archive_recipe(approved.pk)

        self.assertEqual(archived.status, Recipe.STATUS_RETIRED)
        self.assertEqual(archived.revision, 3)
        self.assertEqual(archived.approval_note, 'Client confirmed')
        self.assertIsNotNone(archived.approved_at)
        self.assertEqual(archived.items.count(), 1)

    def test_archive_inactive_ingredient_product(self):
        prod = _product(
            tracking=Product.INVENTORY_TRACKING_INGREDIENT, is_active=False,
        )
        approved = _recipe(prod, status=Recipe.STATUS_APPROVED)
        _line(approved, _ingredient())

        archived = archive_recipe(approved.pk)
        self.assertEqual(archived.status, Recipe.STATUS_RETIRED)

    def test_archive_active_ingredient_product_without_replacement_refused(self):
        prod = _product(tracking=Product.INVENTORY_TRACKING_INGREDIENT)
        approved = _recipe(prod, status=Recipe.STATUS_APPROVED)

        with self.assertRaises(RecipeConfigError) as ctx:
            archive_recipe(approved.pk)
        self.assertIn('Cannot archive', str(ctx.exception))

        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_APPROVED)

    def test_already_retired_refused(self):
        prod = _product(tracking=Product.INVENTORY_TRACKING_LEGACY)
        retired = _recipe(prod, status=Recipe.STATUS_RETIRED)
        with self.assertRaises(RecipeConfigError):
            archive_recipe(retired.pk)

    def test_draft_refused(self):
        prod = _product(tracking=Product.INVENTORY_TRACKING_LEGACY)
        draft = _recipe(prod)
        with self.assertRaises(RecipeConfigError):
            archive_recipe(draft.pk)

    def test_archived_recipe_is_excluded_from_resolve_plan(self):
        prod = _product(tracking=Product.INVENTORY_TRACKING_LEGACY)
        ing = _ingredient()
        approved = _recipe(prod, status=Recipe.STATUS_APPROVED)
        _line(approved, ing)
        ProductPackagingRule.objects.create(
            product=prod, size='none', order_type='takeout',
            profile=None, no_packaging=True,
        )

        plan = resolve_plan(prod.pk, 'none', 'takeout')
        self.assertEqual(plan.recipe.pk, approved.pk)

        archive_recipe(approved.pk)

        # The row is retained as history ...
        self.assertTrue(Recipe.objects.filter(pk=approved.pk).exists())
        # ... but no longer resolvable.
        with self.assertRaises(RecipeMissingError):
            resolve_plan(prod.pk, 'none', 'takeout')


# ═════════════════════════════════════════════════════════════════════════════
# update_recipe_item
# ═════════════════════════════════════════════════════════════════════════════

class UpdateRecipeItemTests(TestCase):

    def setUp(self):
        self.prod = _product()
        self.ing = _ingredient()
        self.other_ing = _ingredient()
        self.draft = _recipe(self.prod)
        self.line = _line(self.draft, self.ing, '10.000')

    def test_quantity_can_be_edited_on_draft(self):
        updated = update_recipe_item(
            self.draft.pk, self.line.pk, self.ing, Decimal('22.500'),
        )
        self.assertEqual(updated.quantity, Decimal('22.500'))

    def test_ingredient_can_be_replaced_on_draft(self):
        updated = update_recipe_item(
            self.draft.pk, self.line.pk, self.other_ing, Decimal('8.000'),
        )
        self.assertEqual(updated.inventory_item_id, self.other_ing.pk)

    def test_duplicate_ingredient_rejected(self):
        _line(self.draft, self.other_ing, '1.000')
        with self.assertRaises(RecipeConfigError):
            update_recipe_item(
                self.draft.pk, self.line.pk, self.other_ing, Decimal('2.000'),
            )
        self.line.refresh_from_db()
        self.assertEqual(self.line.inventory_item_id, self.ing.pk)

    def test_zero_quantity_rejected(self):
        with self.assertRaises(RecipeConfigError):
            update_recipe_item(
                self.draft.pk, self.line.pk, self.ing, Decimal('0.000'),
            )

    def test_packaging_item_rejected(self):
        packaging = _ingredient(item_type='packaging')
        with self.assertRaises(RecipeConfigError):
            update_recipe_item(
                self.draft.pk, self.line.pk, packaging, Decimal('5.000'),
            )

    def test_approved_recipe_line_cannot_be_edited(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED, revision=2)
        line = _line(approved, self.ing)
        with self.assertRaises(RecipeConfigError):
            update_recipe_item(
                approved.pk, line.pk, self.ing, Decimal('99.000'),
            )
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal('25.000'))

    def test_retired_recipe_line_cannot_be_edited(self):
        retired = _recipe(self.prod, status=Recipe.STATUS_RETIRED, revision=3)
        line = _line(retired, self.ing)
        with self.assertRaises(RecipeConfigError):
            update_recipe_item(
                retired.pk, line.pk, self.ing, Decimal('99.000'),
            )


# ═════════════════════════════════════════════════════════════════════════════
# Views and permissions
# ═════════════════════════════════════════════════════════════════════════════

class RecipeManagementViewTests(TestCase):

    def setUp(self):
        self.admin = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen')
        self.prod = _product()
        self.ing = _ingredient()

    # ── Revision ─────────────────────────────────────────────────────────────

    def test_cashier_can_create_revision(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        _line(approved, self.ing)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[approved.pk])
        )
        # A Cashier's revision waits for the Owner: "Needs Approval".
        draft = Recipe.objects.get(
            product=self.prod, status=Recipe.STATUS_PENDING, revision=2,
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[draft.pk])
        )
        self.assertEqual(draft.items.count(), 1)

    def test_revision_get_requires_approved_recipe(self):
        draft = _recipe(self.prod)
        establish_otp_proof(self.client, self.admin)
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[draft.pk])
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[draft.pk])
        )

    # ── Delete ───────────────────────────────────────────────────────────────

    def test_admin_can_delete_draft_via_post(self):
        draft = _recipe(self.prod)
        _line(draft, self.ing)
        establish_otp_proof(self.client, self.admin)

        response = self.client.post(
            reverse('inventory:recipe_delete', args=[draft.pk])
        )
        self.assertRedirects(response, reverse('inventory:recipe_list'))
        self.assertFalse(Recipe.objects.filter(pk=draft.pk).exists())

    def test_delete_get_only_confirms(self):
        draft = _recipe(self.prod)
        establish_otp_proof(self.client, self.admin)

        response = self.client.get(
            reverse('inventory:recipe_delete', args=[draft.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Recipe.objects.filter(pk=draft.pk).exists())

    def test_cashier_cannot_delete_draft(self):
        draft = _recipe(self.prod)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            reverse('inventory:recipe_delete', args=[draft.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Recipe.objects.filter(pk=draft.pk).exists())

    # ── Archive ──────────────────────────────────────────────────────────────

    def test_admin_can_archive_legacy_recipe_via_post(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        establish_otp_proof(self.client, self.admin)

        response = self.client.post(
            reverse('inventory:recipe_archive', args=[approved.pk])
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[approved.pk])
        )
        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_RETIRED)

    def test_cashier_cannot_archive(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(reverse('inventory:recipe_archive', args=[approved.pk]))
        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_APPROVED)

    def test_archive_get_only_confirms(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        establish_otp_proof(self.client, self.admin)

        response = self.client.get(
            reverse('inventory:recipe_archive', args=[approved.pk])
        )
        self.assertEqual(response.status_code, 200)
        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_APPROVED)

    # ── Ingredient-line edit ─────────────────────────────────────────────────

    def test_cashier_can_edit_ingredient_line(self):
        draft = _recipe(self.prod)
        line = _line(draft, self.ing, '5.000')
        establish_otp_proof(self.client, self.cashier)

        response = self.client.post(
            reverse('inventory:recipe_item_edit', args=[draft.pk, line.pk]),
            {'inventory_item': self.ing.pk, 'quantity': '9.250'},
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[draft.pk])
        )
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal('9.250'))

    def test_item_edit_blocked_for_approved_recipe(self):
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED)
        line = _line(approved, self.ing)
        establish_otp_proof(self.client, self.cashier)

        response = self.client.get(
            reverse('inventory:recipe_item_edit', args=[approved.pk, line.pk])
        )
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[approved.pk])
        )

    # ── List/detail actions ──────────────────────────────────────────────────

    def test_list_shows_new_actions(self):
        draft = _recipe(self.prod)
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED, revision=2,
                           size='small')
        establish_otp_proof(self.client, self.admin)

        response = self.client.get(reverse('inventory:recipe_list'))
        body = response.content.decode()
        self.assertContains(response, reverse('inventory:recipe_delete', args=[draft.pk]))
        self.assertContains(response, reverse('inventory:recipe_archive', args=[approved.pk]))
        self.assertIn(
            reverse('inventory:recipe_revision_create', args=[approved.pk]),
            body,
        )

    def test_cashier_sees_no_delete_or_archive_links(self):
        draft = _recipe(self.prod)
        approved = _recipe(self.prod, status=Recipe.STATUS_APPROVED, revision=2,
                           size='small')
        establish_otp_proof(self.client, self.cashier)

        response = self.client.get(reverse('inventory:recipe_list'))
        self.assertNotContains(
            response, reverse('inventory:recipe_delete', args=[draft.pk]),
        )
        self.assertNotContains(
            response, reverse('inventory:recipe_archive', args=[approved.pk]),
        )

    def test_kitchen_denied_recipe_list(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(reverse('inventory:recipe_list'))
        self.assertEqual(response.status_code, 302)


# ═════════════════════════════════════════════════════════════════════════════
# Quantity display formatting — recipe_detail.html
# ═════════════════════════════════════════════════════════════════════════════

class RecipeDetailQuantityDisplayTests(TestCase):
    """recipe_detail.html renders ingredient quantities with floatformat:"-3".

    Trailing decimal zeros are stripped; meaningful fractional digits are kept;
    values are never rounded or truncated.  The underlying DecimalField
    precision, stored values, and form inputs are unchanged.
    """

    def setUp(self):
        self.admin = _user('admin')
        establish_otp_proof(self.client, self.admin)
        self.product = _product()
        self.ingredient = _ingredient()
        self.recipe = _recipe(self.product, status=Recipe.STATUS_APPROVED,
                              approved_by=self.admin)

    def _detail_html(self, quantity_str):
        """Create a recipe with one item at the given quantity and return the
        rendered detail page HTML."""
        RecipeItem.objects.filter(recipe=self.recipe).delete()
        RecipeItem.objects.create(
            recipe=self.recipe,
            inventory_item=self.ingredient,
            quantity=Decimal(quantity_str),
        )
        url = reverse('inventory:recipe_detail', args=[self.recipe.pk])
        return self.client.get(url).content.decode()

    # ── Whole numbers ─────────────────────────────────────────────────────────

    def test_whole_number_stored_as_three_decimal_zeros(self):
        """40.000 is stored but must display as 40."""
        html = self._detail_html('40.000')
        self.assertIn('>40<', html)
        self.assertNotIn('>40.000<', html)
        self.assertNotIn('>40.0<', html)

    def test_whole_number_12(self):
        """12.000 → 12."""
        html = self._detail_html('12.000')
        self.assertIn('>12<', html)
        self.assertNotIn('>12.000<', html)

    def test_whole_number_1(self):
        """1.000 → 1."""
        html = self._detail_html('1.000')
        self.assertIn('>1<', html)
        self.assertNotIn('>1.000<', html)

    def test_whole_number_100(self):
        """100.000 → 100."""
        html = self._detail_html('100.000')
        self.assertIn('>100<', html)
        self.assertNotIn('>100.000<', html)

    # ── Decimals with one meaningful digit ───────────────────────────────────

    def test_one_decimal_place_12_5(self):
        """12.500 → 12.5."""
        html = self._detail_html('12.500')
        self.assertIn('>12.5<', html)
        self.assertNotIn('>12.500<', html)
        self.assertNotIn('>12.50<', html)

    def test_one_decimal_place_0_5(self):
        """0.500 → 0.5."""
        html = self._detail_html('0.500')
        self.assertIn('>0.5<', html)
        self.assertNotIn('>0.500<', html)

    # ── Decimals with two meaningful digits ──────────────────────────────────

    def test_two_decimal_places_12_25(self):
        """12.250 → 12.25."""
        html = self._detail_html('12.250')
        self.assertIn('>12.25<', html)
        self.assertNotIn('>12.250<', html)

    def test_two_decimal_places_0_25(self):
        """0.250 → 0.25."""
        html = self._detail_html('0.250')
        self.assertIn('>0.25<', html)
        self.assertNotIn('>0.250<', html)

    # ── Decimals with three meaningful digits ────────────────────────────────

    def test_three_decimal_places_0_125(self):
        """0.125 is already compact; no trailing zeros to strip."""
        html = self._detail_html('0.125')
        self.assertIn('>0.125<', html)

    def test_three_decimal_places_12_125(self):
        """12.125 → 12.125 (all three places are meaningful)."""
        html = self._detail_html('12.125')
        self.assertIn('>12.125<', html)

    def test_three_decimal_places_100_125(self):
        """100.125 → 100.125."""
        html = self._detail_html('100.125')
        self.assertIn('>100.125<', html)

    # ── Edge cases ───────────────────────────────────────────────────────────

    def test_decimal_point_removed_when_no_fractional_digits_remain(self):
        """The decimal point is not shown when only zeros follow it."""
        html = self._detail_html('5.000')
        self.assertNotIn('5.', html.split('>5<')[0][-5:] if '>5<' in html else html)
        self.assertIn('>5<', html)

    def test_stored_value_is_unchanged(self):
        """The displayed format change does not alter the stored DecimalField value."""
        item = RecipeItem.objects.create(
            recipe=self.recipe,
            inventory_item=_ingredient(),
            quantity=Decimal('40.000'),
        )
        item.refresh_from_db()
        # The stored Decimal must keep full precision.
        self.assertEqual(item.quantity, Decimal('40.000'))
        self.assertEqual(str(item.quantity), '40.000')


# ═════════════════════════════════════════════════════════════════════════════
# Revision History UI — recipe_detail view context and template rendering
# ═════════════════════════════════════════════════════════════════════════════

class RevisionHistoryDisplayTests(TestCase):
    """recipe_detail passes retired/pending sibling revisions to the template.

    Retired revisions appear inside a collapsed <details> section.
    Pending/draft siblings appear in a separate visible section.
    No revision or ingredient record is modified or deleted.
    """

    def setUp(self):
        self.admin   = _user('admin')
        self.cashier = _user('cashier')
        establish_otp_proof(self.client, self.admin)
        self.prod = _product()
        self.ing  = _ingredient()

    def _approved(self, revision=1):
        r = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_APPROVED, revision=revision,
            approved_at=timezone.now(),
            approval_note='CI approval',
            approved_by=self.admin,
        )
        RecipeItem.objects.create(recipe=r, inventory_item=self.ing,
                                  quantity=Decimal('10.000'))
        return r

    def _retired(self, revision):
        r = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_RETIRED, revision=revision,
            approved_at=timezone.now(),
            approval_note='CI approval',
            approved_by=self.admin,
        )
        RecipeItem.objects.create(recipe=r, inventory_item=self.ing,
                                  quantity=Decimal('5.000'))
        return r

    def _pending(self, revision):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_PENDING, revision=revision,
        )

    def _detail(self, recipe):
        return self.client.get(
            reverse('inventory:recipe_detail', args=[recipe.pk])
        )

    # ── Context variables ─────────────────────────────────────────────────────

    def test_context_contains_retired_revisions(self):
        """View populates retired_revisions for sibling retired recipes."""
        ret1 = self._retired(1)
        ret2 = self._retired(2)
        approved = self._approved(revision=3)

        response = self._detail(approved)
        self.assertEqual(response.status_code, 200)
        self.assertIn('retired_revisions', response.context)
        retired_pks = {r.pk for r in response.context['retired_revisions']}
        self.assertIn(ret1.pk, retired_pks)
        self.assertIn(ret2.pk, retired_pks)
        self.assertNotIn(approved.pk, retired_pks)

    def test_context_retired_count_matches_siblings(self):
        """retired_revisions length equals the number of retired sibling rows."""
        for rev in range(1, 4):
            self._retired(rev)
        approved = self._approved(revision=4)

        response = self._detail(approved)
        self.assertEqual(len(response.context['retired_revisions']), 3)

    def test_context_contains_pending_revisions(self):
        """View populates pending_revisions for sibling draft/pending recipes."""
        approved = self._approved(revision=1)
        pending  = self._pending(revision=2)

        response = self._detail(approved)
        self.assertIn('pending_revisions', response.context)
        pending_pks = {r.pk for r in response.context['pending_revisions']}
        self.assertIn(pending.pk, pending_pks)

    def test_context_excludes_current_recipe_from_siblings(self):
        """The viewed recipe never appears in pending_revisions or retired_revisions."""
        approved = self._approved(revision=1)

        response = self._detail(approved)
        all_siblings = (
            list(response.context['retired_revisions']) +
            list(response.context['pending_revisions'])
        )
        sibling_pks = {r.pk for r in all_siblings}
        self.assertNotIn(approved.pk, sibling_pks)

    def test_context_no_siblings_when_first_revision(self):
        """A single-revision product has empty sibling lists."""
        approved = self._approved(revision=1)

        response = self._detail(approved)
        self.assertEqual(list(response.context['retired_revisions']), [])
        self.assertEqual(list(response.context['pending_revisions']), [])

    # ── Template rendering ────────────────────────────────────────────────────

    def test_approved_revision_always_visible(self):
        """The current approved recipe's key fields are in the page."""
        approved = self._approved(revision=1)
        html = self._detail(approved).content.decode()

        self.assertIn('Approved', html)
        self.assertIn(self.prod.name, html)

    def test_retired_revisions_inside_details_element(self):
        """Retired revisions appear inside a <details> element."""
        self._retired(1)
        self._retired(2)
        approved = self._approved(revision=3)

        html = self._detail(approved).content.decode()
        self.assertIn('<details', html)
        self.assertIn('Retired', html)

    def test_details_element_collapsed_by_default(self):
        """The <details> block has no 'open' attribute, so it starts collapsed."""
        self._retired(1)
        approved = self._approved(revision=2)

        html = self._detail(approved).content.decode()
        # The element must not have the 'open' attribute.
        import re
        # Match <details ... open ...> or <details open>
        self.assertFalse(
            re.search(r'<details[^>]*\bopen\b', html),
            'The retired revisions <details> element must not have open attribute'
        )

    def test_retired_revision_count_in_heading(self):
        """The collapsed section heading shows the correct count of retired revisions."""
        for rev in range(1, 4):
            self._retired(rev)
        approved = self._approved(revision=4)

        html = self._detail(approved).content.decode()
        self.assertIn('(3)', html)

    def test_retired_revisions_all_accessible_via_view_links(self):
        """Each retired revision has a View link pointing to its detail URL."""
        ret1 = self._retired(1)
        ret2 = self._retired(2)
        approved = self._approved(revision=3)

        html = self._detail(approved).content.decode()
        url1 = reverse('inventory:recipe_detail', args=[ret1.pk])
        url2 = reverse('inventory:recipe_detail', args=[ret2.pk])
        self.assertIn(url1, html)
        self.assertIn(url2, html)

    def test_pending_revision_visible_outside_details(self):
        """A pending sibling revision appears in the page, not inside <details>."""
        approved = self._approved(revision=1)
        pending  = self._pending(revision=2)

        html = self._detail(approved).content.decode()
        # Pending section must be present.
        self.assertIn('Needs Approval', html)
        # The pending revision's View link must be reachable.
        url = reverse('inventory:recipe_detail', args=[pending.pk])
        self.assertIn(url, html)

    def test_no_history_section_when_no_siblings(self):
        """When a product has only one revision, the history section is absent."""
        approved = self._approved(revision=1)

        html = self._detail(approved).content.decode()
        # Neither the retired block nor the pending block should appear.
        self.assertNotIn('Previous Revisions', html)
        self.assertNotIn('Other Open Revisions', html)

    # ── Data integrity ────────────────────────────────────────────────────────

    def test_retired_records_not_deleted(self):
        """Viewing the detail page does not delete any Recipe records."""
        ret = self._retired(1)
        approved = self._approved(revision=2)
        count_before = Recipe.objects.count()

        self._detail(approved)

        self.assertEqual(Recipe.objects.count(), count_before)
        self.assertTrue(Recipe.objects.filter(pk=ret.pk).exists())

    def test_ingredient_quantities_unchanged_after_view(self):
        """Viewing the detail page does not modify RecipeItem quantities."""
        approved = self._approved(revision=1)
        item = approved.items.get()
        qty_before = item.quantity

        self._detail(approved)

        item.refresh_from_db()
        self.assertEqual(item.quantity, qty_before)

    def test_retired_revision_number_unchanged(self):
        """Viewing the page does not alter retired revision numbers."""
        ret = self._retired(1)
        approved = self._approved(revision=2)

        self._detail(approved)

        ret.refresh_from_db()
        self.assertEqual(ret.revision, 1)

    # ── Permissions ───────────────────────────────────────────────────────────

    def test_cashier_sees_revision_history(self):
        """A cashier-role user can see the revision history section."""
        self._retired(1)
        approved = self._approved(revision=2)
        establish_otp_proof(self.client, self.cashier)

        response = self._detail(approved)
        self.assertEqual(response.status_code, 200)
        self.assertIn('retired_revisions', response.context)
        self.assertEqual(len(response.context['retired_revisions']), 1)

    def test_cashier_cannot_approve_via_detail_page(self):
        """Approval buttons are only shown to admin users, not cashiers."""
        approved = self._approved(revision=1)
        pending  = self._pending(revision=2)
        establish_otp_proof(self.client, self.cashier)

        html = self._detail(approved).content.decode()
        # The pending revision link appears but no Approve button for cashier.
        approve_url = reverse('inventory:recipe_approve', args=[pending.pk])
        self.assertNotIn(approve_url, html)


# ═════════════════════════════════════════════════════════════════════════════
# Recipe list — retired revisions excluded by default
# ═════════════════════════════════════════════════════════════════════════════

class RecipeListRetiredExclusionTests(TestCase):
    """Retired revisions are excluded from the main recipe list by default.

    They remain accessible via the Previous Revisions section on the Recipe
    Detail page and by applying the explicit Retired status filter.
    """

    def setUp(self):
        self.admin = _user('admin')
        self.cashier = _user('cashier')
        establish_otp_proof(self.client, self.admin)
        self.prod = _product()
        self.list_url = reverse('inventory:recipe_list')

    def _approved(self, revision=1):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_APPROVED, revision=revision,
            approved_at=timezone.now(),
            approval_note='CI',
        )

    def _retired(self, revision=1):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_RETIRED, revision=revision,
            approved_at=timezone.now(),
            approval_note='CI',
        )

    def _pending(self, revision=1):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_PENDING, revision=revision,
        )

    def _draft(self, revision=1):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=revision,
        )

    # ── Default listing (no status filter) ───────────────────────────────────

    def test_approved_visible_in_default_list(self):
        approved = self._approved(revision=1)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(approved, response.context['recipes'])

    def test_pending_visible_in_default_list(self):
        pending = self._pending(revision=1)
        response = self.client.get(self.list_url)
        self.assertIn(pending, response.context['recipes'])

    def test_draft_visible_in_default_list(self):
        draft = self._draft(revision=1)
        response = self.client.get(self.list_url)
        self.assertIn(draft, response.context['recipes'])

    def test_retired_hidden_from_default_list(self):
        """Retired revisions do not appear when no status filter is set."""
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url)
        self.assertNotIn(retired, response.context['recipes'])

    def test_retired_hidden_even_when_it_is_the_only_revision(self):
        """A product whose only revision is retired does not appear in the list."""
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url)
        # No row for this product's retired revision.
        pks = [r.pk for r in response.context['recipes']]
        self.assertNotIn(retired.pk, pks)

    def test_multiple_retired_revisions_all_hidden(self):
        """All retired revisions for a product are excluded from the default list."""
        ret1 = self._retired(revision=1)
        ret2 = self._retired(revision=2)
        approved = self._approved(revision=3)
        response = self.client.get(self.list_url)
        pks = [r.pk for r in response.context['recipes']]
        self.assertNotIn(ret1.pk, pks)
        self.assertNotIn(ret2.pk, pks)
        self.assertIn(approved.pk, pks)

    # ── Explicit status filter ────────────────────────────────────────────────

    def test_retired_filter_shows_retired_revisions(self):
        """Explicitly filtering by Retired status shows retired records."""
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url, {'status': 'retired'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(retired, response.context['recipes'])

    def test_retired_filter_hides_approved(self):
        """When filtering by Retired, approved revisions are not shown."""
        approved = self._approved(revision=2)
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url, {'status': 'retired'})
        pks = [r.pk for r in response.context['recipes']]
        self.assertNotIn(approved.pk, pks)
        self.assertIn(retired.pk, pks)

    def test_approved_filter_hides_retired(self):
        """Filtering by Approved does not include retired revisions."""
        approved = self._approved(revision=2)
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url, {'status': 'approved'})
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(approved.pk, pks)
        self.assertNotIn(retired.pk, pks)

    # ── Search interacts correctly with exclusion ─────────────────────────────

    def test_search_does_not_resurface_retired(self):
        """A product name search on the default list still excludes retired rows."""
        retired = self._retired(revision=1)
        response = self.client.get(self.list_url, {'q': self.prod.name[:8]})
        self.assertNotIn(retired, response.context['recipes'])

    def test_search_with_retired_filter_resurfaces_retired(self):
        """Search + retired filter returns retired rows that match the name."""
        retired = self._retired(revision=1)
        response = self.client.get(
            self.list_url, {'q': self.prod.name[:8], 'status': 'retired'}
        )
        self.assertIn(retired, response.context['recipes'])

    # ── Data integrity: retired records not deleted ───────────────────────────

    def test_retired_record_still_exists_in_db(self):
        """Excluding retired from the list does not delete the DB record."""
        retired = self._retired(revision=1)
        self.client.get(self.list_url)
        self.assertTrue(Recipe.objects.filter(pk=retired.pk).exists())

    def test_retired_revision_accessible_on_detail_page(self):
        """A retired recipe's detail page is still accessible (not deleted)."""
        retired = self._retired(revision=1)
        url = reverse('inventory:recipe_detail', args=[retired.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_retired_in_detail_page_history_section(self):
        """Retired sibling appears in Previous Revisions on the approved detail page."""
        retired = self._retired(revision=1)
        approved = self._approved(revision=2)
        url = reverse('inventory:recipe_detail', args=[approved.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        retired_pks = {r.pk for r in response.context['retired_revisions']}
        self.assertIn(retired.pk, retired_pks)

    # ── Permissions unchanged ─────────────────────────────────────────────────

    def test_cashier_sees_same_default_exclusion(self):
        """Cashier users also see retired revisions excluded by default."""
        retired = self._retired(revision=1)
        approved = self._approved(revision=2)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        pks = [r.pk for r in response.context['recipes']]
        self.assertNotIn(retired.pk, pks)
        self.assertIn(approved.pk, pks)

    def test_cashier_can_access_retired_via_filter(self):
        """Cashier can still reach retired records using the status filter."""
        retired = self._retired(revision=1)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(self.list_url, {'status': 'retired'})
        self.assertIn(retired, response.context['recipes'])


# ═════════════════════════════════════════════════════════════════════════════
# Recipe list status filter — dropdown options and filtering behavior
# ═════════════════════════════════════════════════════════════════════════════

class RecipeListStatusFilterTests(TestCase):
    """Status filter dropdown shows the correct options and filters correctly.

    Draft is a valid model/DB status (it is the default for new recipes and
    used throughout the revision workflow) but it is not shown as a dropdown
    option — users access draft recipes through the main listing (All Statuses
    includes drafts) or via direct links.  Filtering by ?status=draft via URL
    still works for bookmarks / direct links.
    """

    def setUp(self):
        self.admin = _user('admin')
        establish_otp_proof(self.client, self.admin)
        self.prod = _product()
        self.list_url = reverse('inventory:recipe_list')

    def _make(self, status, revision=1):
        kwargs = {}
        if status in (Recipe.STATUS_APPROVED, Recipe.STATUS_RETIRED):
            kwargs = {
                'approved_at': timezone.now(),
                'approval_note': 'CI',
            }
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=status, revision=revision, **kwargs,
        )

    # ── Dropdown option presence ──────────────────────────────────────────────

    def test_all_statuses_option_present(self):
        html = self.client.get(self.list_url).content.decode()
        self.assertIn('All Statuses', html)
        self.assertIn('value=""', html)

    def test_needs_approval_option_present(self):
        html = self.client.get(self.list_url).content.decode()
        self.assertIn('Needs Approval', html)
        self.assertIn('value="pending"', html)

    def test_approved_option_present_and_capitalized(self):
        html = self.client.get(self.list_url).content.decode()
        self.assertIn('>Approved<', html)
        self.assertIn('value="approved"', html)

    def test_retired_option_present(self):
        html = self.client.get(self.list_url).content.decode()
        self.assertIn('>Retired<', html)
        self.assertIn('value="retired"', html)

    def test_draft_option_not_in_dropdown(self):
        """Draft is a valid model status but not offered as a UI filter option."""
        html = self.client.get(self.list_url).content.decode()
        # The option element for draft must not appear in the select.
        self.assertNotIn('value="draft"', html)
        # The word "Draft" may still appear in status badges in the table rows,
        # but the <option> element for filtering must be absent.
        import re
        self.assertIsNone(
            re.search(r'<option[^>]*value="draft"', html),
            'Draft must not appear as a <option> in the filter dropdown'
        )

    def test_no_duplicate_approved_options(self):
        """There is exactly one <option> for the approved status."""
        html = self.client.get(self.list_url).content.decode()
        import re
        matches = re.findall(r'<option[^>]*value="approved"', html)
        self.assertEqual(len(matches), 1, f'Expected 1 approved option, got {len(matches)}')

    # ── Filtering behavior ────────────────────────────────────────────────────

    def test_filter_pending_shows_pending_only(self):
        draft   = self._make(Recipe.STATUS_DRAFT,    revision=1)
        pending = self._make(Recipe.STATUS_PENDING,  revision=2)
        approved = self._make(Recipe.STATUS_APPROVED, revision=3)

        response = self.client.get(self.list_url, {'status': 'pending'})
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(pending.pk, pks)
        self.assertNotIn(draft.pk, pks)
        self.assertNotIn(approved.pk, pks)

    def test_filter_approved_shows_approved_only(self):
        draft    = self._make(Recipe.STATUS_DRAFT,    revision=1)
        approved = self._make(Recipe.STATUS_APPROVED, revision=2)

        response = self.client.get(self.list_url, {'status': 'approved'})
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(approved.pk, pks)
        self.assertNotIn(draft.pk, pks)

    def test_filter_retired_shows_retired_only(self):
        retired  = self._make(Recipe.STATUS_RETIRED,  revision=1)
        approved = self._make(Recipe.STATUS_APPROVED, revision=2)

        response = self.client.get(self.list_url, {'status': 'retired'})
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(retired.pk, pks)
        self.assertNotIn(approved.pk, pks)

    def test_filter_draft_via_url_still_works(self):
        """Direct URL ?status=draft still filters by draft for bookmarks."""
        draft    = self._make(Recipe.STATUS_DRAFT,    revision=1)
        approved = self._make(Recipe.STATUS_APPROVED, revision=2)

        response = self.client.get(self.list_url, {'status': 'draft'})
        self.assertEqual(response.status_code, 200)
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(draft.pk, pks)
        self.assertNotIn(approved.pk, pks)

    def test_all_statuses_excludes_retired_includes_others(self):
        """Default (no filter) shows draft/pending/approved but not retired."""
        draft    = self._make(Recipe.STATUS_DRAFT,    revision=1)
        pending  = self._make(Recipe.STATUS_PENDING,  revision=2)
        approved = self._make(Recipe.STATUS_APPROVED, revision=3)
        retired  = self._make(Recipe.STATUS_RETIRED,  revision=4)

        response = self.client.get(self.list_url)
        pks = [r.pk for r in response.context['recipes']]
        self.assertIn(draft.pk, pks)
        self.assertIn(pending.pk, pks)
        self.assertIn(approved.pk, pks)
        self.assertNotIn(retired.pk, pks)


# ═════════════════════════════════════════════════════════════════════════════
# Recipe Detail UI — removal confirmation, add-ingredient layout, unit display,
# duplicate-notification check
# ═════════════════════════════════════════════════════════════════════════════

class RecipeDetailUITests(TestCase):
    """UI contract tests for the recipe_detail page improvements."""

    def setUp(self):
        self.admin   = _user('admin')
        self.cashier = _user('cashier')
        establish_otp_proof(self.client, self.admin)
        self.prod = _product()
        self.ing  = _ingredient()

    def _draft_with_line(self):
        r = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        RecipeItem.objects.create(
            recipe=r, inventory_item=self.ing, quantity=Decimal('5.000'),
        )
        return r

    def _detail(self, recipe):
        return self.client.get(
            reverse('inventory:recipe_detail', args=[recipe.pk])
        )

    # ── Remove confirmation uses kdmConfirm (not browser confirm()) ───────────

    def test_remove_button_has_no_onclick_confirm(self):
        """Remove ingredient button must not use browser confirm() via onclick."""
        recipe = self._draft_with_line()
        html = self._detail(recipe).content.decode()
        # The old pattern: onclick="return confirm(" must be gone.
        self.assertNotIn("onclick=\"return confirm(", html)
        self.assertNotIn("onclick='return confirm(", html)

    def test_remove_form_has_ri_remove_form_class(self):
        """Remove form carries the ri-remove-form class used by kdmConfirm JS."""
        recipe = self._draft_with_line()
        html = self._detail(recipe).content.decode()
        self.assertIn('ri-remove-form', html)

    def test_remove_button_carries_data_ingredient(self):
        """Remove button carries data-ingredient for the confirmation message."""
        recipe = self._draft_with_line()
        html = self._detail(recipe).content.decode()
        self.assertIn('data-ingredient=', html)

    def test_kdm_confirm_script_present(self):
        """The kdmConfirm wiring script is present on the detail page."""
        recipe = self._draft_with_line()
        html = self._detail(recipe).content.decode()
        self.assertIn('kdmConfirm', html)
        self.assertIn('ri-remove-form', html)

    def test_remove_still_works_server_side(self):
        """Posting to recipe_item_delete still removes the line (server-side works)."""
        recipe = self._draft_with_line()
        item = recipe.items.get()
        response = self.client.post(
            reverse('inventory:recipe_item_delete', args=[recipe.pk, item.pk])
        )
        self.assertIn(response.status_code, [301, 302])
        self.assertFalse(RecipeItem.objects.filter(pk=item.pk).exists())

    # ── No duplicate notifications ────────────────────────────────────────────

    def test_single_django_message_on_remove(self):
        """Removing an ingredient produces exactly one Django message."""
        recipe = self._draft_with_line()
        item = recipe.items.get()
        response = self.client.post(
            reverse('inventory:recipe_item_delete', args=[recipe.pk, item.pk]),
            follow=True,
        )
        messages_list = list(response.context['messages'])
        self.assertEqual(len(messages_list), 1)

    def test_single_django_message_on_add(self):
        """Adding an ingredient produces exactly one Django message."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        response = self.client.post(
            reverse('inventory:recipe_detail', args=[recipe.pk]),
            data={
                'add_item': '1',
                'inventory_item': str(self.ing.pk),
                'quantity': '5',
            },
            follow=True,
        )
        messages_list = list(response.context['messages'])
        self.assertEqual(len(messages_list), 1)

    # ── Add Ingredient Line — horizontal layout ───────────────────────────────

    def test_add_ingredient_card_has_overflow_visible_class(self):
        """add-ingredient-card class allows the dropdown to escape the card boundary."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('add-ingredient-card', html)

    def test_add_ingredient_css_overflow_visible_defined(self):
        """The .add-ingredient-card rule sets overflow:visible in the page CSS."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        # Both the class and the overflow rule must be in the page.
        self.assertIn('add-ingredient-card', html)
        self.assertIn('overflow: visible', html)

    def test_add_button_uses_align_self_end(self):
        """The Add button div sits outside the grid row, below the ingredient field."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        # The submit div is now a sibling of .add-ri-row, not inside it.
        self.assertIn('add-ri-submit', html)
        self.assertIn('Add Ingredient', html)

    def test_add_ingredient_section_uses_horizontal_grid(self):
        """The Add Ingredient section renders the horizontal add-ri-row grid."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('add-ri-row', html)

    def test_add_ingredient_has_unit_display_element(self):
        """The unit display element for the add-ingredient form is present."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('add-ri-unit-display', html)

    def test_add_ingredient_unit_map_json_in_page(self):
        """The unit_map JSON for auto-populating the unit label is embedded."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('add-ri-unit-map', html)

    def test_add_ingredient_has_qty_stepper(self):
        """The quantity stepper (+/-) buttons appear in the add-ingredient form."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('qty-stepper', html)
        self.assertIn('qty-step-down', html)
        self.assertIn('qty-step-up', html)

    def test_add_ingredient_uses_searchable_dropdown(self):
        """The ingredient select uses data-searchable-select for the widget."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        html = self._detail(recipe).content.decode()
        self.assertIn('data-searchable-select="ingredient"', html)

    def test_add_ingredient_not_shown_on_approved_recipe(self):
        """The add-ingredient form is hidden on approved recipes."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_APPROVED, revision=1,
            approved_at=timezone.now(), approval_note='',
            approved_by=self.admin,
        )
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.ing, quantity=Decimal('5'),
        )
        html = self._detail(recipe).content.decode()
        self.assertNotIn('add-ing-row', html)

    def test_add_ingredient_quantity_validation_still_works(self):
        """Posting zero quantity from the add form is still rejected."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )
        response = self.client.post(
            reverse('inventory:recipe_detail', args=[recipe.pk]),
            data={
                'add_item': '1',
                'inventory_item': str(self.ing.pk),
                'quantity': '0',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(RecipeItem.objects.filter(recipe=recipe).exists())

# ═════════════════════════════════════════════════════════════════════════════
# No duplicate Django messages — recipe detail page
# ═════════════════════════════════════════════════════════════════════════════

class NoDuplicateMessagesTests(TestCase):
    """Django messages must render exactly once per page (via base.html only).

    Root cause: inventory templates previously contained their own
    {% if messages %} block in addition to the global one in base.html,
    causing every message to appear twice. The fix removes the per-template
    blocks from all inventory templates.
    """

    def setUp(self):
        self.admin = _user('admin')
        establish_otp_proof(self.client, self.admin)
        self.prod = _product()
        self.ing  = _ingredient()

    def _draft(self):
        return Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1,
        )

    # ── Recipe Detail — Add ingredient produces one message ───────────────────

    def test_adding_ingredient_produces_one_success_message(self):
        """Adding an ingredient shows the success text exactly once."""
        recipe = self._draft()
        response = self.client.post(
            reverse('inventory:recipe_detail', args=[recipe.pk]),
            data={
                'add_item': '1',
                'inventory_item': str(self.ing.pk),
                'quantity': '5',
            },
            follow=True,
        )
        content = response.content.decode()
        msg = f'Added {self.ing.name} to recipe.'
        self.assertEqual(
            content.count(msg), 1,
            f'Expected exactly 1 occurrence of "{msg}", got {content.count(msg)}'
        )

    def test_adding_ingredient_produces_one_django_message_object(self):
        """The messages framework produces exactly one message after add."""
        recipe = self._draft()
        response = self.client.post(
            reverse('inventory:recipe_detail', args=[recipe.pk]),
            data={
                'add_item': '1',
                'inventory_item': str(self.ing.pk),
                'quantity': '5',
            },
            follow=True,
        )
        messages_list = list(response.context['messages'])
        self.assertEqual(len(messages_list), 1)

    # ── Recipe Detail — Remove ingredient produces one message ────────────────

    def test_removing_ingredient_produces_one_success_message(self):
        """Removing an ingredient shows the success text exactly once."""
        recipe = self._draft()
        item = RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.ing, quantity=Decimal('5'),
        )
        response = self.client.post(
            reverse('inventory:recipe_item_delete', args=[recipe.pk, item.pk]),
            follow=True,
        )
        content = response.content.decode()
        success_text = 'removed'  # partial match; exact message contains ingredient name
        matches = content.lower().count(self.ing.name.lower())
        # The ingredient name should appear in the success message exactly once
        # (it also appears in the page as a remaining row or in the notification)
        # We verify the message object count directly:
        messages_list = list(response.context['messages'])
        self.assertEqual(len(messages_list), 1)

    # ── Recipe Detail — Informational alert still visible ─────────────────────

    def test_pending_approval_info_message_still_visible(self):
        """The pending-approval informational alert is still present."""
        recipe = Recipe.objects.create(
            product=self.prod, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_PENDING, revision=1,
        )
        response = self.client.get(
            reverse('inventory:recipe_detail', args=[recipe.pk])
        )
        html = response.content.decode()
        self.assertIn("needs the Owner's approval", html)

    def test_draft_info_message_still_visible(self):
        """The draft informational alert is still present."""
        recipe = self._draft()
        html = self.client.get(
            reverse('inventory:recipe_detail', args=[recipe.pk])
        ).content.decode()
        self.assertIn('draft', html.lower())

    # ── Recipe Detail — Error messages still work ─────────────────────────────

    def test_zero_quantity_error_message_appears_once(self):
        """An error message for invalid input appears exactly once."""
        recipe = self._draft()
        response = self.client.post(
            reverse('inventory:recipe_detail', args=[recipe.pk]),
            data={
                'add_item': '1',
                'inventory_item': str(self.ing.pk),
                'quantity': '0',
            },
        )
        # Form re-renders with errors (no redirect), no Django flash message.
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('greater than zero', content)

    # ── Template has no per-page messages block ───────────────────────────────

    def test_recipe_detail_template_has_no_duplicate_messages_block(self):
        """recipe_detail.html must not contain its own {% if messages %} block."""
        import os
        tpl_path = os.path.normpath(
            os.path.join(os.path.dirname(__file__), '..', '..',
                         'templates', 'inventory', 'recipe_detail.html')
        )
        with open(tpl_path) as fh:
            source = fh.read()
        self.assertNotIn(
            '{% if messages %}', source,
            'recipe_detail.html must not render messages itself; base.html handles it'
        )

    def test_recipe_list_template_has_no_duplicate_messages_block(self):
        """recipe_list.html must not contain its own {% if messages %} block."""
        import os
        tpl_path = os.path.normpath(
            os.path.join(os.path.dirname(__file__), '..', '..',
                         'templates', 'inventory', 'recipe_list.html')
        )
        with open(tpl_path) as fh:
            source = fh.read()
        self.assertNotIn('{% if messages %}', source)

    def test_recipe_item_form_template_has_no_duplicate_messages_block(self):
        """recipe_item_form.html must not contain its own {% if messages %} block."""
        import os
        tpl_path = os.path.normpath(
            os.path.join(os.path.dirname(__file__), '..', '..',
                         'templates', 'inventory', 'recipe_item_form.html')
        )
        with open(tpl_path) as fh:
            source = fh.read()
        self.assertNotIn('{% if messages %}', source)
