"""Searchable Ingredient rows on the Recipe and Recipe Revision forms.

Each formset row's Inventory Item <select> is upgraded in place by
static/js/searchable-select.js. These tests pin the rendered contract (marker,
name/base-unit attributes, empty option), the dynamic add/remove hooks, the
unit map, and unchanged duplicate-ingredient validation.
"""
from decimal import Decimal
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.models import Category, Product

from .forms import RecipeItemForm
from .models import InventoryItem, Recipe, RecipeItem


def _uid():
    return uuid.uuid4().hex[:12]


def _user(role='admin'):
    return get_user_model().objects.create_user(
        username=f'ing_search_{_uid()}', password='ing-pass', role=role,
        email=unique_email(),
    )


def _category():
    return Category.objects.create(
        name=f'Ing Search Cat {_uid()}',
        slug=f'ing-search-cat-{_uid()}',
        category_type=Category.FOOD,
    )


def _product(category=None):
    return Product.objects.create(
        category=category or _category(),
        name=f'Ing Search Product {_uid()}',
        price=Decimal('80.00'),
    )


def _ingredient(name=None, unit=InventoryItem.BASE_UNIT_G):
    return InventoryItem.objects.create(
        name=name or f'Ing Search {_uid()}',
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
        base_unit=unit,
        on_hand_quantity=Decimal('1000.000'),
    )


def _recipe(product, status=Recipe.STATUS_DRAFT):
    approved = status == Recipe.STATUS_APPROVED
    return Recipe.objects.create(
        product=product,
        size=Recipe.SIZE_NONE,
        revision=1,
        status=status,
        approved_at=timezone.now() if approved else None,
        approval_note='Synthetic' if approved else '',
    )


class RecipeIngredientSearchFormTests(TestCase):
    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        self.product = _product()
        self.beans = _ingredient('Coffee Beans', InventoryItem.BASE_UNIT_G)
        self.milk = _ingredient('Whole Milk', InventoryItem.BASE_UNIT_ML)

    def test_add_form_ingredient_labels_have_no_units(self):
        response = self.client.get(reverse('inventory:recipe_create'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-searchable-select="ingredient"')
        self.assertContains(response, 'data-noun="ingredients"')
        self.assertContains(response, 'Search ingredients…')
        self.assertContains(response, f'data-name="{self.beans.name}"')
        # The dropdown label is the name only; no unit is repeated there.
        self.assertContains(response, f'>{self.beans.name}</option>')
        self.assertNotContains(response, f'{self.beans.name} (Grams (g))')
        self.assertNotContains(response, 'data-meta="g"')
        # The original empty choice is preserved.
        self.assertContains(response, '<option value="" selected>---------</option>')
        # The UNIT column still reads the correct unit from the unit map.
        self.assertContains(response, 'recipe-unit-map')
        self.assertContains(response, f'"{self.beans.pk}": "Grams (g)"')

    def test_default_quantity_is_zero(self):
        response = self.client.get(reverse('inventory:recipe_create'))

        self.assertContains(response, 'placeholder="0"')
        # Blank rows now render with an empty value so that has_changed()=False
        # on POST, allowing empty_permitted to suppress required-field errors.
        # The browser shows the placeholder "0" visually.
        self.assertContains(
            response, 'name="items-0-quantity"',
        )
        self.assertNotContains(response, 'value="0.000"')

    def test_dynamically_added_rows_default_to_zero(self):
        response = self.client.get(reverse('inventory:recipe_create'))
        html = response.content.decode()
        start = html.index('id="ri-empty-row"')
        template_html = html[start:html.index('</template>', start)]

        self.assertIn('placeholder="0"', template_html)
        # Empty value (not "0") so POST blank rows have has_changed()=False.
        self.assertIn('name="items-__prefix__-quantity"', template_html)
        self.assertNotIn('value="0.000"', template_html)

    def test_decimal_and_whole_quantities_are_accepted(self):
        for raw in ('12', '12.50', '0.25', '100.125'):
            with self.subTest(quantity=raw):
                form = RecipeItemForm(data={
                    'inventory_item': str(self.beans.pk),
                    'quantity': raw,
                })
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(
                    form.cleaned_data['quantity'], Decimal(raw),
                )

    def test_empty_form_template_is_searchable_and_add_remove_hooks_exist(self):
        response = self.client.get(reverse('inventory:recipe_create'))

        self.assertContains(response, 'id="ri-empty-row"')
        self.assertContains(response, 'id_items-__prefix__-inventory_item')
        # New rows are initialised and removed rows are torn down.
        self.assertContains(response, 'window.SearchableSelect.init(select)')
        self.assertContains(response, 'window.SearchableSelect.destroy(select)')
        self.assertContains(response, 'searchable.focus()')
        # Existing unit update behaviour is still wired.
        self.assertContains(response, "select.addEventListener('change'")
        self.assertContains(response, 'updateUnit(row)')

    def test_duplicate_ingredient_validation_is_unchanged(self):
        recipe = _recipe(self.product)
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.beans, quantity=Decimal('5.000'),
        )
        form = RecipeItemForm(
            data={'inventory_item': str(self.beans.pk), 'quantity': '10.000'},
            recipe=recipe,
        )

        self.assertFalse(form.is_valid())
        self.assertIn('already has a line', form.non_field_errors()[0])

    def test_revision_form_uses_the_same_searchable_ingredient_rows(self):
        recipe = _recipe(self.product, Recipe.STATUS_APPROVED)
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.milk, quantity=Decimal('3.000'),
        )

        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[recipe.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-searchable-select="ingredient"')
        self.assertContains(response, f'data-name="{self.milk.name}"')
        self.assertNotContains(response, 'data-meta="ml"')
        self.assertContains(response, 'Add Another Ingredient')
        self.assertContains(response, 'value="3"')   # 3.000 normalised to 3
        self.assertContains(response, 'window.SearchableSelect.init(select)')
        # The revision page loads the same component assets as the add form.
        self.assertContains(response, 'js/searchable-select.js')
        self.assertContains(response, 'css/searchable-select.css')


class QuantityStepperAttributesTests(TestCase):
    """Quantity input widget contract for the custom +/- stepper.

    The input uses step="any" so the browser accepts any decimal value without
    a step-mismatch validation error. Custom +/- buttons in the template
    increment/decrement by 1. These tests pin the rendered HTML attributes and
    the unchanged server-side validation logic.
    """

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        self.beans = _ingredient('Stepper Beans', InventoryItem.BASE_UNIT_G)

    # ── Widget attribute tests ────────────────────────────────────────────────

    def test_quantity_input_uses_step_any(self):
        """step="any" lets the browser accept any decimal without mismatch."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'step="any"')
        # The old step="0.001" must be gone.
        self.assertNotContains(response, 'step="0.001"')

    def test_quantity_input_min_is_zero(self):
        """min="0" is set; the server enforces >0 separately."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'min="0"')
        self.assertNotContains(response, 'min="0.001"')

    def test_quantity_input_has_stepper_marker(self):
        """data-qty-stepper attribute is present for the JS stepper buttons."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'data-qty-stepper="true"')

    def test_quantity_input_has_stepper_class(self):
        """quantity-stepper-input class is present so CSS hides native arrows."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'quantity-stepper-input')

    def test_stepper_buttons_rendered_in_formset_rows(self):
        """The +/- buttons appear around the quantity input in every row."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'qty-step-down')
        self.assertContains(response, 'qty-step-up')
        self.assertContains(response, 'qty-stepper')

    def test_stepper_buttons_rendered_in_empty_row_template(self):
        """The +/- buttons are inside the <template> so cloned rows get them."""
        response = self.client.get(reverse('inventory:recipe_create'))
        html = response.content.decode()
        start = html.index('id="ri-empty-row"')
        template_html = html[start:html.index('</template>', start)]
        self.assertIn('qty-step-down', template_html)
        self.assertIn('qty-step-up', template_html)
        self.assertIn('qty-stepper', template_html)
        self.assertIn('step="any"', template_html)

    def test_stepper_js_bindsteppers_present(self):
        """The bindSteppers JS function is in the page."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'bindSteppers')

    def test_revision_form_has_stepper_attributes(self):
        """New Revision form uses the same _recipe_items partial, so gets steppers."""
        product = _product()
        recipe = _recipe(product, Recipe.STATUS_APPROVED)
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.beans, quantity=Decimal('5.000'),
        )
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[recipe.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'step="any"')
        self.assertContains(response, 'data-qty-stepper="true"')
        self.assertContains(response, 'qty-step-down')
        self.assertContains(response, 'qty-step-up')

    # ── Server-side validation tests ──────────────────────────────────────────

    def test_decimal_quantities_accepted_by_form(self):
        """Decimal values like 12.50, 0.25, 100.125 pass clean_quantity."""
        for raw in ('12.50', '0.25', '100.125', '1', '0.001'):
            with self.subTest(quantity=raw):
                form = RecipeItemForm(data={
                    'inventory_item': str(self.beans.pk),
                    'quantity': raw,
                })
                self.assertTrue(form.is_valid(), f'qty={raw}: {form.errors}')
                self.assertEqual(form.cleaned_data['quantity'], Decimal(raw))

    def test_integer_quantities_accepted_by_form(self):
        """Whole-number quantities are valid."""
        for raw in ('1', '5', '100'):
            with self.subTest(quantity=raw):
                form = RecipeItemForm(data={
                    'inventory_item': str(self.beans.pk),
                    'quantity': raw,
                })
                self.assertTrue(form.is_valid(), form.errors)

    def test_zero_quantity_rejected_by_form(self):
        """qty=0 is rejected; the error message mentions 'greater than zero'."""
        form = RecipeItemForm(data={
            'inventory_item': str(self.beans.pk),
            'quantity': '0',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('greater than zero', str(form.errors['quantity']))

    def test_negative_quantity_rejected_by_form(self):
        """Negative quantities are rejected server-side."""
        for raw in ('-1', '-0.5', '-100'):
            with self.subTest(quantity=raw):
                form = RecipeItemForm(data={
                    'inventory_item': str(self.beans.pk),
                    'quantity': raw,
                })
                self.assertFalse(form.is_valid(), f'qty={raw} should be invalid')

    def test_stepper_down_from_zero_cannot_produce_negative(self):
        """The JS clamps at 0; the server rejects 0 as an extra backstop."""
        # Simulate a hypothetical POST with qty=-1 (bypassing JS).
        form = RecipeItemForm(data={
            'inventory_item': str(self.beans.pk),
            'quantity': '-1',
        })
        self.assertFalse(form.is_valid())


class ProductDropdownOverflowTests(TestCase):
    """Product dropdown CSS contract — overflow fix for the Recipe Details card.

    The Product searchable dropdown uses position:absolute and opens downward.
    main.css sets overflow:hidden on .card, which clips the dropdown at the
    card boundary. The fix is a scoped .recipe-details-card class that sets
    overflow:visible on the Recipe Details card only.
    """

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)

    def test_recipe_details_card_has_overflow_class(self):
        """The Recipe Details card carries recipe-details-card for overflow fix."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'recipe-details-card')

    def test_ingredients_card_has_overflow_class(self):
        """The Ingredients card carries recipe-ingredients-card for overflow fix."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'recipe-ingredients-card')

    def test_searchable_select_css_includes_overflow_fix(self):
        """searchable-select.css is linked and the overflow fix classes are there."""
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertContains(response, 'css/searchable-select.css')
        # The CSS file must define the overflow fix.
        import os
        css_path = os.path.join(
            os.path.dirname(__file__), '..', '..', 'static', 'css', 'searchable-select.css'
        )
        with open(os.path.normpath(css_path)) as fh:
            css = fh.read()
        self.assertIn('.recipe-details-card', css)
        self.assertIn('.recipe-ingredients-card', css)
        self.assertIn('overflow: visible', css)

    def test_revision_form_ingredients_card_has_overflow_class(self):
        """The revision form's Ingredients card also has the overflow class."""
        product = _product()
        recipe = _recipe(product, Recipe.STATUS_APPROVED)
        response = self.client.get(
            reverse('inventory:recipe_revision_create', args=[recipe.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'recipe-ingredients-card')

    def test_searchable_list_has_adequate_z_index(self):
        """z-index:1050 is set on .searchable-select__list in the CSS file."""
        import os
        css_path = os.path.join(
            os.path.dirname(__file__), '..', '..', 'static', 'css', 'searchable-select.css'
        )
        with open(os.path.normpath(css_path)) as fh:
            css = fh.read()
        # Confirm the stacking order is high enough to overlay adjacent sections.
        self.assertIn('z-index: 1050', css)


class RevisionFormInitialQuantityTests(TestCase):
    """Initial quantity values on the New Recipe Revision form strip trailing zeros.

    The form uses RecipeItemForm.__init__ to normalise the initial Decimal value
    to a compact string, e.g. Decimal('40.000') → '40', Decimal('12.500') →
    '12.5'.  Stored values, validation, and calculations are unchanged.
    """

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        self.product = _product()
        self.beans = _ingredient('Rev Beans', InventoryItem.BASE_UNIT_G)
        self.milk  = _ingredient('Rev Milk',  InventoryItem.BASE_UNIT_ML)

    def _approved_recipe_with_item(self, quantity_str):
        """Return an approved Recipe with one ingredient line at the given qty."""
        recipe = _recipe(self.product, Recipe.STATUS_APPROVED)
        RecipeItem.objects.create(
            recipe=recipe,
            inventory_item=self.beans,
            quantity=Decimal(quantity_str),
        )
        return recipe

    def _revision_html(self, quantity_str):
        """Open the New Revision form for a recipe with the given qty and return HTML."""
        recipe = self._approved_recipe_with_item(quantity_str)
        url = reverse('inventory:recipe_revision_create', args=[recipe.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    # ── Whole numbers ─────────────────────────────────────────────────────────

    def test_whole_number_40_000_shown_as_40(self):
        """Decimal('40.000') initial value renders as value="40"."""
        html = self._revision_html('40.000')
        self.assertIn('value="40"', html)
        self.assertNotIn('value="40.000"', html)

    def test_whole_number_12_000_shown_as_12(self):
        html = self._revision_html('12.000')
        self.assertIn('value="12"', html)
        self.assertNotIn('value="12.000"', html)

    def test_whole_number_1_000_shown_as_1(self):
        html = self._revision_html('1.000')
        self.assertIn('value="1"', html)
        self.assertNotIn('value="1.000"', html)

    def test_whole_number_100_000_shown_as_100(self):
        html = self._revision_html('100.000')
        self.assertIn('value="100"', html)
        self.assertNotIn('value="100.000"', html)

    # ── One significant decimal place ─────────────────────────────────────────

    def test_one_decimal_12_500_shown_as_12_5(self):
        """Decimal('12.500') → value="12.5"."""
        html = self._revision_html('12.500')
        self.assertIn('value="12.5"', html)
        self.assertNotIn('value="12.500"', html)

    def test_one_decimal_0_500_shown_as_0_5(self):
        html = self._revision_html('0.500')
        self.assertIn('value="0.5"', html)
        self.assertNotIn('value="0.500"', html)

    # ── Two significant decimal places ────────────────────────────────────────

    def test_two_decimal_12_250_shown_as_12_25(self):
        """Decimal('12.250') → value="12.25"."""
        html = self._revision_html('12.250')
        self.assertIn('value="12.25"', html)
        self.assertNotIn('value="12.250"', html)

    def test_two_decimal_0_250_shown_as_0_25(self):
        html = self._revision_html('0.250')
        self.assertIn('value="0.25"', html)
        self.assertNotIn('value="0.250"', html)

    # ── Three significant decimal places (already compact) ────────────────────

    def test_three_decimal_0_125_unchanged(self):
        """0.125 has no trailing zeros; it stays as-is."""
        html = self._revision_html('0.125')
        self.assertIn('value="0.125"', html)

    def test_three_decimal_12_125_unchanged(self):
        html = self._revision_html('12.125')
        self.assertIn('value="12.125"', html)

    # ── Empty rows still default to 0 ─────────────────────────────────────────

    def test_empty_row_template_still_defaults_to_zero(self):
        """Dynamically added rows (from <template>) still show placeholder 0.

        The initial value is now '' (empty) so has_changed()=False on POST —
        but the placeholder="0" attribute still shows 0 visually.
        """
        recipe = self._approved_recipe_with_item('40.000')
        url = reverse('inventory:recipe_revision_create', args=[recipe.pk])
        response = self.client.get(url)
        html = response.content.decode()
        start = html.index('id="ri-empty-row"')
        template_html = html[start:html.index('</template>', start)]
        self.assertIn('placeholder="0"', template_html)
        self.assertNotIn('value="0.000"', template_html)

    # ── Form-level validation still accepts decimals ──────────────────────────

    def test_form_still_accepts_decimal_quantities_after_normalise(self):
        """Posting 12.5, 0.25, 0.125 to RecipeItemForm still passes validation."""
        for raw in ('12.5', '0.25', '0.125', '40', '1'):
            with self.subTest(quantity=raw):
                form = RecipeItemForm(data={
                    'inventory_item': str(self.beans.pk),
                    'quantity': raw,
                })
                self.assertTrue(form.is_valid(), f'qty={raw}: {form.errors}')
                self.assertEqual(form.cleaned_data['quantity'], Decimal(raw))

    def test_stored_quantity_is_unchanged(self):
        """The normalisation is display-only; the DB value keeps full precision."""
        recipe = _recipe(self.product, Recipe.STATUS_APPROVED)
        item = RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.beans,
            quantity=Decimal('40.000'),
        )
        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal('40.000'))
        self.assertEqual(str(item.quantity), '40.000')

    # ── Add Recipe: new empty rows still default to 0 ─────────────────────────

    def test_add_recipe_empty_formset_row_defaults_to_zero(self):
        """On the Add Recipe page, an uninitialized row shows placeholder="0".

        The input value is empty (not "0") so has_changed()=False on POST.
        The browser displays the placeholder visually.
        """
        response = self.client.get(reverse('inventory:recipe_create'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'placeholder="0"')
        self.assertNotContains(response, 'value="0.000"')


class RevisionFormsetManagementFormTests(TestCase):
    """The revision formset management form and blank-row validation.

    Root cause: RecipeItemFormSet is an inline formset with no parent instance,
    so INITIAL_FORMS=0.  Every row (including copied ones) is treated as an
    extra form.  A blank extra row with quantity='0' had has_changed()=True,
    triggering required-field validation and blocking every first submission.

    Fix: blank rows render with an empty quantity value ('') so that
    has_changed()=False on POST and empty_permitted suppresses validation.
    """

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        self.product = _product()
        self.beans = _ingredient('Mgmt Beans', InventoryItem.BASE_UNIT_G)
        self.milk  = _ingredient('Mgmt Milk',  InventoryItem.BASE_UNIT_ML)

    def _approved_recipe(self, *qty_strings):
        """Return an approved recipe with one ingredient line per qty_string."""
        recipe = _recipe(self.product, Recipe.STATUS_APPROVED)
        items = [self.beans, self.milk]
        for i, qty in enumerate(qty_strings):
            ing = items[i] if i < len(items) else _ingredient()
            RecipeItem.objects.create(
                recipe=recipe, inventory_item=ing, quantity=Decimal(qty),
            )
        return recipe

    def _revision_url(self, recipe):
        return reverse('inventory:recipe_revision_create', args=[recipe.pk])

    # ── Management form values on GET ─────────────────────────────────────────

    def test_get_management_form_present(self):
        """Management form fields are rendered in the revision page."""
        recipe = self._approved_recipe('40.000', '12.500')
        html = self.client.get(self._revision_url(recipe)).content.decode()
        # Management form is always rendered by {{ formset.management_form }}
        self.assertIn('TOTAL_FORMS', html)
        self.assertIn('INITIAL_FORMS', html)

    def test_get_total_forms_equals_source_rows_plus_one_extra(self):
        """TOTAL_FORMS = number of source rows + 1 extra blank row.

        With 2 source rows, the page renders TOTAL_FORMS=3.
        """
        recipe = self._approved_recipe('40.000', '12.500')
        html = self.client.get(self._revision_url(recipe)).content.decode()
        # 2 source rows + 1 extra = 3 total
        self.assertIn('value="3"', html)

    def test_get_one_source_row_total_forms_is_two(self):
        """With 1 source row, TOTAL_FORMS=2."""
        recipe = self._approved_recipe('5.000')
        html = self.client.get(self._revision_url(recipe)).content.decode()
        self.assertIn('value="2"', html)

    # ── Blank extra row does not invalidate the formset ───────────────────────

    def test_blank_extra_row_with_empty_quantity_does_not_block_submit(self):
        """A blank extra row posting quantity='' must not trigger validation.

        With INITIAL_FORMS=0 all rows are extra (empty_permitted=True).
        A blank row with inventory_item='' and quantity='' has has_changed()=False
        → empty_permitted suppresses validation → formset is valid.
        This is the core fix verified here.
        """
        recipe = self._approved_recipe('40.000')
        from apps.inventory.forms import RecipeItemFormSet
        post_data = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',   # as rendered by the page
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            # Copied row (extra form 0):
            'items-0-inventory_item': str(self.beans.pk),
            'items-0-quantity': '40',
            'items-0-DELETE': '',
            'items-0-id': '',
            # Blank extra row (index 1):
            'items-1-inventory_item': '',
            'items-1-quantity': '',
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        formset = RecipeItemFormSet(post_data)
        self.assertTrue(formset.is_valid(), formset.errors)

    def test_blank_extra_row_with_zero_quantity_does_not_block_submit(self):
        """A blank extra row posting quantity='0' must NOT block submission.

        RecipeItemForm.has_changed() returns False when both inventory_item
        is empty AND quantity is zero, so empty_permitted suppresses
        validation. This covers cached HTML or manual '0' input in the blank
        field.
        """
        from apps.inventory.forms import RecipeItemFormSet
        post_data = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': str(self.beans.pk),
            'items-0-quantity': '40',
            'items-0-DELETE': '',
            'items-0-id': '',
            'items-1-inventory_item': '',
            'items-1-quantity': '0',
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        formset = RecipeItemFormSet(post_data)
        blank = formset.forms[1]
        self.assertFalse(blank.has_changed(), 'blank row with qty=0 must not be changed')
        self.assertTrue(formset.is_valid(), formset.errors)

    def test_copied_rows_post_successfully_without_modification(self):
        """Submitting the revision form with only copied rows must succeed."""
        recipe = self._approved_recipe('40.000')
        url = self._revision_url(recipe)
        post_data = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',   # as rendered by the page
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': str(self.beans.pk),
            'items-0-quantity': '40',
            'items-0-DELETE': '',
            'items-0-id': '',
            # Blank extra row with empty quantity (what the fixed HTML sends):
            'items-1-inventory_item': '',
            'items-1-quantity': '',
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        response = self.client.post(url, post_data)
        # Success: redirect to recipe detail (not a re-render of the form).
        self.assertIn(response.status_code, [301, 302])
        self.assertNotIn('/revision/', response.get('Location', ''))

    def test_missing_ingredient_on_real_row_still_produces_error(self):
        """A row with a quantity but no ingredient still fails validation."""
        from apps.inventory.forms import RecipeItemFormSet
        post_data = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            # Row with quantity but no ingredient:
            'items-0-inventory_item': '',
            'items-0-quantity': '5',
            'items-0-DELETE': '',
            'items-0-id': '',
            'items-1-inventory_item': '',
            'items-1-quantity': '',
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        formset = RecipeItemFormSet(post_data)
        self.assertFalse(formset.is_valid())

    def test_zero_quantity_on_real_ingredient_row_produces_error(self):
        """A row with an ingredient but quantity=0 fails clean_quantity."""
        from apps.inventory.forms import RecipeItemFormSet
        post_data = {
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': str(self.beans.pk),
            'items-0-quantity': '0',
            'items-0-DELETE': '',
            'items-0-id': '',
        }
        formset = RecipeItemFormSet(post_data)
        self.assertFalse(formset.is_valid())
        self.assertIn('quantity', formset.errors[0])

    def test_adding_new_ingredient_row_works(self):
        """Posting a filled-in extra row alongside copied rows saves both."""
        recipe = self._approved_recipe('40.000')
        url = self._revision_url(recipe)
        post_data = {
            'items-TOTAL_FORMS': '3',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            # Copied row (unchanged):
            'items-0-inventory_item': str(self.beans.pk),
            'items-0-quantity': '40',
            'items-0-DELETE': '',
            'items-0-id': '',
            # New row (user added):
            'items-1-inventory_item': str(self.milk.pk),
            'items-1-quantity': '12.5',
            'items-1-DELETE': '',
            'items-1-id': '',
            # Blank trailing row:
            'items-2-inventory_item': '',
            'items-2-quantity': '',
            'items-2-DELETE': '',
            'items-2-id': '',
        }
        response = self.client.post(url, post_data)
        self.assertIn(response.status_code, [301, 302])

    # ── Blank input renders with empty value, not "0" ─────────────────────────

    def test_blank_quantity_input_has_empty_value_not_zero(self):
        """The extra blank row's quantity input renders value="" not value="0".

        This is the upstream HTML fix that makes has_changed()=False on POST.
        """
        recipe = self._approved_recipe('40.000')
        html = self.client.get(self._revision_url(recipe)).content.decode()
        # The placeholder shows "0" visually; the value attribute is "".
        self.assertIn('placeholder="0"', html)
        # The blank (last) row should NOT have value="0" for quantity.
        # Find the last quantity input in the row list.
        # We check the <template> which is always blank.
        start = html.index('id="ri-empty-row"')
        tpl = html[start:html.index('</template>', start)]
        self.assertIn('placeholder="0"', tpl)
        # value="0" must not appear in the blank template row.
        self.assertNotIn('value="0"', tpl)

    def test_add_recipe_blank_row_also_has_empty_quantity(self):
        """Add Recipe blank rows also render with empty quantity value."""
        html = self.client.get(
            reverse('inventory:recipe_create')
        ).content.decode()
        start = html.index('id="ri-empty-row"')
        tpl = html[start:html.index('</template>', start)]
        self.assertNotIn('value="0"', tpl)
        self.assertIn('placeholder="0"', tpl)


class RecipeItemFormHasChangedTests(TestCase):
    """RecipeItemForm.has_changed() covers all required blank-row scenarios.

    These tests exercise the has_changed() override directly against the full
    RecipeItemFormSet so the INITIAL_FORMS=0 / empty_permitted path is real.

    Rule under test:
      has_changed() = False  when  inventory_item is empty  AND  qty in ('', None, '0', '0.000', ...)
      has_changed() = True   for every other combination
    """

    def setUp(self):
        self.admin = _user()
        establish_otp_proof(self.client, self.admin)
        cat = Category.objects.create(
            name=f'HC Cat {_uid()}', slug=f'hc-cat-{_uid()}',
            category_type=Category.FOOD,
        )
        prod = Product.objects.create(
            category=cat, name=f'HC Prod {_uid()}',
            price=Decimal('50.00'),
        )
        self.ing  = _ingredient(f'HC Ing A {_uid()}',  InventoryItem.BASE_UNIT_G)
        self.ing2 = _ingredient(f'HC Ing B {_uid()}',  InventoryItem.BASE_UNIT_ML)
        self.product = prod

    def _fs(self, item1, qty1, item0=None, qty0='40'):
        """Build a 2-row formset: row 0 is a filled copied row, row 1 is the target."""
        from apps.inventory.forms import RecipeItemFormSet
        post = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': str((item0 or self.ing).pk),
            'items-0-quantity': qty0,
            'items-0-DELETE': '',
            'items-0-id': '',
            'items-1-inventory_item': item1,
            'items-1-quantity': qty1,
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        return RecipeItemFormSet(post)

    # ── Scenario 1: empty ingredient + empty quantity ─────────────────────────

    def test_s1_empty_item_empty_qty_has_changed_false(self):
        """Empty ingredient + empty quantity → has_changed()=False, valid."""
        fs = self._fs(item1='', qty1='')
        self.assertFalse(fs.forms[1].has_changed())
        self.assertTrue(fs.forms[1].empty_permitted)
        self.assertEqual(fs.forms[1].errors, {})
        self.assertTrue(fs.is_valid(), fs.errors)

    # ── Scenario 2: empty ingredient + quantity '0' ───────────────────────────

    def test_s2_empty_item_zero_qty_has_changed_false(self):
        """Empty ingredient + quantity='0' → has_changed()=False, valid.

        This is the critical case: the browser can post '0' from a blank field
        that previously displayed value='0' (pre-fix HTML cache) or when a user
        types 0 and then clears the ingredient. The form must treat this as
        an untouched blank row and not block submission.
        """
        fs = self._fs(item1='', qty1='0')
        self.assertFalse(fs.forms[1].has_changed(),
                         "empty item + qty=0 should not be treated as changed")
        self.assertTrue(fs.forms[1].empty_permitted)
        self.assertEqual(fs.forms[1].errors, {})
        self.assertTrue(fs.is_valid(), fs.errors)

    # ── Scenario 3: empty ingredient + quantity '0.000' ───────────────────────

    def test_s3_empty_item_zero_decimal_has_changed_false(self):
        """Empty ingredient + quantity='0.000' → has_changed()=False, valid."""
        fs = self._fs(item1='', qty1='0.000')
        self.assertFalse(fs.forms[1].has_changed())
        self.assertTrue(fs.is_valid(), fs.errors)

    # ── Scenario 4: empty ingredient + positive quantity ─────────────────────

    def test_s4_empty_item_positive_qty_has_changed_true(self):
        """Empty ingredient + positive quantity → has_changed()=True, invalid.

        The user typed a quantity but forgot to pick an ingredient.
        Validation must fire so the error is surfaced.
        """
        fs = self._fs(item1='', qty1='5')
        self.assertTrue(fs.forms[1].has_changed())
        self.assertFalse(fs.is_valid())
        self.assertIn('inventory_item', fs.errors[1])

    # ── Scenario 5: ingredient + zero quantity ────────────────────────────────

    def test_s5_ingredient_zero_qty_produces_error(self):
        """Selected ingredient + quantity=0 → has_changed()=True, invalid.

        The user selected an ingredient but left quantity at 0. clean_quantity
        must reject it. Using ing2 to avoid duplicate-ingredient error.
        """
        fs = self._fs(item1=str(self.ing2.pk), qty1='0')
        self.assertTrue(fs.forms[1].has_changed())
        self.assertFalse(fs.is_valid())
        self.assertIn('quantity', fs.errors[1])

    # ── Scenario 6: ingredient + valid positive quantity ─────────────────────

    def test_s6_ingredient_positive_qty_valid(self):
        """Selected ingredient + positive quantity → has_changed()=True, valid.

        Uses ing2 (different ingredient from row 0) to avoid duplicate error.
        """
        fs = self._fs(item1=str(self.ing2.pk), qty1='5')
        self.assertTrue(fs.forms[1].has_changed())
        self.assertTrue(fs.is_valid(), fs.errors)

    # ── Scenario 7: ingredient + invalid non-numeric quantity ─────────────────

    def test_s7_ingredient_invalid_qty_produces_error(self):
        """Selected ingredient + non-numeric quantity → has_changed()=True, invalid."""
        fs = self._fs(item1=str(self.ing2.pk), qty1='abc')
        self.assertTrue(fs.forms[1].has_changed())
        self.assertFalse(fs.is_valid())
        self.assertIn('quantity', fs.errors[1])

    # ── Add Recipe form unaffected ────────────────────────────────────────────

    def test_add_recipe_blank_row_still_ignored(self):
        """Add Recipe form blank rows also use RecipeItemForm, so the same fix
        applies: a blank row with qty=0 must not block submission."""
        from apps.inventory.forms import RecipeItemFormSet
        post = {
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': '',
            'items-0-quantity': '0',
            'items-0-DELETE': '',
            'items-0-id': '',
        }
        fs = RecipeItemFormSet(post)
        self.assertFalse(fs.forms[0].has_changed())
        self.assertTrue(fs.is_valid(), fs.errors)

    # ── End-to-end: revision POST with zero blank row succeeds ────────────────

    def test_revision_post_with_zero_blank_row_saves(self):
        """Full HTTP POST of revision form with qty='0' in blank row saves."""
        recipe = _recipe(self.product, Recipe.STATUS_APPROVED)
        RecipeItem.objects.create(
            recipe=recipe, inventory_item=self.ing, quantity=Decimal('40.000'),
        )
        url = reverse('inventory:recipe_revision_create', args=[recipe.pk])
        post = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-inventory_item': str(self.ing.pk),
            'items-0-quantity': '40',
            'items-0-DELETE': '',
            'items-0-id': '',
            'items-1-inventory_item': '',
            'items-1-quantity': '0',  # the problematic case
            'items-1-DELETE': '',
            'items-1-id': '',
        }
        response = self.client.post(url, post)
        # Must redirect (save succeeded), not re-render (blocked)
        self.assertIn(response.status_code, [301, 302],
                      f'Expected redirect but got {response.status_code}')
        self.assertNotIn('/revision/', response.get('Location', ''))
