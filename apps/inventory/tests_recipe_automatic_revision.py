"""Product status labels and automatic Recipe revision numbering.

Part 1: the Product dropdown shows product-wide occupancy:
"Available" (nothing occupied), "Partially configured" (some occupied) or
"Already has recipe" (every valid Product + Size combination is occupied).
Only fully configured products are disabled.

Part 2: revision numbers are assigned by the server from Product + Size. The
maximum is taken across every status, including retired, so a number is never
reused.  Submitted revision values are ignored.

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
_PASSWORD = 'test-auto-revision-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'auto_rev_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _product(has_sizes=False):
    category = Category.objects.create(
        name=f'AutoRevCat_{_uid()}', slug=f'auto-rev-cat-{_uid()}',
        category_type=Category.FOOD,
    )
    return Product.objects.create(
        category=category,
        name=f'AutoRevProd_{_uid()}',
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
        name=f'AutoRevIng_{_uid()}',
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


class ProductStatusLabelTests(TestCase):

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        self.add_url = reverse('inventory:recipe_create')

    def _statuses(self, response):
        return response.context['form'].fields['product'].widget.product_statuses

    def _disabled(self, response):
        return response.context['form'].fields['product'].widget.disabled_product_pks

    def test_history_with_another_valid_size_is_partially_configured(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)

        self.assertEqual(
            self._statuses(response)[str(product.pk)],
            'Partially configured',
        )
        self.assertNotIn(str(product.pk), self._disabled(response))
        self.assertContains(response, 'data-status="Partially configured"')

    def test_exact_conflict_is_already_has_recipe_and_disabled(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)

        self.assertEqual(
            self._statuses(response)[str(product.pk)], 'Already has recipe',
        )
        self.assertIn(str(product.pk), self._disabled(response))
        self.assertContains(response, 'data-status="Already has recipe"')

    def test_product_without_history_is_available(self):
        product = _product()
        response = self.client.get(self.add_url)

        self.assertEqual(self._statuses(response)[str(product.pk)], 'Available')
        self.assertNotIn(str(product.pk), self._disabled(response))

    def test_product_is_disabled_only_when_every_size_is_taken(self):
        product = _product(has_sizes=True)
        for size in (Recipe.SIZE_NONE, Recipe.SIZE_SMALL,
                     Recipe.SIZE_MEDIUM, Recipe.SIZE_LARGE, Recipe.SIZE_HOT):
            _recipe(product, size=size, status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)

        self.assertIn(str(product.pk), self._disabled(response))

    def test_active_statuses_are_history_but_retired_is_not(self):
        for index, status in enumerate((
            Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING, Recipe.STATUS_APPROVED,
        )):
            product = _product(has_sizes=True)
            _recipe(product, size=Recipe.SIZE_MEDIUM, status=status)
            response = self.client.get(self.add_url)
            self.assertEqual(
                self._statuses(response)[str(product.pk)],
                'Partially configured',
                f'{status} must count as an occupied configuration',
            )

        retired = _product(has_sizes=True)
        _recipe(retired, size=Recipe.SIZE_MEDIUM, status=Recipe.STATUS_RETIRED)
        response = self.client.get(self.add_url)
        self.assertEqual(
            self._statuses(response)[str(retired.pk)], 'Available',
            'retired recipes are not live history',
        )

    def test_status_map_exposes_all_three_labels(self):
        with_history = _product(has_sizes=True)
        _recipe(with_history, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_APPROVED)
        conflicting = _product()
        _recipe(conflicting, status=Recipe.STATUS_APPROVED)
        available = _product()
        response = self.client.get(self.add_url)
        statuses = self._statuses(response)

        self.assertEqual(statuses[str(with_history.pk)],
                         'Partially configured')
        self.assertEqual(statuses[str(conflicting.pk)], 'Already has recipe')
        self.assertEqual(statuses[str(available.pk)], 'Available')

    def test_beverage_uses_only_its_priced_sizes(self):
        category = Category.objects.create(
            name=f'AutoRevDrink_{_uid()}', slug=f'auto-rev-drink-{_uid()}',
            category_type=Category.DRINK,
        )
        product = Product.objects.create(
            category=category,
            name=f'AutoRevBev_{_uid()}',
            price=None,
            price_medium=Decimal('39.00'),
            price_large=Decimal('49.00'),
            has_sizes=True,
            stock_quantity=0,
        )
        _recipe(product, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)

        self.assertEqual(
            self._statuses(response)[str(product.pk)],
            'Partially configured',
            'Large is still free; Regular and Hot are not valid sizes',
        )
        self.assertNotIn(str(product.pk), self._disabled(response))

        _recipe(product, size=Recipe.SIZE_LARGE,
                status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)
        self.assertEqual(
            self._statuses(response)[str(product.pk)],
            'Already has recipe',
        )
        self.assertIn(str(product.pk), self._disabled(response))

    def test_unsized_food_recipe_covers_both_order_types(self):
        product = _product()
        _recipe(product, size=Recipe.SIZE_NONE, status=Recipe.STATUS_APPROVED)
        response = self.client.get(self.add_url)

        self.assertEqual(
            self._statuses(response)[str(product.pk)],
            'Already has recipe',
        )
        self.assertIn(str(product.pk), self._disabled(response))


class AutomaticRevisionNumberTests(TestCase):

    def setUp(self):
        self.admin = _user()
        self.owner = _user()
        establish_otp_proof(self.client, self.admin)

    def _create(self, product, size=Recipe.SIZE_NONE, revision=None):
        data = {
            'product': product.pk,
        }
        if size is not None:
            data['size'] = size
        if revision is not None:
            data['revision'] = revision
        return self.client.post(reverse('inventory:recipe_create'), data)

    def test_first_recipe_gets_revision_one_and_ignores_submitted_value(self):
        product = _product()
        response = self._create(product, revision=99)

        recipe = Recipe.objects.get(product=product)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(recipe.revision, 1,
                         'the browser value must not override the server')

    def test_next_revision_is_two_then_three(self):
        product = _product()
        ingredient = _ingredient()
        source = _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        RecipeItem.objects.create(
            recipe=source, inventory_item=ingredient,
            quantity=Decimal('10.000'),
        )

        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[source.pk]),
            _formset_data([{'inventory_item': ingredient.pk,
                            'quantity': '11.000'}]),
        )
        rev_two = Recipe.objects.get(product=product, revision=2)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[rev_two.pk]),
        )

        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[rev_two.pk]),
            _formset_data([{'inventory_item': ingredient.pk,
                            'quantity': '12.000'}]),
        )
        rev_three = Recipe.objects.get(product=product, revision=3)
        self.assertRedirects(
            response, reverse('inventory:recipe_detail', args=[rev_three.pk]),
        )
        self.assertEqual(
            list(Recipe.objects.filter(product=product)
                 .order_by('revision')
                 .values_list('revision', flat=True)),
            [1, 2, 3],
        )

    def test_retired_revisions_still_advance_the_sequence(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_RETIRED, revision=1)
        _recipe(product, status=Recipe.STATUS_RETIRED, revision=2)
        approved = _recipe(product, status=Recipe.STATUS_APPROVED, revision=3)

        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[approved.pk]),
        )

        self.assertEqual(response.context['next_revision'], 4)

    def test_revision_data_counts_retired_rows(self):
        product = _product()
        _recipe(product, status=Recipe.STATUS_RETIRED, revision=2)
        response = self.client.get(reverse('inventory:recipe_create'))

        numbers = response.context['form'].revision_data['numbers']
        self.assertEqual(numbers[str(product.pk)]['none'], 3)

    def test_different_sizes_have_independent_sequences(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_SMALL, status=Recipe.STATUS_RETIRED,
                revision=3)
        _recipe(product, size=Recipe.SIZE_MEDIUM, status=Recipe.STATUS_RETIRED,
                revision=7)

        self._create(product, size=Recipe.SIZE_SMALL)
        self._create(product, size=Recipe.SIZE_MEDIUM)

        self.assertEqual(
            Recipe.objects.get(product=product, size=Recipe.SIZE_SMALL,
                               revision=4).revision,
            4,
        )
        self.assertEqual(
            Recipe.objects.get(product=product, size=Recipe.SIZE_MEDIUM,
                               revision=8).revision,
            8,
        )

    def test_each_product_has_its_own_sequence(self):
        first_product = _product()
        second_product = _product()
        third_product = _product()
        _recipe(first_product, status=Recipe.STATUS_RETIRED, revision=2)
        _recipe(second_product, status=Recipe.STATUS_RETIRED, revision=5)

        self._create(first_product)
        self._create(second_product)
        self._create(third_product)

        self.assertTrue(Recipe.objects.filter(
            product=first_product,
            revision=3,
        ).exists())
        self.assertTrue(Recipe.objects.filter(
            product=second_product,
            revision=6,
        ).exists())
        self.assertTrue(Recipe.objects.filter(
            product=third_product,
            revision=1,
        ).exists())

    def test_submitted_revision_cannot_override_calculation(self):
        product = _product(has_sizes=True)
        _recipe(product, size=Recipe.SIZE_MEDIUM,
                status=Recipe.STATUS_APPROVED, revision=5)

        self._create(product, size=Recipe.SIZE_LARGE, revision=50)

        self.assertTrue(Recipe.objects.filter(
            product=product, size=Recipe.SIZE_LARGE, revision=1,
        ).exists())
        self.assertFalse(Recipe.objects.filter(
            product=product, size=Recipe.SIZE_LARGE, revision=50,
        ).exists())

    def test_repeated_revision_submissions_do_not_reuse_a_number(self):
        product = _product()
        ingredient = _ingredient()
        source = _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        RecipeItem.objects.create(
            recipe=source, inventory_item=ingredient,
            quantity=Decimal('10.000'),
        )
        establish_otp_proof(self.client, _user('cashier'))
        url = reverse('inventory:recipe_revision_create', args=[source.pk])
        data = _formset_data([{'inventory_item': ingredient.pk,
                               'quantity': '11.000'}])

        first = self.client.post(url, data)
        second = self.client.post(url, data)

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 200,
                         'the open revision blocks a second submission')
        self.assertEqual(
            list(Recipe.objects.filter(product=product)
                 .order_by('revision')
                 .values_list('revision', flat=True)),
            [1, 2],
        )

    def test_failed_revision_keeps_the_approved_recipe_active(self):
        product = _product()
        source = _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        response = self.client.post(
            reverse('inventory:recipe_revision_create', args=[source.pk]),
            {'items-TOTAL_FORMS': '0', 'items-INITIAL_FORMS': '0',
             'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000'},
        )

        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.status, Recipe.STATUS_APPROVED)
        self.assertEqual(
            Recipe.objects.filter(product=product).count(), 1,
            'no revision row is left behind after a failed submission',
        )

    def test_add_page_hides_revision_number_information(self):
        response = self.client.get(reverse('inventory:recipe_create'))

        self.assertNotContains(response, 'recipe-revision-display')
        self.assertNotContains(response, 'Revision number')
        self.assertNotContains(response, 'Revision numbering is automatic')
        self.assertNotContains(response, 'name="revision"')
        self.assertNotContains(response, 'recipe-revision-data')

    def test_revision_page_hides_revision_number_information(self):
        product = _product()
        source = _recipe(product, status=Recipe.STATUS_APPROVED, revision=1)
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[source.pk]),
        )

        self.assertNotContains(response, 'Next revision')
        self.assertNotContains(response, 'automatically assigned')
        self.assertNotContains(response, 'never reused')
        self.assertNotContains(response, 'name="revision"')
