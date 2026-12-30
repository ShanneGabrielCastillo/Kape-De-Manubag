"""Duplicate Recipe prevention.

A recipe owns one (product, size) configuration for both dine-in and takeout.
A second recipe for the same Product + Size is refused and staff are directed
to the existing New Revision flow.  Drafts, recipes waiting for approval and
approved recipes all count; retired recipes do not.

Covers:

  1.  A product without a recipe stays selectable.
  2.  A product that already owns every size is identified
      ("Already has recipe") in the Product dropdown.
  3.  A duplicate approved recipe is rejected.
  4.  A duplicate pending recipe is rejected.
  5.  A duplicate draft recipe is rejected.
  6.  A retired recipe does not block a replacement.
  7.  Different sizes can each have their own recipe.
  8.  A duplicate Product + Size is rejected even when it is posted with a
      fresh revision number, so bypassing the dropdown cannot create a second
      header.
  9.  New Revision still creates rev 2 and retires rev 1 when approved.

All fixtures are synthetic.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import InventoryItem, Recipe, RecipeItem
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'test-recipe-dupes-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'dupe_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _product(has_sizes=False, category_type=Category.FOOD):
    name = f'DupeProd_{_uid()}'
    category = Category.objects.create(
        name=f'DupeCat_{_uid()}', slug=f'dupe-cat-{_uid()}',
        category_type=category_type,
    )
    return Product.objects.create(
        category=category,
        name=name,
        price=Decimal('60.00'),
        has_sizes=has_sizes,
        price_medium=Decimal('70.00') if has_sizes else None,
        price_large=Decimal('80.00') if has_sizes else None,
        stock_quantity=0,
    )


def _recipe(product, size=Recipe.SIZE_NONE,
            status=Recipe.STATUS_DRAFT, revision=1):
    approved = status == Recipe.STATUS_APPROVED
    return Recipe.objects.create(
        product=product,
        size=size,
        status=status,
        revision=revision,
        approved_at=timezone.now() if approved else None,
        approval_note='Synthetic' if approved else '',
    )


def _ingredient():
    return InventoryItem.objects.create(
        name=f'DupeIng_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=InventoryItem.BASE_UNIT_G,
        on_hand_quantity=Decimal('1000.000'),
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


class DuplicateRecipePreventionTests(TestCase):

    def setUp(self):
        self.admin = _user()
        self.cashier = _user('cashier')
        establish_otp_proof(self.client, self.admin)
        self.create_url = reverse('inventory:recipe_create')

    def _post(self, product, size=None, revision=1, rows=None):
        data = {
            'product': product.pk,
            'revision': str(revision),
        }
        if size is not None:
            data['size'] = size
        if rows is not None:
            data.update(_formset_data(rows))
        return self.client.post(self.create_url, data)

    # ── 1/2. Dropdown availability ────────────────────────────────────────────

    def test_product_without_recipe_is_selectable(self):
        _product()
        response = self.client.get(self.create_url)

        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(form.fields['product'].widget.disabled_product_pks, set())
        self.assertEqual(form.duplicate_guard_data['configs'], {})
        self.assertNotContains(response, 'data-status="Already has recipe"')
        self.assertContains(response, 'recipe-duplicate-guard')
        self.assertContains(response, 'recipe-duplicate-note')

    def test_product_with_existing_recipe_is_marked_unavailable(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.create_url)

        form = response.context['form']
        self.assertEqual(
            form.fields['product'].widget.disabled_product_pks, {str(product.pk)},
        )
        self.assertContains(response, 'Already has recipe')
        self.assertContains(response, 'data-status="Already has recipe"')
        # The configuration index drives updates when the size changes.
        self.assertEqual(
            form.duplicate_guard_data['configs'][str(product.pk)][0]['size'],
            Recipe.SIZE_NONE,
        )
        # The script resolves a product's only possible size while the Size
        # field is still blank (the initial state of the Add form).
        self.assertEqual(
            form.duplicate_guard_data['sizes'][str(product.pk)],
            [Recipe.SIZE_NONE],
        )

    def test_guard_data_exposes_the_sizes_each_product_can_offer(self):
        sized = _product(has_sizes=True)
        plain = _product()
        response = self.client.get(self.create_url)

        sizes = response.context['form'].duplicate_guard_data['sizes']
        self.assertEqual(
            sizes[str(sized.pk)],
            [Recipe.SIZE_NONE, Recipe.SIZE_SMALL, Recipe.SIZE_MEDIUM,
             Recipe.SIZE_LARGE, Recipe.SIZE_HOT],
        )
        self.assertEqual(sizes[str(plain.pk)], [Recipe.SIZE_NONE])

    def test_sized_product_stays_selectable_until_a_size_is_chosen(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.create_url)

        form = response.context['form']
        self.assertEqual(form.fields['product'].widget.disabled_product_pks, set())
        # The script gets the Medium configuration and disables it on change.
        configs = form.duplicate_guard_data['configs'][str(product.pk)]
        self.assertEqual([c['size'] for c in configs], [Recipe.SIZE_MEDIUM])

    def test_guard_data_declares_the_live_statuses_and_availability_label(self):
        response = self.client.get(self.create_url)

        data = response.context['form'].duplicate_guard_data
        self.assertEqual(
            set(data['activeStatuses']),
            {Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING,
             Recipe.STATUS_APPROVED},
        )
        self.assertNotIn(Recipe.STATUS_RETIRED, data['activeStatuses'])
        self.assertEqual(data['availableLabel'], 'Available')

    def test_guard_data_covers_every_size(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_SMALL,
                status=Recipe.STATUS_APPROVED)
        _recipe(product, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_PENDING)
        _recipe(product, size=Recipe.SIZE_LARGE,
                status=Recipe.STATUS_DRAFT)
        # A retired recipe must not be offered as taken.
        _recipe(product, size=Recipe.SIZE_HOT,
                status=Recipe.STATUS_RETIRED)
        response = self.client.get(self.create_url)

        configs = response.context['form'].duplicate_guard_data['configs'][
            str(product.pk)
        ]
        self.assertEqual(
            {(c['size'], c['status']) for c in configs},
            {
                (Recipe.SIZE_SMALL, Recipe.STATUS_APPROVED),
                (Recipe.SIZE_MEDIUM, Recipe.STATUS_PENDING),
                (Recipe.SIZE_LARGE, Recipe.STATUS_DRAFT),
            },
        )
        self.assertNotIn(
            'order_type_scope',
            response.context['form'].fields,
        )

    def test_template_exposes_the_size_validation_notes(self):
        response = self.client.get(self.create_url)

        self.assertContains(response, 'recipe-size-note')
        self.assertContains(response, 'recipe-duplicate-note')
        self.assertNotContains(response, 'recipe-scope-note')

    # ── 3/4/5. Every live status blocks ───────────────────────────────────────

    def _assert_duplicate_rejected(self, existing):
        response = self._post(existing.product, revision=existing.revision + 1)

        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors['product']
        self.assertIn('Use New Revision', errors[0])
        self.assertEqual(
            Recipe.objects.filter(product=existing.product).count(), 1,
        )

    def test_duplicate_approved_recipe_is_rejected(self):
        self._assert_duplicate_rejected(
            _recipe(_product(), status=Recipe.STATUS_APPROVED),
        )

    def test_duplicate_pending_recipe_is_rejected(self):
        self._assert_duplicate_rejected(
            _recipe(_product(), status=Recipe.STATUS_PENDING),
        )

    def test_duplicate_draft_recipe_is_rejected(self):
        self._assert_duplicate_rejected(
            _recipe(_product(), status=Recipe.STATUS_DRAFT),
        )

    def test_retired_recipe_does_not_block_a_replacement(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_RETIRED, revision=1)
        response = self._post(product, revision=2)

        self.assertRedirects(
            response,
            reverse(
                'inventory:recipe_detail',
                args=[Recipe.objects.get(product=product, revision=2).pk],
            ),
        )

    # ── 6/7. Different configurations stay possible ──────────────────────────

    def test_different_sizes_can_each_have_a_recipe(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_SMALL,
                status=Recipe.STATUS_APPROVED)
        response = self._post(product, size=Recipe.SIZE_MEDIUM, revision=1)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(Recipe.objects.filter(product=product).values_list('size', flat=True)),
            {Recipe.SIZE_SMALL, Recipe.SIZE_MEDIUM},
        )

    def test_same_product_and_size_is_rejected(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_APPROVED)
        response = self._post(product, revision=2)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Use New Revision',
                      response.context['form'].errors['product'][0])
        self.assertEqual(Recipe.objects.filter(product=product).count(), 1)

    # ── 8. Bypassing the dropdown ─────────────────────────────────────────────

    def test_backend_rejects_duplicate_even_with_a_fresh_revision_number(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        response = self._post(product, revision=7)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Recipe.objects.filter(product=product).count(), 1,
            'a crafted POST cannot create a second header',
        )
        self.assertContains(response, 'Use New Revision')

    def test_cashier_duplicate_is_rejected_too(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_APPROVED)
        establish_otp_proof(self.client, self.cashier)
        response = self._post(product, revision=2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Recipe.objects.filter(product=product).count(), 1)

    # ── 9. New Revision still works ───────────────────────────────────────────

    def test_new_revision_is_still_approved_and_retires_the_previous(self):
        product = _product()
        ingredient = _ingredient()
        old = _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        RecipeItem.objects.create(
            recipe=old, inventory_item=ingredient, quantity=Decimal('10.000'),
        )

        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[old.pk]),
            _formset_data([{'inventory_item': ingredient.pk,
                            'quantity': '12.500'}]),
        )

        new = Recipe.objects.get(product=product, revision=2)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, Recipe.STATUS_APPROVED)
        self.assertEqual(new.items.get().quantity, Decimal('12.500'))
        old.refresh_from_db()
        self.assertEqual(old.status, Recipe.STATUS_RETIRED)
        self.assertEqual(old.items.count(), 1, 'history is preserved')

    def test_revision_form_does_not_enable_the_duplicate_guard(self):
        product = _product()
        old = _recipe(product, status=Recipe.STATUS_APPROVED)
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[old.pk]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'recipe-duplicate-guard')
