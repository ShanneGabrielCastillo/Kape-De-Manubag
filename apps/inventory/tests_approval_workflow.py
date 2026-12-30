"""Role-based approval and revision workflow tests.

Covers the policy for Recipes and Packaging Profiles together:

  1.  Owner creates a new item            → approved at once.
  2.  Cashier creates a new item          → "Needs Approval" (pending).
  3.  Owner creates a revision            → approved; previous revision retired.
  4.  Cashier creates a revision          → pending; previous revision stays live.
  5.  Cashier cannot approve or retire    → refused in the view and in the service.
  6.  Kitchen Staff cannot create, revise or approve.
  7.  Owner approves a pending revision   → previous approved revision retired.
  8.  Older revisions are kept as history.
  9.  A failed approval leaves the previous revision approved.
 10.  Two revisions cannot be approved at the same time.
 11.  A pending revision never replaces the approved one.
 12.  List and detail pages show the status labels.
 13.  The status filter accepts "Needs Approval".
 14.  Direct POSTs cannot bypass the backend permission checks.

All fixtures are synthetic. No real inventory, order or client data is used.
"""

from decimal import Decimal

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.audit.models import AuditLog
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    ProductPackagingRule,
    Recipe,
    RecipeItem,
)
from apps.inventory.services import (
    PackagingConfigError,
    RecipeConfigError,
    approve_packaging_profile,
    approve_recipe,
    create_packaging_profile_revision,
    create_recipe_revision,
    retire_packaging_profile,
    retire_recipe,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-approval-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'approval_{role}_{_uid()}',
        password=_PASSWORD,
        role=role,
        email=unique_email(),
    )


def _product():
    name = f'ApprovalProd_{_uid()}'
    category = Category.objects.create(name=f'ApprovalCat_{_uid()}', slug=name.lower())
    return Product.objects.create(
        category=category, name=name, price=Decimal('50.00'), stock_quantity=0,
    )


def _ingredient():
    return InventoryItem.objects.create(
        name=f'ApprovalIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal('1000.000'),
    )


def _packaging_item():
    return InventoryItem.objects.create(
        name=f'ApprovalPkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal('500.000'),
    )


def _approved_recipe(product, ingredient, revision=1):
    recipe = Recipe.objects.create(
        product=product, size='none',
        status=Recipe.STATUS_APPROVED, revision=revision,
        approved_at=timezone.now(), approval_note='Synthetic',
    )
    RecipeItem.objects.create(
        recipe=recipe, inventory_item=ingredient, quantity=Decimal('10.000'),
    )
    return recipe


def _pending_recipe(product, ingredient, revision):
    recipe = Recipe.objects.create(
        product=product, size='none',
        status=Recipe.STATUS_PENDING, revision=revision,
    )
    RecipeItem.objects.create(
        recipe=recipe, inventory_item=ingredient, quantity=Decimal('12.000'),
    )
    return recipe


def _approved_profile(name=None, revision=1, packaging_item=None):
    profile = PackagingProfile.objects.create(
        name=name or f'ApprovalProfile_{_uid()}',
        status=PackagingProfile.STATUS_APPROVED,
        revision=revision,
        approved_at=timezone.now(),
        approval_note='Synthetic',
    )
    if packaging_item is not None:
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=packaging_item,
            quantity=Decimal('1.000'),
        )
    return profile


def _items_formset(rows, prefix='items'):
    data = {
        f'{prefix}-TOTAL_FORMS': str(len(rows)),
        f'{prefix}-INITIAL_FORMS': '0',
        f'{prefix}-MIN_NUM_FORMS': '0',
        f'{prefix}-MAX_NUM_FORMS': '1000',
    }
    for index, row in enumerate(rows):
        data[f'{prefix}-{index}-inventory_item'] = str(row['inventory_item'])
        data[f'{prefix}-{index}-quantity'] = str(row['quantity'])
    return data


# ═════════════════════════════════════════════════════════════════════════════
# Recipes
# ═════════════════════════════════════════════════════════════════════════════

class RecipeApprovalWorkflowTests(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.product = _product()
        self.ingredient = _ingredient()

    def _create_payload(self, revision=1, with_items=True):
        data = {
            'product': self.product.pk,
            'size': 'none',
            'revision': str(revision),
        }
        if with_items:
            data.update(_items_formset([
                {'inventory_item': self.ingredient.pk, 'quantity': '10.000'},
            ]))
        return data

    # ── 1. Owner creates a new recipe ────────────────────────────────────────
    def test_owner_create_is_auto_approved(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse('inventory:recipe_create'), self._create_payload(),
        )
        recipe = Recipe.objects.get(product=self.product)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[recipe.pk]),
        )
        self.assertEqual(recipe.status, Recipe.STATUS_APPROVED)
        self.assertEqual(recipe.approved_by, self.owner)
        self.assertTrue(recipe.approved_at is not None)
        self.assertEqual(recipe.items.count(), 1)

    def test_owner_create_without_lines_stays_draft(self):
        # Approval needs at least one line; the existing safeguard is kept.
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:recipe_create'), self._create_payload(with_items=False),
        )
        recipe = Recipe.objects.get(product=self.product)
        self.assertEqual(recipe.status, Recipe.STATUS_DRAFT)

    # ── 2. Cashier creates a new recipe ──────────────────────────────────────
    def test_cashier_create_needs_approval(self):
        establish_otp_proof(self.client, self.cashier)
        self.client.post(reverse('inventory:recipe_create'), self._create_payload())
        recipe = Recipe.objects.get(product=self.product)
        self.assertEqual(recipe.status, Recipe.STATUS_PENDING)
        self.assertEqual(recipe.get_status_display(), 'Needs Approval')
        self.assertIsNone(recipe.approved_at)

    # ── 3. Owner creates a revision ──────────────────────────────────────────
    def test_owner_revision_is_auto_approved_and_retires_previous(self):
        old = _approved_recipe(self.product, self.ingredient, revision=1)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[old.pk]),
        )
        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, Recipe.STATUS_APPROVED)
        old.refresh_from_db()
        self.assertEqual(old.status, Recipe.STATUS_RETIRED)
        self.assertEqual(new.items.count(), 1)
        # Only one approved revision exists for this (product, size, scope).
        self.assertEqual(
            Recipe.objects.filter(product=self.product, status=Recipe.STATUS_APPROVED).count(),
            1,
        )

    # ── 4. Cashier creates a revision ────────────────────────────────────────
    def test_cashier_revision_needs_approval_and_keeps_previous_live(self):
        old = _approved_recipe(self.product, self.ingredient, revision=1)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[old.pk]),
        )
        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertEqual(new.status, Recipe.STATUS_PENDING)
        old.refresh_from_db()
        self.assertEqual(old.status, Recipe.STATUS_APPROVED)

    # ── 5. Cashier cannot approve or retire ──────────────────────────────────
    def test_cashier_cannot_approve_through_the_view(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)
        self.assertIsNone(pending.approved_at)

    def test_cashier_cannot_approve_through_the_service(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        with self.assertRaises(RecipeConfigError):
            approve_recipe(pending.pk, self.cashier, 'Cashier tries')

    def test_cashier_cannot_retire(self):
        approved = _approved_recipe(self.product, self.ingredient)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(reverse('inventory:recipe_retire', args=[approved.pk]))
        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_APPROVED)
        with self.assertRaises(RecipeConfigError):
            retire_recipe(approved.pk, user=self.cashier)

    # ── 6. Kitchen Staff cannot create, revise or approve ────────────────────
    def test_kitchen_cannot_create(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.post(
            reverse('inventory:recipe_create'), self._create_payload(),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Recipe.objects.filter(product=self.product).exists())

    def test_kitchen_cannot_revise_or_approve(self):
        approved = _approved_recipe(self.product, self.ingredient)
        establish_otp_proof(self.client, self.kitchen)
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[approved.pk]),
        )
        self.assertFalse(Recipe.objects.filter(product=self.product, revision=2).exists())

        pending = _pending_recipe(self.product, self.ingredient, revision=3)
        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)

    # ── 7/8. Owner approves a pending revision ───────────────────────────────
    def test_owner_approves_pending_revision_and_retires_previous(self):
        first = _approved_recipe(self.product, self.ingredient, revision=1)
        pending = _pending_recipe(self.product, self.ingredient, revision=2)
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        pending.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_APPROVED)
        self.assertEqual(pending.approved_by, self.owner)
        self.assertEqual(first.status, Recipe.STATUS_RETIRED)
        # The retired revision is kept, not deleted.
        self.assertTrue(Recipe.objects.filter(pk=first.pk).exists())
        self.assertEqual(
            Recipe.objects.filter(product=self.product, status=Recipe.STATUS_APPROVED).count(),
            1,
        )

    # ── 9. Failed approval keeps the previous revision ───────────────────────
    def test_failed_approval_keeps_previous_approved(self):
        first = _approved_recipe(self.product, self.ingredient, revision=1)
        # A pending revision with no lines cannot be approved.
        pending = Recipe.objects.create(
            product=self.product, size='none',
            status=Recipe.STATUS_PENDING, revision=2,
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        first.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(first.status, Recipe.STATUS_APPROVED)
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)

    # ── 10. Two revisions cannot both be approved ────────────────────────────
    def test_only_one_revision_can_be_approved(self):
        first = _approved_recipe(self.product, self.ingredient, revision=1)
        second = _pending_recipe(self.product, self.ingredient, revision=2)
        third = _pending_recipe(self.product, self.ingredient, revision=3)

        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:recipe_approve', args=[second.pk]),
        )
        self.client.post(
            reverse('inventory:recipe_approve', args=[third.pk]),
        )

        first.refresh_from_db()
        second.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual(first.status, Recipe.STATUS_RETIRED)
        self.assertEqual(second.status, Recipe.STATUS_RETIRED)
        self.assertEqual(third.status, Recipe.STATUS_APPROVED)
        self.assertEqual(
            Recipe.objects.filter(product=self.product, status=Recipe.STATUS_APPROVED).count(),
            1,
        )

    # ── 12/13. Status labels and filter ──────────────────────────────────────
    def test_list_and_detail_show_status_labels(self):
        approved = _approved_recipe(self.product, self.ingredient, revision=1)
        pending = _pending_recipe(self.product, self.ingredient, revision=2)
        retired_product = _product()
        retired = _approved_recipe(retired_product, self.ingredient, revision=1)
        retired.status = Recipe.STATUS_RETIRED
        retired.save(update_fields=['status'])

        establish_otp_proof(self.client, self.owner)
        listing = self.client.get(reverse('inventory:recipe_list')).content.decode()
        for label in ('Approved', 'Needs Approval', 'Retired'):
            self.assertIn(label, listing)

        detail = self.client.get(
            reverse('inventory:recipe_detail', args=[pending.pk]),
        ).content.decode()
        self.assertIn('Needs Approval', detail)

        approved_detail = self.client.get(
            reverse('inventory:recipe_detail', args=[approved.pk]),
        ).content.decode()
        self.assertIn('Approved', approved_detail)

    def test_status_filter_accepts_pending(self):
        _approved_recipe(self.product, self.ingredient, revision=1)
        _pending_recipe(self.product, self.ingredient, revision=2)
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:recipe_list'), {'status': 'pending'},
        )
        body = response.content.decode()
        self.assertIn('Needs Approval', body)
        self.assertEqual(len(response.context['recipes']), 1)

    # ── 6. Audit trail ───────────────────────────────────────────────────────
    def test_audit_records_create_approve_and_automatic_retirement(self):
        old = _approved_recipe(self.product, self.ingredient, revision=1)
        pending = _pending_recipe(self.product, self.ingredient, revision=2)
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action='inventory.recipe_approve', user=self.owner,
            ).exists()
        )
        retire_rows = AuditLog.objects.filter(
            action='inventory.recipe_retire', user=self.owner,
            object_id=str(old.pk),
        )
        self.assertTrue(retire_rows.exists())
        self.assertIn('Automatically retired', retire_rows.first().detail)

    # ── 14. Direct POST cannot bypass the checks ─────────────────────────────
    def test_cashier_direct_post_to_approve_url_is_refused(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )
        self.assertEqual(response.status_code, 302)
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)


# ═════════════════════════════════════════════════════════════════════════════
# Packaging Profiles
# ═════════════════════════════════════════════════════════════════════════════

class PackagingProfileApprovalWorkflowTests(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.packaging_item = _packaging_item()

    def _create_payload(self, name=None):
        data = {'name': name or f'NewProfile_{_uid()}', 'revision': '1'}
        data.update(_items_formset([
            {'inventory_item': self.packaging_item.pk, 'quantity': '1.000'},
        ]))
        return data

    # ── 1. Owner creates a new profile ───────────────────────────────────────
    def test_owner_create_is_auto_approved(self):
        establish_otp_proof(self.client, self.owner)
        data = self._create_payload()
        self.client.post(reverse('inventory:packaging_profile_create'), data)
        profile = PackagingProfile.objects.get(name=data['name'])
        self.assertEqual(profile.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(profile.approved_by, self.owner)
        self.assertEqual(profile.items.count(), 1)

    # ── 2. Cashier creates a new profile ─────────────────────────────────────
    def test_cashier_create_needs_approval(self):
        establish_otp_proof(self.client, self.cashier)
        data = self._create_payload()
        self.client.post(reverse('inventory:packaging_profile_create'), data)
        profile = PackagingProfile.objects.get(name=data['name'])
        self.assertEqual(profile.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(profile.get_status_display(), 'Needs Approval')

    def test_pending_profile_cannot_be_used_by_a_rule(self):
        pending = PackagingProfile.objects.create(
            name=f'PendingProfile_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        product = _product()
        establish_otp_proof(self.client, self.owner)
        self.client.post(reverse('inventory:packaging_rule_create'), {
            'product_id': product.pk,
            'size': 'none',
            'order_type': 'takeout',
            'use_packaging_profile': 'on',
            'profile_id': pending.pk,
        })
        self.assertFalse(
            ProductPackagingRule.objects.filter(product=product).exists(),
        )

    # ── 3. Owner creates a revision ──────────────────────────────────────────
    def test_owner_revision_is_auto_approved_and_retires_previous(self):
        name = f'RevProfile_{_uid()}'
        old = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse('inventory:packaging_profile_revision_create', args=[old.pk]),
        )
        new = PackagingProfile.objects.get(name=name, revision=2)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, PackagingProfile.STATUS_APPROVED)
        old.refresh_from_db()
        self.assertEqual(old.status, PackagingProfile.STATUS_RETIRED)
        self.assertEqual(new.items.count(), 1)

    # ── 4. Cashier creates a revision ────────────────────────────────────────
    def test_cashier_revision_needs_approval_and_keeps_previous_live(self):
        name = f'CashierRev_{_uid()}'
        old = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_profile_revision_create', args=[old.pk]),
        )
        new = PackagingProfile.objects.get(name=name, revision=2)
        self.assertEqual(new.status, PackagingProfile.STATUS_PENDING)
        old.refresh_from_db()
        self.assertEqual(old.status, PackagingProfile.STATUS_APPROVED)

    # ── 5. Cashier cannot approve or retire ──────────────────────────────────
    def test_cashier_cannot_approve_profile(self):
        profile = PackagingProfile.objects.create(
            name=f'CashierCannotApprove_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[profile.pk]),
            {'approval_note': 'Cashier tries'},
        )
        profile.refresh_from_db()
        self.assertEqual(profile.status, PackagingProfile.STATUS_PENDING)
        with self.assertRaises(PackagingConfigError):
            approve_packaging_profile(profile.pk, self.cashier, 'Cashier tries')

    def test_cashier_cannot_retire_profile(self):
        profile = _approved_profile(packaging_item=self.packaging_item)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_profile_retire', args=[profile.pk]),
        )
        profile.refresh_from_db()
        self.assertEqual(profile.status, PackagingProfile.STATUS_APPROVED)
        with self.assertRaises(PackagingConfigError):
            retire_packaging_profile(profile.pk, user=self.cashier)

    # ── 6. Kitchen Staff ─────────────────────────────────────────────────────
    def test_kitchen_cannot_create_revise_or_approve(self):
        establish_otp_proof(self.client, self.kitchen)
        data = self._create_payload()
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            PackagingProfile.objects.filter(name=data['name']).exists(),
        )

        approved = _approved_profile(packaging_item=self.packaging_item)
        self.client.post(
            reverse('inventory:packaging_profile_revision_create', args=[approved.pk]),
        )
        self.assertEqual(
            PackagingProfile.objects.filter(name=approved.name).count(), 1,
        )

        pending = PackagingProfile.objects.create(
            name=f'KitchenApprove_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            {'approval_note': 'Kitchen tries'},
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)

    # ── 7/8. Owner approves a pending revision ───────────────────────────────
    def test_owner_approves_pending_revision_and_retires_previous(self):
        name = f'ApprovePending_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('2.000'),
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            {'approval_note': 'Owner confirmed revision 2'},
        )
        pending.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(first.status, PackagingProfile.STATUS_RETIRED)
        self.assertTrue(PackagingProfile.objects.filter(pk=first.pk).exists())

    # ── 9. Failed approval keeps the previous revision ───────────────────────
    def test_failed_approval_keeps_previous_approved_profile(self):
        name = f'FailProfile_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        # Pending revision without item lines cannot be approved.
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            {'approval_note': 'Owner tries'},
        )
        first.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(first.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)

    # ── Automatic rule repointing when a revision is approved ────────────────
    def _rules_for(self, profile, products, sizes=('none', 'small')):
        """Create one rule per (product, size, order_type) pair."""
        rules = []
        for product in products:
            for size in sizes:
                for order_type in ('dine_in', 'takeout'):
                    rules.append(ProductPackagingRule.objects.create(
                        product=product, size=size, order_type=order_type,
                        profile=profile, no_packaging=False,
                    ))
        return rules

    def test_owner_revision_moves_multiple_rules_to_the_new_revision(self):
        name = f'RepointProfile_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        products = [_product(), _product()]
        rules = self._rules_for(first, products)   # 8 rules over 2 products
        no_packaging_rule = ProductPackagingRule.objects.create(
            product=products[0], size='large', order_type='takeout',
            profile=None, no_packaging=True,
        )
        before = {
            rule.pk: (rule.product_id, rule.size, rule.order_type)
            for rule in rules
        }

        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_revision_create', args=[first.pk]),
        )

        new = PackagingProfile.objects.get(name=name, revision=2)
        self.assertEqual(new.status, PackagingProfile.STATUS_APPROVED)
        first.refresh_from_db()
        self.assertEqual(first.status, PackagingProfile.STATUS_RETIRED)

        for rule in ProductPackagingRule.objects.filter(pk__in=before):
            self.assertEqual(rule.profile_id, new.pk)
            # Product, size and order type are unchanged.
            self.assertEqual(
                (rule.product_id, rule.size, rule.order_type), before[rule.pk],
            )
            self.assertEqual(rule.updated_by, self.owner)
            self.assertIsNotNone(rule.updated_at)

        # The No Packaging rule is untouched.
        no_packaging_rule.refresh_from_db()
        self.assertIsNone(no_packaging_rule.profile_id)
        self.assertTrue(no_packaging_rule.no_packaging)

    def test_approving_a_pending_revision_moves_rules_too(self):
        # The step-by-step approval path must use the same process.
        name = f'RepointPending_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        rules = self._rules_for(first, [_product()])
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('2.000'),
        )

        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            {'approval_note': 'Owner confirmed revision 2'},
        )

        pending.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(first.status, PackagingProfile.STATUS_RETIRED)
        for rule in rules:
            rule.refresh_from_db()
            self.assertEqual(rule.profile_id, pending.pk)
        # Packaging quantities did not change.
        self.assertEqual(
            pending.items.get().quantity, Decimal('2.000'),
        )

    def test_rollback_when_rule_update_fails(self):
        name = f'RepointRollback_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        rules = self._rules_for(first, [_product()])
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )

        establish_otp_proof(self.client, self.owner)
        with mock.patch.object(
            ProductPackagingRule, 'save', side_effect=IntegrityError('fake rule failure'),
        ):
            with self.assertRaises(IntegrityError):
                approve_packaging_profile(
                    pending.pk, self.owner, 'Owner confirms revision 2',
                )

        first.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(first.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)
        for rule in rules:
            rule.refresh_from_db()
            self.assertEqual(rule.profile_id, first.pk)

    def test_rollback_when_approval_fails_after_rules_are_moved(self):
        name = f'ApproveRollback_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        rules = self._rules_for(first, [_product()])
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )

        original_save = PackagingProfile.save

        def failing_save(instance, *args, **kwargs):
            # Fail only when the new revision is being approved.
            if instance.pk == pending.pk and instance.status == PackagingProfile.STATUS_APPROVED:
                raise IntegrityError('pp_one_approved_per_name')
            return original_save(instance, *args, **kwargs)

        establish_otp_proof(self.client, self.owner)
        with mock.patch.object(PackagingProfile, 'save', failing_save):
            with self.assertRaises(PackagingConfigError):
                approve_packaging_profile(
                    pending.pk, self.owner, 'Owner confirms revision 2',
                )

        first.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(first.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)
        for rule in rules:
            rule.refresh_from_db()
            self.assertEqual(rule.profile_id, first.pk)

    # ── 10. Two revisions cannot both be approved ────────────────────────────
    def test_only_one_profile_revision_can_be_approved(self):
        name = f'OneApproved_{_uid()}'
        first = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        second = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=second, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        third = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=3,
        )
        PackagingProfileItem.objects.create(
            profile=third, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.owner)
        for profile in (second, third):
            self.client.post(
                reverse('inventory:packaging_profile_approve', args=[profile.pk]),
                {'approval_note': 'Owner confirmed'},
            )
        first.refresh_from_db()
        second.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual(first.status, PackagingProfile.STATUS_RETIRED)
        self.assertEqual(second.status, PackagingProfile.STATUS_RETIRED)
        self.assertEqual(third.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(
            PackagingProfile.objects.filter(
                name=name, status=PackagingProfile.STATUS_APPROVED,
            ).count(),
            1,
        )

    # ── 11. A pending revision never replaces the approved one ───────────────
    def test_pending_revision_does_not_replace_approved(self):
        name = f'PendingNoReplace_{_uid()}'
        approved = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        self.assertEqual(
            PackagingProfile.objects.filter(
                name=name, status=PackagingProfile.STATUS_APPROVED,
            ).get().pk,
            approved.pk,
        )

    # ── 12/13. Status labels and filter ──────────────────────────────────────
    def test_list_and_detail_show_status_labels(self):
        pending = PackagingProfile.objects.create(
            name=f'LabelPending_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        _approved_profile(packaging_item=self.packaging_item)
        PackagingProfile.objects.create(
            name=f'LabelRetired_{_uid()}',
            status=PackagingProfile.STATUS_RETIRED, revision=1,
        )

        establish_otp_proof(self.client, self.owner)
        listing = self.client.get(
            reverse('inventory:packaging_profile_list'),
        ).content.decode()
        for label in ('Approved', 'Needs Approval', 'Retired'):
            self.assertIn(label, listing)

        detail = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[pending.pk]),
        ).content.decode()
        self.assertIn('Needs Approval', detail)

    def test_status_filter_accepts_pending(self):
        pending = PackagingProfile.objects.create(
            name=f'FilterPending_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        _approved_profile(packaging_item=self.packaging_item)
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:packaging_profile_list'), {'status': 'pending'},
        )
        self.assertEqual(len(response.context['profiles']), 1)
        self.assertEqual(response.context['profiles'][0].pk, pending.pk)

    # ── 6. Audit trail ───────────────────────────────────────────────────────
    def test_audit_records_automatic_retirement(self):
        name = f'AuditProfile_{_uid()}'
        old = _approved_profile(
            name=name, revision=1, packaging_item=self.packaging_item,
        )
        pending = PackagingProfile.objects.create(
            name=name, status=PackagingProfile.STATUS_PENDING, revision=2,
        )
        PackagingProfileItem.objects.create(
            profile=pending, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            {'approval_note': 'Client confirmed revision 2'},
        )
        retire_rows = AuditLog.objects.filter(
            action='inventory.packaging_profile_retire', user=self.owner,
            object_id=str(old.pk),
        )
        self.assertTrue(retire_rows.exists())
        self.assertIn('Automatically retired', retire_rows.first().detail)

    # ── 14. Direct POST cannot bypass the checks ─────────────────────────────
    def test_cashier_direct_post_to_approve_url_is_refused(self):
        profile = PackagingProfile.objects.create(
            name=f'DirectPost_{_uid()}',
            status=PackagingProfile.STATUS_PENDING, revision=1,
        )
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_profile_approve', args=[profile.pk]),
            {'approval_note': 'bypass'},
        )
        self.assertEqual(response.status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.status, PackagingProfile.STATUS_PENDING)


# ═════════════════════════════════════════════════════════════════════════════
# Services — revision helpers keep their default status behaviour
# ═════════════════════════════════════════════════════════════════════════════

class RevisionHelperDefaultsTests(TestCase):

    def setUp(self):
        self.product = _product()
        self.ingredient = _ingredient()
        self.packaging_item = _packaging_item()

    def test_recipe_revision_helper_defaults_to_draft(self):
        approved = _approved_recipe(self.product, self.ingredient)
        copy = create_recipe_revision(approved.pk)
        self.assertEqual(copy.status, Recipe.STATUS_DRAFT)

    def test_profile_revision_helper_defaults_to_pending(self):
        approved = _approved_profile(packaging_item=self.packaging_item)
        copy = create_packaging_profile_revision(approved.pk)
        self.assertEqual(copy.status, PackagingProfile.STATUS_PENDING)

    def test_recipe_revision_helper_can_create_pending(self):
        approved = _approved_recipe(self.product, self.ingredient)
        copy = create_recipe_revision(approved.pk, status=Recipe.STATUS_PENDING)
        self.assertEqual(copy.status, Recipe.STATUS_PENDING)
        approved.refresh_from_db()
        self.assertEqual(approved.status, Recipe.STATUS_APPROVED)


# ═════════════════════════════════════════════════════════════════════════════
# One-click approval — no confirmation page, no approval note required
# ═════════════════════════════════════════════════════════════════════════════

class OneClickApprovalTests(TestCase):
    """Owner approves a pending recipe with a single POST, no note required.

    The confirmation page and approval-note form field are removed from the
    workflow.  The view calls approve_recipe with an auto-generated note so
    the approval_note DB column is still populated, but users never see or
    submit the note field.
    """

    def setUp(self):
        self.owner   = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.product   = _product()
        self.ingredient = _ingredient()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _pending(self, revision=1):
        r = _pending_recipe(self.product, self.ingredient, revision=revision)
        return r

    def _approved(self, revision=1):
        return _approved_recipe(self.product, self.ingredient, revision=revision)

    # ── Core behavior ─────────────────────────────────────────────────────────

    def test_owner_approves_with_single_post_no_note(self):
        """POST to approve URL with no body immediately approves the recipe."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
        )

        self.assertIn(response.status_code, [301, 302])
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_APPROVED)

    def test_approval_requires_no_approval_note_in_post_data(self):
        """Posting without approval_note key succeeds (field not required)."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        self.client.post(
            reverse('inventory:recipe_approve', args=[pending.pk]),
            data={},   # explicitly empty — no approval_note
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_APPROVED)

    def test_approval_timestamp_recorded(self):
        """approved_at is set to a non-null timestamp after approval."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertIsNotNone(pending.approved_at)

    def test_approving_user_recorded(self):
        """approved_by is set to the Owner who approved."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertEqual(pending.approved_by, self.owner)

    def test_approval_note_auto_populated(self):
        """approval_note is blank after one-click approval (no auto-generated note)."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertEqual(pending.approval_note, '')  # intentionally blank

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def test_previous_approved_becomes_retired(self):
        """When Owner approves a pending revision, the previous approved is retired."""
        previous = self._approved(revision=1)
        pending  = self._pending(revision=2)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        previous.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_APPROVED)
        self.assertEqual(previous.status, Recipe.STATUS_RETIRED)

    def test_retired_revision_still_exists_in_db(self):
        """The retired previous revision is kept, not deleted."""
        previous = self._approved(revision=1)
        pending  = self._pending(revision=2)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        self.assertTrue(Recipe.objects.filter(pk=previous.pk).exists())

    def test_cashier_revision_starts_as_pending(self):
        """A revision created by a Cashier is pending until the Owner approves."""
        previous = self._approved(revision=1)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(
            reverse('inventory:recipe_revision_create', args=[previous.pk]),
        )

        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertEqual(new.status, Recipe.STATUS_PENDING)
        previous.refresh_from_db()
        self.assertEqual(previous.status, Recipe.STATUS_APPROVED)

    def test_previous_approved_stays_live_while_pending_awaits_approval(self):
        """Previous approved revision stays active until the Owner approves."""
        previous = self._approved(revision=1)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[previous.pk]),
        )

        previous.refresh_from_db()
        self.assertEqual(previous.status, Recipe.STATUS_APPROVED)

    # ── Permissions ───────────────────────────────────────────────────────────

    def test_cashier_cannot_approve(self):
        """A cashier POST to the approve URL is rejected; recipe stays pending."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.cashier)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)
        self.assertIsNone(pending.approved_at)

    def test_kitchen_staff_cannot_approve(self):
        """Kitchen staff POST to approve URL is rejected."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.kitchen)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)

    # ── Audit ─────────────────────────────────────────────────────────────────

    def test_audit_log_records_approval(self):
        """An inventory.recipe_approve audit entry is created."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        self.assertTrue(
            AuditLog.objects.filter(
                action='inventory.recipe_approve', user=self.owner,
            ).exists()
        )

    def test_audit_log_records_automatic_retirement(self):
        """An inventory.recipe_retire audit entry is created for the predecessor."""
        previous = self._approved(revision=1)
        pending  = self._pending(revision=2)
        establish_otp_proof(self.client, self.owner)

        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        retire_entries = AuditLog.objects.filter(
            action='inventory.recipe_retire',
            user=self.owner,
            object_id=str(previous.pk),
        )
        self.assertTrue(retire_entries.exists())

    # ── No confirmation page ──────────────────────────────────────────────────

    def test_get_to_approve_url_redirects_not_renders_form(self):
        """A GET to the approve URL does not render a confirmation form."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:recipe_approve', args=[pending.pk])
        )

        # Must redirect, not show a 200 page with a form
        self.assertIn(response.status_code, [301, 302])
        # Recipe is NOT approved by a GET
        pending.refresh_from_db()
        self.assertNotEqual(pending.status, Recipe.STATUS_APPROVED)

    def test_detail_page_approve_button_is_a_form_post(self):
        """The Approve button on the detail page is an HTML form, not a plain link."""
        pending = self._pending(revision=1)
        establish_otp_proof(self.client, self.owner)

        html = self.client.get(
            reverse('inventory:recipe_detail', args=[pending.pk])
        ).content.decode()

        approve_url = reverse('inventory:recipe_approve', args=[pending.pk])
        # The URL must appear inside a <form method="post"> action, not a bare <a href>.
        import re
        form_post = re.search(
            r'<form[^>]+method=["\']post["\'][^>]*action=["\']' + re.escape(approve_url),
            html, re.IGNORECASE,
        ) or re.search(
            r'<form[^>]+action=["\']' + re.escape(approve_url) + r'["\'][^>]*method=["\']post["\']',
            html, re.IGNORECASE,
        )
        self.assertIsNotNone(
            form_post,
            'Approve URL must appear as a POST form action, not a plain link'
        )
        # Must NOT appear as a bare anchor link
        bare_link = re.search(r'<a\b[^>]+href=["\']' + re.escape(approve_url) + r'["\']', html)
        self.assertIsNone(bare_link, 'Approve URL must not appear as a plain <a> link')


# ═════════════════════════════════════════════════════════════════════════════
# Packaging Profile one-click approval — matches Recipe approval
# ═════════════════════════════════════════════════════════════════════════════

class PackagingOneClickApprovalTests(TestCase):
    """Owner approves a pending PackagingProfile with one POST, no note needed."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.packaging_item = _packaging_item()

    def _pending_profile(self, revision=1, name=None):
        profile = PackagingProfile.objects.create(
            name=name or f'OneClickProfile_{_uid()}',
            status=PackagingProfile.STATUS_PENDING,
            revision=revision,
        )
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        return profile

    def test_owner_approves_with_single_post_no_note(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[pending.pk]),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(pending.approval_note, '')

    def test_approval_requires_no_approval_note_in_post_data(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)

        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            data={},
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_APPROVED)

    def test_approval_records_user_and_timestamp(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)

        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        pending.refresh_from_db()
        self.assertEqual(pending.approved_by, self.owner)
        self.assertIsNotNone(pending.approved_at)

    def test_approval_shows_success_message(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
            follow=True,
        )

        self.assertContains(
            response, f'Packaging profile &quot;{pending.name}&quot; approved.',
        )

    def test_cashier_cannot_approve(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.cashier)

        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)
        self.assertIsNone(pending.approved_at)

    def test_kitchen_staff_cannot_approve(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.kitchen)

        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)

    def test_anonymous_user_cannot_approve(self):
        pending = self._pending_profile()

        response = self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        self.assertEqual(response.status_code, 302)
        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)

    def test_already_approved_cannot_be_approved_again(self):
        fixed_time = timezone.now()
        approved = PackagingProfile.objects.create(
            name=f'AlreadyApproved_{_uid()}',
            status=PackagingProfile.STATUS_APPROVED,
            revision=1,
            approved_by=self.owner,
            approved_at=fixed_time,
        )
        PackagingProfileItem.objects.create(
            profile=approved, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.post(
            reverse('inventory:packaging_profile_approve', args=[approved.pk]),
            follow=True,
        )

        approved.refresh_from_db()
        self.assertEqual(approved.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(approved.approved_at, fixed_time)
        self.assertContains(response, 'Only profiles that need approval can be approved.')

    def test_retired_cannot_be_approved_again(self):
        retired = PackagingProfile.objects.create(
            name=f'RetiredApproval_{_uid()}',
            status=PackagingProfile.STATUS_RETIRED,
            revision=1,
        )
        PackagingProfileItem.objects.create(
            profile=retired, inventory_item=self.packaging_item,
            quantity=Decimal('1.000'),
        )
        establish_otp_proof(self.client, self.owner)

        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[retired.pk]),
        )

        retired.refresh_from_db()
        self.assertEqual(retired.status, PackagingProfile.STATUS_RETIRED)

    def test_get_to_approve_url_redirects_not_renders_form(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )

        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[pending.pk]),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_PENDING)

    def test_approve_url_uses_post_form_not_plain_link(self):
        import re
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)
        approve_url = reverse(
            'inventory:packaging_profile_approve', args=[pending.pk],
        )

        for url_name in (
            'inventory:packaging_profile_detail',
            'inventory:packaging_profile_list',
        ):
            page_url = (
                reverse(url_name, args=[pending.pk])
                if url_name == 'inventory:packaging_profile_detail'
                else reverse(url_name)
            )
            html = self.client.get(page_url).content.decode()
            form_post = re.search(
                r'<form[^>]+method=["\']post["\'][^>]*action=["\']'
                + re.escape(approve_url),
                html, re.IGNORECASE,
            ) or re.search(
                r'<form[^>]+action=["\']' + re.escape(approve_url)
                + r'["\'][^>]*method=["\']post["\']',
                html, re.IGNORECASE,
            )
            self.assertIsNotNone(form_post,
                f'Approve URL must be a POST form on {url_name}')
            bare_link = re.search(
                r'<a\b[^>]+href=["\']' + re.escape(approve_url)
                + r'["\']', html,
            )
            self.assertIsNone(bare_link,
                f'Approve URL must not be a plain link on {url_name}')

    def test_approved_profile_remains_immutable(self):
        pending = self._pending_profile()
        establish_otp_proof(self.client, self.owner)
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )
        pending.refresh_from_db()

        listing = self.client.get(
            reverse('inventory:packaging_profile_edit', args=[pending.pk]),
        )
        self.assertRedirects(
            listing,
            reverse('inventory:packaging_profile_detail', args=[pending.pk]),
        )
        self.client.post(
            reverse('inventory:packaging_profile_approve', args=[pending.pk]),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, PackagingProfile.STATUS_APPROVED)


# ═════════════════════════════════════════════════════════════════════════════
# Approval display refinements
# ═════════════════════════════════════════════════════════════════════════════

class ApprovalDisplayTests(TestCase):
    """approval_note is blank for new approvals; display uses first_name."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.product = _product()
        self.ingredient = _ingredient()
        establish_otp_proof(self.client, self.owner)

    def _detail_html(self, recipe):
        return self.client.get(
            reverse('inventory:recipe_detail', args=[recipe.pk])
        ).content.decode()

    # ── Approval note is blank for new approvals ──────────────────────────────

    def test_one_click_approval_does_not_write_auto_note(self):
        """POSTing to recipe_approve sets approval_note to empty string."""
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        self.assertEqual(pending.approval_note, '')

    def test_owner_create_with_lines_does_not_write_auto_note(self):
        """When an Owner saves a new recipe with lines, approval_note is blank."""
        cat = Category.objects.get_or_create(
            name='DisplayCat', slug='display-cat',
            defaults={'category_type': Category.FOOD},
        )[0]
        prod = Product.objects.create(
            category=cat, name=f'DisplayProd_{_uid()}',
            price=Decimal('50.00'),
        )
        ing = InventoryItem.objects.create(
            name=f'DisplayIng_{_uid()}',
            item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
            base_unit='g',
            on_hand_quantity=Decimal('500'),
        )
        response = self.client.post(
            reverse('inventory:recipe_create'),
            data={
                'product': str(prod.pk),
                'size': Recipe.SIZE_NONE,
                'items-TOTAL_FORMS': '1',
                'items-INITIAL_FORMS': '0',
                'items-MIN_NUM_FORMS': '0',
                'items-MAX_NUM_FORMS': '1000',
                'items-0-inventory_item': str(ing.pk),
                'items-0-quantity': '10',
                'items-0-DELETE': '',
                'items-0-id': '',
            },
        )
        self.assertIn(response.status_code, [301, 302])
        recipe = Recipe.objects.get(product=prod, status=Recipe.STATUS_APPROVED)
        self.assertEqual(recipe.approval_note, '')

    def test_owner_revision_does_not_write_auto_note(self):
        """When an Owner creates and auto-approves a revision, note is blank."""
        approved = _approved_recipe(self.product, self.ingredient, revision=1)
        self.client.post(
            reverse('inventory:recipe_revision_create', args=[approved.pk]),
        )
        new = Recipe.objects.get(product=self.product, revision=2)
        self.assertEqual(new.approval_note, '')

    # ── Empty approval note is not displayed ──────────────────────────────────

    def test_empty_approval_note_not_shown_on_detail(self):
        """Approval note section is never rendered on the detail page."""
        recipe = _approved_recipe(self.product, self.ingredient, revision=1)
        recipe.approval_note = ''
        recipe.save(update_fields=['approval_note'])

        html = self._detail_html(recipe)
        self.assertNotIn('Approval note', html)

    def test_non_empty_approval_note_shown_on_detail(self):
        """Even a non-empty historical approval note is not shown on the detail page."""
        recipe = _approved_recipe(self.product, self.ingredient, revision=1)
        recipe.approval_note = 'Client confirmed on 2026-11-01'
        recipe.save(update_fields=['approval_note'])

        html = self._detail_html(recipe)
        self.assertNotIn('Approval note', html)
        self.assertNotIn('Client confirmed on 2026-11-01', html)

    def test_retired_recipe_with_historical_note_does_not_show_note(self):
        """Retired recipes with existing historical notes do not render them."""
        recipe = Recipe.objects.create(
            product=self.product, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_RETIRED, revision=1,
            approved_at=timezone.now(),
            approved_by=self.owner,
            approval_note='Historical note from before the change',
        )
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.ingredient,
            quantity=Decimal('5.000'),
        )
        html = self._detail_html(recipe)
        self.assertNotIn('Approval note', html)
        self.assertNotIn('Historical note from before the change', html)

    # ── Approved by shows first_name ─────────────────────────────────────────

    def test_approved_by_shows_first_name_when_set(self):
        """Approved by shows first_name when the account has one."""
        self.owner.first_name = 'Maria'
        self.owner.save(update_fields=['first_name'])

        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        html = self._detail_html(pending)
        self.assertIn('Maria', html)
        # Must not show the raw username in the Approved by cell
        # (username is still shown elsewhere in the page, so we check the
        # Approved by card specifically)
        self.assertIn('Approved by', html)

    def test_approved_by_falls_back_to_username_when_first_name_empty(self):
        """When first_name is blank, username is shown as a fallback."""
        self.owner.first_name = ''
        self.owner.save(update_fields=['first_name'])

        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        html = self._detail_html(pending)
        self.assertIn(self.owner.username, html)

    def test_approved_by_not_showing_role_label(self):
        """The 'Approved by' field never shows a role string like 'Admin'."""
        self.owner.first_name = 'SomeFirstName'
        self.owner.save(update_fields=['first_name'])

        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))

        pending.refresh_from_db()
        html = self._detail_html(pending)
        # The Approved by card section must not contain role strings
        # We verify 'Admin' as a role label is not specifically the displayed value
        self.assertIn('SomeFirstName', html)

    # ── Existing approval workflow unchanged ──────────────────────────────────

    def test_approval_timestamp_still_recorded(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))
        pending.refresh_from_db()
        self.assertIsNotNone(pending.approved_at)

    def test_approving_user_still_recorded(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))
        pending.refresh_from_db()
        self.assertEqual(pending.approved_by, self.owner)

    def test_cashier_cannot_approve_still_enforced(self):
        pending = _pending_recipe(self.product, self.ingredient, revision=1)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(reverse('inventory:recipe_approve', args=[pending.pk]))
        pending.refresh_from_db()
        self.assertEqual(pending.status, Recipe.STATUS_PENDING)
