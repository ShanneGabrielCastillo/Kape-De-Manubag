"""
apps/inventory/forms.py
=======================
Forms for the ingredient inventory management screens.

Phase 2B-A: IngredientItemForm for creating ingredient InventoryItem records.
Phase 2B-C: PackagingItemForm for creating packaging InventoryItem records.
Phase 2B-B+: Additional forms (adjustment, wastage) will be added here.

Authorization: all form-bearing views use @cashier_or_admin_required.
"""

from django import forms
from django.db.models import Max, Q

from .models import InventoryItem


class IngredientItemForm(forms.ModelForm):
    """
    Create an InventoryItem whose item_type is always 'ingredient'.

    item_type is not exposed to the user — it is pinned to 'ingredient' on the
    form instance and re-checked on POST. A request that submits any other
    item_type is rejected, so packaging items cannot be created through the
    ingredient endpoint.

    Only the fields that staff can set at creation time are exposed.
    Fields managed by the system (reserved_quantity, created_at, updated_at)
    are excluded — they must never be writable through the UI.

    available_quantity is a derived property, not a stored field.
    """

    class Meta:
        model = InventoryItem
        fields = [
            'name',
            'base_unit',
            'on_hand_quantity',
            'low_stock_threshold',
            'description',
        ]
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Coffee Powder, Oat Milk, Sugar Syrup',
                'autofocus': True,
            }),
            'base_unit': forms.Select(attrs={'class': 'form-control'}),
            'on_hand_quantity': forms.NumberInput(attrs={
                'class': 'form-control',
                'placeholder': '0.000',
                'step': '0.001',
                'min': '0',
            }),
            'low_stock_threshold': forms.NumberInput(attrs={
                'class': 'form-control',
                'placeholder': '0.000',
                'step': '0.001',
                'min': '0',
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'Optional notes about this ingredient or packaging material.',
            }),
        }
        labels = {
            'name': 'Item Name',
            'base_unit': 'Base Unit',
            'on_hand_quantity': 'Initial On-Hand Quantity',
            'low_stock_threshold': 'Low-Stock Alert Threshold',
            'description': 'Description',
        }
        help_texts = {
            'name': 'Unique name. Case-insensitive — "Rice" and "rice" are the same item.',
            'base_unit': (
                'The base unit for all stock quantities. '
                'Once stock, movement history, or dependent recipe, packaging, '
                'conversion, purchase, or reservation records exist, this cannot '
                'be changed. '
                'Use g (grams) for solid ingredients, ml for liquids, pcs for discrete items.'
            ),
            'on_hand_quantity': 'Starting stock. Enter 0 to begin tracking without initial stock.',
            'low_stock_threshold': 'You will see a low-stock alert when available quantity falls at or below this value.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The Add Ingredient screen shows labels and placeholders without these
        # helper texts. Clear them on this form only; model help_text and other
        # forms stay unchanged.
        for field_name in (
            'name', 'base_unit', 'on_hand_quantity', 'low_stock_threshold',
        ):
            self.fields[field_name].help_text = ''
        # item_type is not a form field; pin it on the instance so both model
        # validation and save() persist an ingredient.
        self.instance.item_type = InventoryItem.ITEM_TYPE_INGREDIENT

    def save(self, commit=True):
        """Force every newly created ingredient to start active."""
        instance = super().save(commit=False)
        instance.is_active = True
        if commit:
            instance.save()
            self.save_m2m()
        return instance

    def clean(self):
        """Reject a POST that tries to dictate a non-ingredient item_type."""
        cleaned_data = super().clean()
        submitted_type = (self.data.get('item_type') or '').strip()
        if submitted_type and submitted_type != InventoryItem.ITEM_TYPE_INGREDIENT:
            raise forms.ValidationError(
                'This form only creates ingredient items. '
                'Use Packaging Inventory to add packaging materials.'
            )
        return cleaned_data

    def clean_on_hand_quantity(self):
        """
        Reject negative on-hand values at the form level before the model
        clean() runs. This prevents the model's reserved_quantity cross-check
        from raising a ValidationError on a field that is not in the form.
        """
        from decimal import Decimal
        value = self.cleaned_data.get('on_hand_quantity')
        if value is not None and value < Decimal('0'):
            raise forms.ValidationError('On-hand quantity cannot be negative.')
        return value

    def clean_low_stock_threshold(self):
        """Reject negative threshold values at the form level."""
        from decimal import Decimal
        value = self.cleaned_data.get('low_stock_threshold')
        if value is not None and value < Decimal('0'):
            raise forms.ValidationError('Low-stock threshold cannot be negative.')
        return value


class IngredientEditForm(forms.ModelForm):
    """Edit an ingredient's Active/Inactive status only."""

    class Meta:
        model = InventoryItem
        fields = ['is_active']
        widgets = {
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
        }
        labels = {'is_active': 'Active'}
        help_texts = {
            'is_active': 'Inactive items are hidden from ingredient selection screens.',
        }


# ── Shared reason choices for adjustment and wastage ──────────────────────────

ADJUSTMENT_REASON_CHOICES = [
    ('', '— Select a reason —'),
    ('stock_count_correction', 'Stock count correction'),
    ('supplier_short_delivery', 'Supplier short delivery'),
    ('returned_to_supplier', 'Returned to supplier'),
    ('found_unrecorded_stock', 'Found unrecorded stock'),
    ('other', 'Other (describe in notes)'),
]

WASTAGE_REASON_CHOICES = [
    ('', '— Select a reason —'),
    ('expired', 'Expired / past use-by date'),
    ('spilled', 'Spilled or dropped'),
    ('contaminated', 'Contaminated / unusable'),
    ('overproduction', 'Overproduction / excess'),
    ('damaged', 'Damaged packaging'),
    ('other', 'Other (describe in notes)'),
]


class AdjustmentForm(forms.Form):
    """
    Stock adjustment form — sets on_hand_quantity to a new absolute value.

    record_adjustment() uses optimistic concurrency: it compares the value
    the user loaded against the current DB value and rejects the write if
    they differ. The hidden `expected_on_hand` field carries that snapshot
    from GET to POST.

    The form does not perform the adjustment itself — it only collects and
    validates the inputs. The view calls record_adjustment() inside
    transaction.atomic().
    """

    new_on_hand = forms.DecimalField(
        label='New On-Hand Quantity',
        min_value=0,
        decimal_places=3,
        max_digits=14,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'step': '0.001',
            'min': '0',
            'autofocus': True,
        }),
        help_text=(
            'Enter the corrected physical count in the item\'s base unit. '
            'This replaces the current recorded quantity.'
        ),
    )

    # Hidden snapshot of on_hand_quantity at page-load time.
    # Passed back by the browser so the service can detect concurrent changes.
    expected_on_hand = forms.DecimalField(
        widget=forms.HiddenInput(),
        required=True,
    )

    reason_code = forms.ChoiceField(
        label='Reason',
        choices=ADJUSTMENT_REASON_CHOICES,
        widget=forms.Select(attrs={'class': 'form-control'}),
        required=True,
    )

    note = forms.CharField(
        label='Notes',
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'Additional context (required if reason is "Other").',
        }),
        max_length=500,
    )

    def __init__(self, *args, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._item = item
        # On GET, pre-fill expected_on_hand with the current DB value so it
        # travels to the browser and comes back in the POST unchanged.
        if item is not None and not args and 'data' not in kwargs:
            self.fields['expected_on_hand'].initial = item.on_hand_quantity
            self.fields['new_on_hand'].initial      = item.on_hand_quantity

    def clean(self):
        cleaned = super().clean()
        reason_code = cleaned.get('reason_code', '')
        note        = cleaned.get('note', '').strip()
        if reason_code == 'other' and not note:
            self.add_error(
                'note',
                'Please describe the reason in the Notes field when selecting "Other".',
            )
        if not reason_code:
            self.add_error('reason_code', 'Please select a reason for the adjustment.')
        return cleaned


class WastageForm(forms.Form):
    """
    Wastage recording form — deducts a positive quantity from available stock.

    record_wastage() rejects quantities > (on_hand - reserved), so the form
    validates against the item's current available quantity to give the user
    a clear error before the service is called.
    """

    quantity = forms.DecimalField(
        label='Wastage Quantity',
        min_value=0,
        decimal_places=3,
        max_digits=14,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'step': '0.001',
            'min': '0.001',
            'autofocus': True,
        }),
        help_text='How much was wasted, in the item\'s base unit. Must be greater than 0.',
    )

    reason_code = forms.ChoiceField(
        label='Reason',
        choices=WASTAGE_REASON_CHOICES,
        widget=forms.Select(attrs={'class': 'form-control'}),
        required=True,
    )

    note = forms.CharField(
        label='Notes',
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'Additional context (required if reason is "Other").',
        }),
        max_length=500,
    )

    def __init__(self, *args, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._item = item

    def clean_quantity(self):
        from decimal import Decimal
        value = self.cleaned_data.get('quantity')
        if value is None:
            return value
        if value <= Decimal('0'):
            raise forms.ValidationError('Wastage quantity must be greater than zero.')
        # Early validation against available stock so the user sees a clear
        # message without waiting for the service call.
        if self._item is not None:
            available = self._item.on_hand_quantity - self._item.reserved_quantity
            if value > available:
                raise forms.ValidationError(
                    f'Cannot waste {value} {self._item.base_unit}: '
                    f'only {available} {self._item.base_unit} is available '
                    f'(not reserved). The service will also enforce this.'
                )
        return value

    def clean(self):
        cleaned = super().clean()
        reason_code = cleaned.get('reason_code', '')
        note        = cleaned.get('note', '').strip()
        if reason_code == 'other' and not note:
            self.add_error(
                'note',
                'Please describe the reason in the Notes field when selecting "Other".',
            )
        if not reason_code:
            self.add_error('reason_code', 'Please select a reason.')
        return cleaned


# ── Phase 2B-C: Packaging creation form ──────────────────────────────────────

class PackagingItemForm(forms.Form):
    """
    Create a new InventoryItem whose item_type is always 'packaging'.

    item_type is NOT exposed to the user — it is forced to 'packaging' in the
    view. Accepting a user-submitted item_type would allow creating ingredients
    through the packaging endpoint, which must not be possible.

    Mirrors InventoryItemForm but is a plain Form (not ModelForm) so we can
    control which fields are exposed and enforce the type server-side.
    """

    name = forms.CharField(
        label='Item Name',
        max_length=120,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. Medium Cup, Lid, Straw, Takeout Box',
            'autofocus': True,
        }),
        help_text='Unique name. Case-insensitive — "Cup" and "cup" are treated as the same item.',
    )

    base_unit = forms.ChoiceField(
        label='Base Unit',
        choices=InventoryItem.BASE_UNIT_CHOICES,
        initial=InventoryItem.BASE_UNIT_PCS,
        widget=forms.Select(attrs={'class': 'form-control'}),
        help_text=(
            'The unit for all stock quantities. '
            'Once stock, movement history, or dependent recipe, packaging, '
            'conversion, purchase, or reservation records exist, this cannot '
            'be changed. '
            'Packaging materials are typically counted in pcs.'
        ),
    )

    on_hand_quantity = forms.DecimalField(
        label='Initial On-Hand Quantity',
        min_value=0,
        decimal_places=3,
        max_digits=14,
        initial=0,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'placeholder': '0.000',
            'step': '0.001',
            'min': '0',
        }),
        help_text='Starting stock. Enter 0 to begin tracking without initial stock.',
    )

    low_stock_threshold = forms.DecimalField(
        label='Low-Stock Alert Threshold',
        min_value=0,
        decimal_places=3,
        max_digits=14,
        initial=0,
        required=False,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'placeholder': '0.000',
            'step': '0.001',
            'min': '0',
        }),
        help_text='You will see a low-stock alert when available quantity falls at or below this value.',
    )

    description = forms.CharField(
        label='Description',
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'Optional notes about this packaging material.',
        }),
        max_length=500,
    )

    def clean(self):
        """Reject a POST that tries to dictate a non-packaging item_type."""
        cleaned_data = super().clean()
        submitted_type = (self.data.get('item_type') or '').strip()
        if submitted_type and submitted_type != InventoryItem.ITEM_TYPE_PACKAGING:
            raise forms.ValidationError(
                'This form only creates packaging items. '
                'Use Ingredients Inventory to add ingredients.'
            )
        return cleaned_data

    def clean_on_hand_quantity(self):
        from decimal import Decimal
        value = self.cleaned_data.get('on_hand_quantity')
        if value is not None and value < Decimal('0'):
            raise forms.ValidationError('On-hand quantity cannot be negative.')
        return value

    def clean_low_stock_threshold(self):
        from decimal import Decimal
        value = self.cleaned_data.get('low_stock_threshold')
        if value is None:
            return Decimal('0')
        if value < Decimal('0'):
            raise forms.ValidationError('Low-stock threshold cannot be negative.')
        return value


class PackagingEditForm(forms.Form):
    """Edit a packaging item's Active/Inactive status only."""

    is_active = forms.BooleanField(
        label='Active',
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
        help_text='Inactive items are hidden from packaging selection screens.',
    )

    def __init__(self, *args, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        if item is not None and not self.is_bound:
            self.initial['is_active'] = item.is_active


# ── Phase 3-3: Purchase management forms ──────────────────────────────────────

import uuid as _uuid_module


class PurchaseHeaderForm(forms.Form):
    """
    Header-level fields for a new stock purchase.
    """

    purchase_date = forms.DateField(
        label='Purchase Date',
        widget=forms.DateInput(attrs={
            'class': 'form-control',
            'type': 'date',
        }),
        help_text='The date the stock was actually received.',
    )

    notes = forms.CharField(
        label='Notes',
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 2,
            'placeholder': 'Optional — supplier name, invoice number, delivery notes…',
        }),
        max_length=1000,
    )

    # Hidden UUID — carries the idempotency key across POST re-renders so
    # that a validation-failure re-render preserves the original key.
    idempotency_key = forms.CharField(
        widget=forms.HiddenInput(),
        required=True,
        max_length=36,   # UUID4 canonical string length
    )

    def clean_idempotency_key(self):
        value = self.cleaned_data.get('idempotency_key', '').strip()
        try:
            _uuid_module.UUID(value, version=4)
        except (ValueError, AttributeError):
            raise forms.ValidationError('Invalid idempotency key. Please reload the form.')
        return value


class PurchaseLineForm(forms.Form):
    """
    One purchase line: an inventory item, the purchase unit to use,
    and the quantity received.

    Security: conversion_factor is NOT accepted from the user. The view
    resolves it server-side from the UnitConversion record identified by
    (inventory_item_id, purchase_unit_id). A user-submitted factor would
    allow stock inflation.

    purchase_unit_id: the PK of the UnitConversion row, which carries both
    the purchase_unit name and the conversion_factor to use.
    """

    inventory_item_id = forms.IntegerField(
        label='Inventory Item',
        widget=forms.Select(attrs={'class': 'form-control'}),
        min_value=1,
    )

    purchase_unit_id = forms.IntegerField(
        label='Purchase Unit',
        widget=forms.Select(attrs={'class': 'form-control'}),
        help_text='Select the purchase unit. The conversion factor is looked up automatically.',
        min_value=1,
    )

    purchase_quantity = forms.DecimalField(
        label='Quantity',
        min_value=0,
        decimal_places=3,
        max_digits=14,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'step': '0.001',
            'min': '0.001',
            'placeholder': '0.000',
        }),
        help_text='Quantity in the selected purchase unit. Must be greater than zero.',
    )

    note = forms.CharField(
        label='Line Note',
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Optional note for this line',
            'maxlength': '200',
        }),
        max_length=200,
    )

    def clean_purchase_quantity(self):
        from decimal import Decimal
        value = self.cleaned_data.get('purchase_quantity')
        if value is not None and value <= Decimal('0'):
            raise forms.ValidationError('Quantity must be greater than zero.')
        return value

    def resolve_conversion(self):
        """
        Look up the UnitConversion row for this line.

        Returns the UnitConversion instance or raises ValidationError if
        the conversion does not exist, belongs to a different item, or is
        inactive. This is the only place the conversion_factor is sourced —
        never from user-submitted data.

        Both item_id and uc_id are validated as positive integers by the form
        fields before this method is called, so we do not need to guard
        against non-integer inputs here.
        """
        from apps.inventory.models import UnitConversion
        item_id = self.cleaned_data.get('inventory_item_id')
        uc_id   = self.cleaned_data.get('purchase_unit_id')
        if not item_id or not uc_id:
            return None
        try:
            uc = UnitConversion.objects.select_related('inventory_item').get(
                pk=uc_id,
                inventory_item_id=item_id,  # ensures uc belongs to the stated item
                is_active=True,
            )
        except UnitConversion.DoesNotExist:
            raise forms.ValidationError(
                'The selected purchase unit is not valid for this item, '
                'or it has been deactivated.'
            )
        return uc


# ══════════════════════════════════════════════════════════════════════════════
# Phase 4B-5 — Recipe and Packaging Configuration Forms
# ══════════════════════════════════════════════════════════════════════════════

from decimal import Decimal as _Decimal

from django.core.exceptions import ValidationError as _ValidationError
from django.forms import inlineformset_factory as _inlineformset_factory

from .recipe_sizes import (
    available_recipe_sizes as _available_recipe_sizes,
    is_beverage_product as _is_beverage_product,
    recipe_size_error as _recipe_size_error,
)

from .packaging_configuration import (
    fully_configured_products as _fully_configured_products,
    is_fully_configured as _is_fully_configured,
)

from .models import (
    InventoryItem as _InventoryItem,
    PackagingProfile as _PackagingProfile,
    Recipe as _Recipe,
    RecipeItem as _RecipeItem,
    PackagingProfileItem as _PackagingProfileItem,
    ProductPackagingRule as _ProductPackagingRule,
    UnitConversion as _UnitConversion,
)


# ── Duplicate-recipe protection ───────────────────────────────────────────────
#
# A recipe covers one (product, size, order-type scope) configuration.  Any
# recipe that is not retired already owns that configuration: a draft is being
# prepared, a pending one is waiting for approval, and an approved one is live.
# Creating a second recipe for the same configuration would leave staff with
# two competing headers for one configuration, so it is refused and staff are
# directed to the New Revision flow instead.  Revisions deliberately add rows
# for the same configuration (revision 2, 3, ...), so this rule applies only to
# new recipes, never to the revision service.

_ACTIVE_RECIPE_STATUSES = (
    _Recipe.STATUS_DRAFT,
    _Recipe.STATUS_PENDING,
    _Recipe.STATUS_APPROVED,
)

def conflicting_recipe(product, size, exclude_pk=None):
    """Return an existing recipe that already owns this (product, size).

    Only non-retired recipes count.  Returns ``None`` when the configuration
    is free.
    """
    if product is None or not size:
        return None
    qs = _Recipe.objects.filter(
        product=product,
        size=size,
        status__in=_ACTIVE_RECIPE_STATUSES,
    ).select_related('product')
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by('-revision').first()


def existing_recipe_configurations(products=None):
    """Map product pk (str) -> [{size, revision, status}] for live recipes.

    The recipe form renders this as JSON so the searchable Product dropdown can
    mark products that already own the selected size.
    """
    qs = _Recipe.objects.filter(status__in=_ACTIVE_RECIPE_STATUSES)
    if products is not None:
        qs = qs.filter(product__in=products)
    configs = {}
    for product_id, size, revision, status in qs.values_list(
        'product_id', 'size', 'revision', 'status',
    ):
        configs.setdefault(str(product_id), []).append({
            'size': size,
            'revision': revision,
            'status': status,
        })
    return configs


def existing_packaging_configurations(products=None, exclude_rule_pk=None,
                                      exclude_submission_target_pk=None,
                                      exclude_submission_pk=None):
    """Map product pk (str) -> {(size, order_type): 'has_rule' | 'pending'}.

    Only the two states that block a new rule are collected: an active
    ProductPackagingRule and a pending PackagingRuleSubmission.  A pending
    proposal wins only when no active rule covers the same combination yet.

    ``exclude_rule_pk`` drops one active rule and ``exclude_submission_target_pk``
    drops pending proposals that change that same rule, so the Edit form does
    not mark its own configuration as a duplicate.  ``exclude_submission_pk``
    drops one pending proposal, so the Edit & Approve page does not count the
    proposal it is reviewing.
    """
    from .models import PackagingRuleSubmission as _Submission
    from .models import ProductPackagingRule as _Rule

    configs = {}

    rules = _Rule.objects.all()
    submissions = _Submission.objects.filter(
        status=_Submission.STATUS_PENDING,
    )
    if products is not None:
        rules = rules.filter(product__in=products)
        submissions = submissions.filter(product__in=products)
    if exclude_rule_pk is not None:
        rules = rules.exclude(pk=exclude_rule_pk)
    if exclude_submission_target_pk is not None:
        submissions = submissions.exclude(target_rule_id=exclude_submission_target_pk)
    if exclude_submission_pk is not None:
        submissions = submissions.exclude(pk=exclude_submission_pk)

    for product_id, size, order_type in rules.values_list(
        'product_id', 'size', 'order_type',
    ):
        configs.setdefault(str(product_id), {})[(size, order_type)] = 'has_rule'
    for product_id, size, order_type in submissions.values_list(
        'product_id', 'size', 'order_type',
    ):
        combos = configs.setdefault(str(product_id), {})
        if combos.get((size, order_type)) != 'has_rule':
            combos[(size, order_type)] = 'pending'
    return configs


def packaging_options_status(configs):
    """Product-wide label for one product's configuration map.

    Returns 'Has Rules', 'Pending', 'Has Rules · Pending' or 'No Rules'.
    """
    has_rule = 'has_rule' in configs.values()
    pending = 'pending' in configs.values()
    if has_rule and pending:
        return 'Has Rules · Pending'
    if has_rule:
        return 'Has Rules'
    if pending:
        return 'Pending'
    return 'No Rules'


def packaging_combination_status_label(status):
    """Short label for one (product, size, order type) combination."""
    if status == 'has_rule':
        return 'Has Rule'
    if status == 'pending':
        return 'Pending'
    return 'No Rule'


# Product-wide label for a product that needs no further rule.
FULLY_CONFIGURED_LABEL = 'Fully Configured'


def fully_configured_message(product):
    """Explain why a fully configured product cannot receive a new rule."""
    return (
        f'{product.name!r} already has an active packaging rule for every '
        'size and order type. No new rule can be added; edit an existing rule '
        'instead.'
    )


def duplicate_recipe_message(recipe):
    """Clear validation message pointing at the New Revision workflow."""
    size = dict(_Recipe.SIZE_CHOICES).get(recipe.size, recipe.size)
    return (
        f'A recipe already exists for {recipe.product.name} — {size} '
        f'(revision {recipe.revision}, '
        f'{recipe.get_status_display()}). Use New Revision on the existing '
        'recipe to change it instead of creating another recipe.'
    )


def _recipe_size_price_display(product, size):
    """Price text for one size in the Product field, never ``₱None``.

    Beverages follow their existing per-size prices (Small/Medium/Large).
    Every other product keeps its base listing price, as before.
    """
    if _is_beverage_product(product):
        price = product.get_price_for_size(size)
        return 'No price set' if price is None else f'₱{price}'
    return product.listing_price_display


class PackagingRuleProductSelect(forms.Select):
    """Product <select> for the packaging rule form.

    Upgraded by static/js/searchable-select.js.  Each option carries the
    product name (the searched text) and a product-wide configuration status
    so the Cashier can see which products already have rules or a proposal
    waiting for approval.

    A product whose every valid size and order type already have an active
    rule is labelled "Fully Configured" and rendered with ``disabled``, so it
    cannot be picked with the mouse or the keyboard.  The script skips a
    disabled option, and the form refuses such a product server-side too.
    """

    product_map = {}
    status_labels = {}
    disabled_product_pks = frozenset()

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        if value not in (None, ''):
            pk = str(value)
            product = self.product_map.get(pk)
            if product is not None:
                option['attrs']['data-name'] = product.name
            status = self.status_labels.get(pk)
            if status:
                option['attrs']['data-status'] = status
                option['label'] = f'{option["label"]} — {status}'
            if pk in self.disabled_product_pks:
                option['attrs']['disabled'] = True
                option['attrs']['data-fully-configured'] = 'true'
        return option


class ProductSearchSelect(forms.Select):
    """Product <select> upgraded by static/js/searchable-select.js.

    Each option carries the product name and its staff-facing price, so the
    searchable dropdown can show price information without parsing the
    option label, and the native (no-JS) list still has useful text.

    Every product carries a product-wide status so the native list (and a
    client without JavaScript) shows the same information the script does:

      - "Available"            no size is occupied;
      - "Partially configured" some sizes are occupied, but at least one is free;
      - "Already has recipe"   every size is occupied.

    Only a fully configured product is disabled.  The status does not depend
    on the current Size selection.
    """

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        product = getattr(value, 'instance', None)
        if product is not None:
            pk = str(product.pk)
            option['attrs']['data-name'] = product.name
            option['attrs']['data-price'] = product.listing_price_display
            status = getattr(self, 'product_statuses', {}).get(pk)
            if status:
                option['attrs']['data-status'] = status
                option['label'] = f'{option["label"]} — {status}'
            if pk in getattr(self, 'disabled_product_pks', ()):
                option['attrs']['disabled'] = True
        return option


class RecipeForm(forms.ModelForm):
    """Create or edit a draft Recipe header (no items)."""

    class Meta:
        model = _Recipe
        # Revision is assigned by the server; it is not an editable field, so
        # a submitted value can never override the calculated number.
        fields = ['product', 'size']
        widgets = {
            'product': ProductSearchSelect(attrs={
                'class': 'form-control',
                'data-searchable-select': 'product',
                'data-empty-label': 'No product selected',
            }),
            'size':    forms.Select(attrs={'class': 'form-control'}),
        }
        labels = {
            'product': 'Product',
            'size':    'Size',
        }
        help_texts = {
            'product': (
                'Products that already have a recipe for every size are marked '
                '“Already has recipe”. Use New Revision on the existing recipe '
                'to change it.'
            ),
            'size': 'The product size this recipe covers.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Product selector: only active, ingredient-tracked or legacy products.
        # (Any product may have a recipe prepared before cutover.)
        from apps.menu.models import Product
        product_qs = (
            Product.objects.filter(is_active=True)
            .select_related('category')
            .order_by('name')
        )
        self.fields['product'].queryset = product_qs
        # Native-fallback option text: name plus the same price the listing
        # shows (a beverage without a Small price shows its Medium/Large one).
        self.fields['product'].label_from_instance = (
            lambda product: f'{product.name} — {product.listing_price_display}'
        )
        products = list(product_qs)

        # Products without size variations (Product.has_sizes=False) only ever
        # have one recipe: the canonical Regular size (Recipe.SIZE_NONE) -- for
        # food.  Beverages never use Regular; they offer only the sizes the
        # product itself prices (Small / Medium / Large).  The maps below are
        # rendered as JSON so the template's JS can rebuild the Size control
        # when the product selection changes.
        self._product_size_flags = {str(p.pk): p.has_sizes for p in products}
        self._product_beverage = {
            str(p.pk): _is_beverage_product(p) for p in products
        }
        self._product_sizes = {
            str(p.pk): [
                {
                    'value': value,
                    'label': label,
                    # Price shown for this size in the Product field.  The
                    # listing rules are unchanged: a beverage uses its own
                    # per-size price, and other products keep the base price.
                    'price': _recipe_size_price_display(p, value),
                }
                for value, label in _available_recipe_sizes(p)
            ]
            for p in products
        }
        if self.size_is_fixed:
            # No size choice to make: default to Regular and stop requiring it.
            self.fields['size'].required = False
            self.fields['size'].initial = _Recipe.SIZE_NONE
            if not self.is_bound:
                self.initial.setdefault('size', _Recipe.SIZE_NONE)

        # Existing configurations drive both the disabled options and the
        # script that keeps them current as size/order type change.  Editing an
        # existing recipe (including a pending revision) is never blocked: its
        # own configuration and its predecessor are expected to exist.
        self._existing_configs = existing_recipe_configurations(product_qs)
        self._guard_enabled = not (self.instance and self.instance.pk)
        # Capture the stored identity before a bound form can mutate the
        # instance, so the revision display can tell whether the configuration
        # changed on the Edit form.
        self._initial_config = None
        self._initial_revision = None
        if self.instance and self.instance.pk:
            self._initial_config = {
                'product': str(self.instance.product_id),
                'size': self.instance.size,
            }
            self._initial_revision = self.instance.revision
        product_statuses, disabled_product_pks = self._product_status_map()
        self.fields['product'].widget.product_statuses = product_statuses
        self.fields['product'].widget.disabled_product_pks = (
            disabled_product_pks if self._guard_enabled else ()
        )

    # ── Size-control helpers (used by the template and its JS) ────────────────

    def _selected_product_pk(self):
        """The currently selected product's pk as a string, or None."""
        if self.is_bound:
            raw = self.data.get(self.add_prefix('product'))
        else:
            raw = self.initial.get('product')
            if not raw:
                raw = getattr(self.instance, 'product_id', None)
        if raw in (None, ''):
            return None
        return str(getattr(raw, 'pk', raw))

    @property
    def product_has_sizes(self):
        """True/False for the selected product; None when none is selected."""
        pk = self._selected_product_pk()
        if pk is None:
            return None
        return self._product_size_flags.get(pk)

    @property
    def size_is_fixed(self):
        """True when the size is pinned to Regular.

        Only food products without size variations are pinned. A beverage is
        never pinned to Regular: it uses its priced Small/Medium/Large sizes.
        """
        pk = self._selected_product_pk()
        if pk is None:
            return False
        return (
            self._product_size_flags.get(pk) is False
            and not self._product_beverage.get(pk, False)
        )

    @property
    def product_size_flags(self):
        """JSON-serialisable {product pk (str): has_sizes} map for the JS."""
        return dict(self._product_size_flags)

    @property
    def size_options(self):
        """{product pk (str): {'beverage': bool, 'sizes': [...]}} for the JS.

        The template renders this as JSON; the script rebuilds the Size
        dropdown from it so only the sizes the selected product actually
        sells (and prices) are shown.
        """
        return {
            pk: {
                'beverage': self._product_beverage[pk],
                'sizes': self._product_sizes[pk],
            }
            for pk in self._product_size_flags
        }

    def _sizes_for_product(self, pk):
        """The size values the product can offer, in display order."""
        return [entry['value'] for entry in self._product_sizes.get(pk, [])]

    def _configuration_conflicts(self, pk, size):
        """True when a live recipe owns this (product, size)."""
        if not size:
            return False
        return any(
            entry['size'] == size
            for entry in self._existing_configs.get(pk, ())
        )

    def _occupied_configuration_count(self, pk):
        """Count occupied Product + valid Size combinations."""
        return sum(
            1
            for size in self._sizes_for_product(pk)
            if self._configuration_conflicts(pk, size)
        )

    def _product_status_map(self):
        """Return ({pk: status label}, fully-configured pks) for the dropdown.

        Labels are product-wide, so they do not change with the current Size
        selection:

          - Available            no size is occupied;
          - Partially configured some sizes are occupied, but at least one is free;
          - Already has recipe   every size is occupied.

        Only a fully-configured product is disabled.  Retired recipes are not
        in ``_existing_configs`` and cannot occupy a configuration.
        """
        statuses = {}
        disabled = set()
        for pk in self._product_size_flags:
            total = len(self._sizes_for_product(pk))
            occupied = self._occupied_configuration_count(pk)
            if occupied == 0:
                status = 'Available'
            elif total and occupied >= total:
                status = 'Already has recipe'
                disabled.add(pk)
            else:
                status = 'Partially configured'
            statuses[pk] = status
        return statuses, disabled

    @property
    def existing_recipe_configs(self):
        """JSON-serialisable {product pk: [configuration, ...]} for the script."""
        return self._existing_configs

    @property
    def duplicate_guard_data(self):
        """JSON for the live dropdown guard (static/js/recipe-form.js).

        ``sizes`` mirrors the Size control's options per product: when no size
        has been chosen yet (the initial state of the Add form), the script can
        still resolve a product whose only possible size already has a recipe,
        exactly like ``_initial_disabled_product_pks`` does server-side.
        """
        return {
            'enabled': self._guard_enabled,
            'configs': self._existing_configs,
            'sizes': {
                pk: [entry['value'] for entry in entries]
                for pk, entries in self._product_sizes.items()
            },
            'sizeLabels': dict(_Recipe.SIZE_CHOICES),
            'statusLabel': 'Already has recipe',
            'partialLabel': 'Partially configured',
            'availableLabel': 'Available',
            # Retired recipes must never block a replacement.  The server
            # already filters them out, but the script checks the status of
            # every configuration it is given so a stale payload cannot mark
            # a retired configuration as taken.
            'activeStatuses': list(_ACTIVE_RECIPE_STATUSES),
        }

    @property
    def revision_data(self):
        """JSON for the automatic revision-number display.

        ``numbers`` maps product pk -> size -> next revision, using the
        highest revision across *all* statuses (draft, pending, approved,
        retired).  Retired rows therefore still move the sequence forward and
        a number is never reused.
        """
        numbers = {}
        rows = (
            _Recipe.objects
            .filter(product_id__in=list(self._product_size_flags))
            .values('product_id', 'size')
            .annotate(latest=Max('revision'))
            .order_by()
        )
        for row in rows:
            product_numbers = numbers.setdefault(str(row['product_id']), {})
            product_numbers[row['size']] = row['latest'] + 1

        editing = bool(self.instance and self.instance.pk)
        return {
            'mode': 'edit' if editing else 'create',
            'revision': self._initial_revision,
            'initial': self._initial_config,
            'numbers': numbers,
            'sizes': {
                pk: [entry['value'] for entry in entries]
                for pk, entries in self._product_sizes.items()
            },
        }

    def save(self, commit=True):
        """Save with a server-assigned revision number.

        A new recipe always starts at the configuration's next number.  An
        existing draft keeps its number unless its Product or Size changed, in
        which case it now represents another configuration and gets that
        configuration's next number.  The views acquire the Product row lock
        before calling this so concurrent saves serialise; the DB unique
        constraint is the final backstop.
        """
        from .services import next_recipe_revision

        instance = super().save(commit=False)
        config = (instance.product_id, instance.size)
        if not self._initial_config:
            instance.revision = next_recipe_revision(*config)
        else:
            initial = (
                self._initial_config['product'],
                self._initial_config['size'],
            )
            if (str(config[0]), config[1]) != initial:
                instance.revision = next_recipe_revision(*config)
        if commit:
            instance.save()
        return instance

    def clean(self):
        cleaned = super().clean()
        product = cleaned.get('product')
        size    = cleaned.get('size')

        if product is not None and _is_beverage_product(product):
            # Beverages: never Regular/Hot, never an unpriced or disabled
            # size, never a size the selected product does not sell.
            if size:
                size_error = _recipe_size_error(product, size)
                if size_error:
                    self.add_error('size', size_error)
                    cleaned['size'] = None
                    size = None
        elif product is not None and not product.has_sizes:
            # Products without size variations must always resolve to the
            # canonical Regular size, whatever the POST contained (a stale
            # value left in a hidden select, or a hand-crafted request).
            size = _Recipe.SIZE_NONE
            cleaned['size'] = size
        elif product is not None and not size:
            self.add_error('size', 'Select a size for this product.')

        if self._guard_enabled and product is not None and size:
            # One recipe per live Product + Size.  Drafts, recipes waiting for
            # approval and approved recipes all own their configuration, so a
            # second header cannot be created even without JavaScript or by
            # crafting the POST directly.  Revisions use their own service and
            # are not affected.
            existing = conflicting_recipe(product, size)
            if existing is not None:
                self.add_error('product', duplicate_recipe_message(existing))
                return cleaned

        return cleaned


class RecipeApprovalForm(forms.Form):
    """Collect the approval note before approving a Recipe."""

    approval_note = forms.CharField(
        label='Approval Note',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'How and when did the client confirm this recipe? (required)',
            'autofocus': True,
        }),
        help_text=(
            'Record how and when the client confirmed this recipe is correct. '
            'This note is immutable once the recipe is approved.'
        ),
    )

    def clean_approval_note(self):
        note = self.cleaned_data.get('approval_note', '').strip()
        if not note:
            raise forms.ValidationError('An approval note is required.')
        return note


class IngredientSearchSelect(forms.Select):
    """Ingredient <select> upgraded by static/js/searchable-select.js.

    Each option carries only the ingredient's name as its search text and
    label. The base unit is shown in the row's UNIT column, not repeated in
    the dropdown.
    """

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        item = getattr(value, 'instance', None)
        if item is not None:
            option['attrs']['data-name'] = item.name
        return option


class RecipeItemForm(forms.ModelForm):
    """Add or edit a single RecipeItem line on a draft Recipe."""

    class Meta:
        model = _RecipeItem
        fields = ['inventory_item', 'quantity']
        widgets = {
            'inventory_item': IngredientSearchSelect(attrs={
                'class': 'form-control',
                'data-searchable-select': 'ingredient',
                'data-noun': 'ingredients',
                'data-empty-label': 'No ingredient selected',
                'data-placeholder': 'Search ingredients…',
            }),
            'quantity':       forms.NumberInput(attrs={
                'class': 'form-control quantity-stepper-input',
                # 'any' lets the browser accept any decimal (e.g. 12.50, 0.25,
                # 100.125) without triggering a step-mismatch validation error.
                # Custom +/- buttons in _recipe_items.html increment by 1
                # while preserving whatever decimal part is already typed.
                # The server-side clean_quantity enforces qty > 0.
                'step': 'any',
                'min': '0',
                'placeholder': '0',
                'data-qty-stepper': 'true',
            }),
        }
        labels = {
            'inventory_item': 'Ingredient',
            'quantity':       'Quantity (per unit, in base unit)',
        }
        help_texts = {
            'inventory_item': 'Only active ingredients are shown.',
            'quantity':       'How much of this ingredient is consumed per one product unit.',
        }

    def __init__(self, *args, recipe=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._recipe = recipe
        # Only show active ingredient-type items.  When editing an existing
        # line, keep its current ingredient selectable even if it has since
        # been deactivated, so opening the edit form cannot silently swap the
        # ingredient for the first active option.
        item_qs = _InventoryItem.objects.filter(
            item_type=_InventoryItem.ITEM_TYPE_INGREDIENT, is_active=True,
        )
        if self.instance and self.instance.pk and self.instance.inventory_item_id:
            item_qs = _InventoryItem.objects.filter(
                Q(item_type=_InventoryItem.ITEM_TYPE_INGREDIENT, is_active=True)
                | Q(pk=self.instance.inventory_item_id)
            )
        self.fields['inventory_item'].queryset = item_qs.order_by('name')
        # The dropdown shows the ingredient name only; its base unit appears
        # in the row's UNIT column.
        self.fields['inventory_item'].label_from_instance = (
            lambda item: item.name
        )
        # Reset the quantity field's initial to None so that BoundField.initial
        # returns None (not the model default Decimal('0.000')) when no form-
        # level initial is set.  This matters for has_changed(): an empty POST
        # value '' makes DecimalField.has_changed(None, '') → False, which
        # allows empty_permitted=True to suppress required-field validation on
        # a blank extra row.  Without this, has_changed(Decimal('0.000'), '')
        # → True, so validation fires on every blank row and blocks submission.
        # This applies to both bound (POST) and unbound (GET) forms; the
        # block below then overwrites self.initial['quantity'] for display on
        # unbound forms, but the field-level initial stays None.
        self.fields['quantity'].initial = None
        # A new row shows placeholder "0" (from the widget's placeholder
        # attribute) instead of the model default "0.000".  The initial value
        # is intentionally left empty ('') so that an unfilled extra row
        # posts quantity='' which makes has_changed()=False.  Django then
        # honours empty_permitted=True and skips the row entirely, so a blank
        # extra row never triggers required-field errors on submit.
        # Copied rows (revision form) show compact decimals — "12.5" instead
        # of "12.500" — so the stepper's decimal-preservation logic works
        # correctly and the display is not cluttered. The stored value and
        # server-side validation are unaffected.
        if not self.is_bound and not getattr(self.instance, 'pk', None):
            quantity = self.initial.get('quantity')
            if quantity is None or quantity == 0:
                # Empty string renders as a blank input (placeholder="0" is
                # shown by the browser).  On POST the blank value makes
                # has_changed()=False so empty_permitted suppresses validation.
                self.initial['quantity'] = ''
            else:
                # Strip trailing zeros: Decimal('12.500').normalize() →
                # Decimal('12.5'); format(..., 'f') avoids scientific notation
                # for whole numbers (Decimal('40.000').normalize() → '4E+1'
                # without 'f').
                try:
                    self.initial['quantity'] = format(
                        _Decimal(str(quantity)).normalize(), 'f'
                    )
                except Exception:
                    pass  # leave as-is if the value cannot be parsed

    def has_changed(self):
        """Return False when both the ingredient and quantity are blank/zero.

        Django calls this on extra forms to decide whether empty_permitted
        should suppress required-field validation.  The default implementation
        delegates to each field's own has_changed(), but DecimalField treats
        '0' as a real value (Decimal('0') != None → has_changed=True), so a
        blank row with quantity='0' would fire required validation on the
        empty inventory_item and block submission.

        Our rule: a row is considered unchanged (i.e. the user left it blank)
        when BOTH of the following are true:
          1. No ingredient was selected (inventory_item is empty).
          2. The quantity is either empty or numerically zero.

        For every other combination — positive quantity with no ingredient,
        any ingredient selected, or non-numeric input — fall through to
        super().has_changed() so Django's normal validation runs.
        """
        if not self.is_bound:
            return super().has_changed()

        raw_item = self.data.get(self.add_prefix('inventory_item'), '')
        raw_qty  = self.data.get(self.add_prefix('quantity'), '')

        # Condition 1: no ingredient selected.
        if raw_item not in (None, ''):
            return super().has_changed()

        # Condition 2: quantity is empty or numerically zero.
        if raw_qty in (None, ''):
            return False
        try:
            if _Decimal(str(raw_qty)) == _Decimal('0'):
                return False
        except Exception:
            # Non-numeric value (e.g. 'abc'): treat as changed so validation
            # can surface a proper field error.
            pass

        return super().has_changed()

    def clean_quantity(self):
        qty = self.cleaned_data.get('quantity')
        if qty is not None and qty <= _Decimal('0'):
            raise forms.ValidationError('Quantity must be greater than zero.')
        return qty

    def clean(self):
        cleaned = super().clean()
        inv_item = cleaned.get('inventory_item')
        if inv_item and inv_item.item_type != _InventoryItem.ITEM_TYPE_INGREDIENT:
            raise forms.ValidationError(
                f'"{inv_item.name}" is a packaging item, not an ingredient. '
                'Only ingredient-type items may appear in a recipe.'
            )
        # Duplicate ingredient check.
        if self._recipe and inv_item:
            qs = _RecipeItem.objects.filter(recipe=self._recipe, inventory_item=inv_item)
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError(
                    f'"{inv_item.name}" already has a line in this recipe. '
                    'Edit the existing line to change the quantity.'
                )
        return cleaned


class PackagingProfileForm(forms.ModelForm):
    """Create or edit a PackagingProfile header (no items).

    Revision is assigned by the server from the profile name; it is not a
    form field, so the browser never displays or submits it and a submitted
    value can never override the calculated number.
    """

    class Meta:
        model = _PackagingProfile
        fields = ['name']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Medium Takeout Cup Set',
                'autofocus': True,
            }),
        }
        labels = {
            'name': 'Profile Name',
        }
        help_texts = {
            'name': 'Human-readable name for this packaging combination. Case-insensitive for the approved-unique check.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Capture the stored identity before a bound form can mutate the
        # instance, so save() and the revision display can tell whether the
        # name changed on the Edit form.
        self._initial_name = None
        self._initial_revision = None
        if self.instance and self.instance.pk:
            self._initial_name = self.instance.name
            self._initial_revision = self.instance.revision

    def save(self, commit=True):
        """Save with a server-assigned revision number.

        A new profile starts at the next number for its name. An existing
        editable profile keeps its number unless its name changed, in which
        case it gets the next number for the new name. The views acquire the profile row
        locks before calling this so concurrent saves serialise; the DB
        unique constraint is the final backstop.
        """
        from .services import next_packaging_profile_revision

        instance = super().save(commit=False)
        name = (instance.name or '').strip()
        if self._initial_name is None:
            instance.revision = next_packaging_profile_revision(name)
        elif name.casefold() != self._initial_name.strip().casefold():
            instance.revision = next_packaging_profile_revision(
                name, exclude_pk=instance.pk,
            )
        else:
            instance.revision = self._initial_revision
        if commit:
            instance.save()
        return instance


class PackagingItemSearchSelect(IngredientSearchSelect):
    """Packaging inventory item <select> upgraded by searchable-select.js."""


class PackagingProfileItemForm(forms.ModelForm):
    """Add or edit a single PackagingProfileItem line on an editable profile.

    Used in two places:
      • the single-row "Add Packaging Item" form on the profile detail page;
      • each row of the multi-component formset on the create/edit pages.
    """

    class Meta:
        model = _PackagingProfileItem
        fields = ['inventory_item', 'quantity']
        widgets = {
            'inventory_item': PackagingItemSearchSelect(attrs={
                'class': 'form-control',
                'data-searchable-select': 'packaging-item',
                'data-noun': 'packaging items',
                'data-empty-label': 'No packaging item selected',
                'data-placeholder': 'Search packaging items…',
            }),
            'quantity':       forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.001',
                'min': '0.001',
                'placeholder': '0.000',
                'inputmode': 'decimal',
            }),
        }
        labels = {
            'inventory_item': 'Packaging Inventory Item',
            'quantity':       'Quantity per Product Unit',
        }
        help_texts = {
            'inventory_item': 'Only active packaging inventory items are listed.',
            'quantity': (
                'How many of this packaging item one product unit uses. '
                'An order for 3 units uses 3 times this quantity.'
            ),
        }

    def __init__(self, *args, profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._profile = profile
        qs = (
            _InventoryItem.objects
            .filter(item_type=_InventoryItem.ITEM_TYPE_PACKAGING, is_active=True)
            .order_by('name')
        )
        # When editing a saved line, keep its current item selectable even if
        # the item was deactivated later. This prevents an edit from silently
        # dropping the existing line.
        if self.instance and self.instance.pk and self.instance.inventory_item_id:
            qs = qs | _InventoryItem.objects.filter(
                pk=self.instance.inventory_item_id,
            )
        self.fields['inventory_item'].queryset = qs.order_by('name')
        # The dropdown shows the packaging item name only; each option also
        # carries data-name from PackagingItemSearchSelect for matching.
        self.fields['inventory_item'].label_from_instance = (
            lambda item: item.name
        )

    def clean_quantity(self):
        qty = self.cleaned_data.get('quantity')
        if qty is not None and qty <= _Decimal('0'):
            raise forms.ValidationError('Quantity must be greater than zero.')
        return qty

    def clean(self):
        cleaned = super().clean()
        inv_item = cleaned.get('inventory_item')
        if inv_item and inv_item.item_type != _InventoryItem.ITEM_TYPE_PACKAGING:
            raise forms.ValidationError(
                f'"{inv_item.name}" is an ingredient, not a packaging item. '
                'Only packaging-type items may appear in a packaging profile.'
            )
        profile = self._profile
        if profile is None and self.instance and self.instance.profile_id:
            profile = self.instance.profile
        if profile is not None and getattr(profile, 'pk', None) and inv_item:
            qs = _PackagingProfileItem.objects.filter(
                profile=profile, inventory_item=inv_item,
            )
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError(
                    f'"{inv_item.name}" already has a line in this profile. '
                    'Edit the existing line to change the quantity.'
                )
        return cleaned


class BasePackagingProfileItemFormSet(forms.BaseInlineFormSet):
    """Validate the component rows of a Packaging Profile as one recipe.

    Rules:
      • at least one component must remain after deletes;
      • one packaging inventory item may appear only once;
      • every retained row needs an item and a positive quantity (the row
        form already enforces both).
    """

    def clean(self):
        # Read the component rows BEFORE calling super().clean(): Django's
        # cross-row uniqueness check deletes the duplicated field from
        # cleaned_data, which would hide the duplicate from our check.
        rows = []
        for form in self.forms:
            cleaned = getattr(form, 'cleaned_data', None)
            if not cleaned or cleaned.get('DELETE'):
                continue
            rows.append((form, cleaned.get('inventory_item')))

        try:
            super().clean()
        except _ValidationError:
            # Django's cross-row message is generic; we add a specific one
            # below. The per-form errors it set are kept.
            pass

        seen = set()
        kept = 0
        for form, inv_item in rows:
            if inv_item is None:
                continue
            if inv_item.pk in seen:
                raise _ValidationError(
                    f'"{inv_item.name}" appears more than once. '
                    'Use one row per packaging item and add the quantities together.'
                )
            seen.add(inv_item.pk)
            if not form.errors:
                kept += 1

        if any(self.errors):
            return

        if kept == 0:
            raise _ValidationError(
                'Add at least one packaging inventory item to this profile.'
            )

    def save(self, commit=True):
        """Save component rows; profile is assigned by the inline formset."""
        return super().save(commit=commit)


PackagingProfileItemFormSet = _inlineformset_factory(
    _PackagingProfile,
    _PackagingProfileItem,
    form=PackagingProfileItemForm,
    formset=BasePackagingProfileItemFormSet,
    fields=['inventory_item', 'quantity'],
    extra=1,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class BaseRecipeItemFormSet(forms.BaseInlineFormSet):
    """Validate the ingredient rows posted with a new Recipe.

    The set may be empty: the header-only flow (create the header, then add
    lines on the detail page) is still supported.  When rows are given, no
    ingredient may appear twice.
    """

    def clean(self):
        # Read the rows BEFORE super().clean(): Django deletes a duplicated
        # field from cleaned_data during its own cross-row check.
        rows = []
        for form in self.forms:
            cleaned = getattr(form, 'cleaned_data', None)
            if not cleaned or cleaned.get('DELETE'):
                continue
            rows.append(cleaned.get('inventory_item'))

        try:
            super().clean()
        except _ValidationError:
            pass

        seen = set()
        for inv_item in rows:
            if inv_item is None:
                continue
            if inv_item.pk in seen:
                raise _ValidationError(
                    f'"{inv_item.name}" appears more than once. '
                    'Use one row per ingredient and add the quantities together.'
                )
            seen.add(inv_item.pk)


RecipeItemFormSet = _inlineformset_factory(
    _Recipe,
    _RecipeItem,
    form=RecipeItemForm,
    formset=BaseRecipeItemFormSet,
    fields=['inventory_item', 'quantity'],
    extra=1,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class ProductPackagingRuleForm(forms.Form):
    """Create or update a ProductPackagingRule.

    The visible ``use_packaging_profile`` toggle is a form-only field.  The
    backend models and services keep using ``no_packaging``.  The form maps
    the toggle to that existing field: ON means profile-based
    (``no_packaging=False``), OFF means no packaging (``no_packaging=True``).
    """

    product_id = forms.IntegerField(widget=forms.HiddenInput())

    size = forms.ChoiceField(
        label='Size',
        choices=_ProductPackagingRule.SIZE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-control'}),
    )

    order_type = forms.ChoiceField(
        label='Order Type',
        choices=_ProductPackagingRule.ORDER_TYPE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-control'}),
        help_text=(
            'An order type that already has an active rule or a pending '
            'proposal for the chosen size is disabled.'
        ),
    )

    use_packaging_profile = forms.BooleanField(
        label='Use packaging profile',
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input', 'role': 'switch'}),
        help_text=(
            'Turn on to select an approved packaging profile. Leave off if '
            'this product and order type do not require packaging.'
        ),
    )

    profile_id = forms.IntegerField(
        label='Packaging Profile',
        required=False,
        widget=forms.Select(attrs={'class': 'form-control'}),
        help_text=(
            'Select an approved packaging profile for this product, size, '
            'and order type.'
        ),
    )

    def __init__(self, *args, rule=None, submission=None, **kwargs):
        """``rule`` is the active rule being edited (None when creating).

        It is used to keep the Edit form from flagging its own configuration
        as a duplicate.  On the Edit form the "Fully Configured" guard is off:
        editing an existing rule must keep working for every product.

        ``submission`` is the pending proposal shown on the Edit & Approve
        page.  It is left out of the indicators and of the duplicate checks,
        so the Owner can approve the proposal with its own values.
        """
        super().__init__(*args, **kwargs)

        # Map the existing no_packaging outcome to the visible toggle.
        # Existing rules and proposals pass no_packaging in initial data.
        if 'use_packaging_profile' not in self.initial:
            if 'no_packaging' in self.initial:
                self.initial['use_packaging_profile'] = not self.initial['no_packaging']
            elif rule is not None:
                self.initial['use_packaging_profile'] = not rule.no_packaging
            elif submission is not None:
                self.initial['use_packaging_profile'] = not submission.no_packaging
            else:
                # A new rule starts with packaging off until the user turns it on.
                self.initial['use_packaging_profile'] = False

        # Only show approved profiles in the dropdown.
        approved = (
            _PackagingProfile.objects
            .filter(status=_PackagingProfile.STATUS_APPROVED)
            .order_by('name', '-revision')
        )
        # Build choices manually; empty option first.
        choices = [('', '— Select an approved profile —')]
        for p in approved:
            choices.append((p.pk, f'{p.name} (rev {p.revision})'))
        self.fields['profile_id'].widget = forms.Select(
            attrs={'class': 'form-control'},
            choices=choices,
        )

        # ── Searchable Product dropdown with configuration indicators ─────────
        from apps.menu.models import Product as _MenuProduct

        product_qs = (
            _MenuProduct.objects.filter(is_active=True)
            .select_related('category')
            .order_by('name')
        )
        products = list(product_qs)

        exclude_rule_pk = rule.pk if rule is not None else None
        exclude_submission_pk = submission.pk if submission is not None else None
        self._packaging_configs = existing_packaging_configurations(
            product_qs,
            exclude_rule_pk=exclude_rule_pk,
            exclude_submission_target_pk=exclude_rule_pk,
            exclude_submission_pk=exclude_submission_pk,
        )
        # A product that already has an active rule for every valid size and
        # every order type has nothing left to configure, so a new rule can
        # never cover a combination.  It is disabled on the Add form only; the
        # guard is ignored when an existing rule is being edited.
        self._guard_enabled = rule is None
        if self._guard_enabled:
            self._fully_configured_pks = _fully_configured_products(products)
        else:
            self._fully_configured_pks = set()
        self._product_status_labels = {
            str(p.pk): (
                FULLY_CONFIGURED_LABEL
                if str(p.pk) in self._fully_configured_pks
                else packaging_options_status(
                    self._packaging_configs.get(str(p.pk), {}),
                )
            )
            for p in products
        }
        self._product_map = {str(p.pk): p for p in products}

        # The Add form starts with no product chosen.  Edit, Review and Cashier
        # proposal forms show the product as read-only text, so only the Add
        # form renders this select with an empty first option.
        create_mode = rule is None and submission is None
        product_choices = []
        if create_mode:
            product_choices.append(('', '— Select a product —'))
        product_choices.extend((p.pk, p.name) for p in products)
        widget = PackagingRuleProductSelect(
            attrs={
                'class': 'form-control',
                'data-searchable-select': 'product',
                'data-placeholder': (
                    '— Select a product —' if create_mode
                    else 'Search products by name…'
                ),
                'data-empty-label': (
                    '— Select a product —' if create_mode
                    else 'No product selected'
                ),
            },
            choices=product_choices,
        )
        widget.product_map = self._product_map
        widget.status_labels = self._product_status_labels
        widget.disabled_product_pks = self._fully_configured_pks
        self.fields['product_id'].widget = widget

        if create_mode:
            self.fields['size'].choices = [
                ('', '— Select a size —'),
            ] + list(_ProductPackagingRule.SIZE_CHOICES)
            self.fields['order_type'].choices = [
                ('', '— Select an order type —'),
            ] + list(_ProductPackagingRule.ORDER_TYPE_CHOICES)
            self.initial.setdefault('product_id', '')
            self.initial.setdefault('size', '')
            self.initial.setdefault('order_type', '')

        # ── Sizes each product actually sells, plus the status of every
        # (product, size, order type) combination.  Rendered as JSON so the
        # template's script can rebuild the Size dropdown when the product or
        # order type changes, without a page reload.
        self.size_data = {}
        for p in products:
            pk = str(p.pk)
            combos = self._packaging_configs.get(pk, {})
            self.size_data[pk] = {
                'name': p.name,
                'hasSizes': p.has_sizes,
                'fullyConfigured': pk in self._fully_configured_pks,
                'sizes': [
                    {
                        'value': value,
                        'label': label,
                        'price': _recipe_size_price_display(p, value),
                    }
                    for value, label in _available_recipe_sizes(p)
                ],
                'combos': {
                    f'{size}:{order_type}': status
                    for (size, order_type), status in combos.items()
                },
            }

        # ── Locked identity fields ───────────────────────────────────────────
        # A saved combination is the identity of a rule, so product, size and
        # order type never change once the rule exists.  On the Edit form the
        # active rule is locked; on the Edit & Approve page the Cashier's
        # proposal is locked.  ``disabled`` makes Django clean the field from
        # ``initial`` and ignore the POST data, so a crafted request cannot
        # move the rule to another combination.
        locked = submission if submission is not None else rule
        self.locked_display = None
        if locked is not None:
            locked_values = {
                'product_id': locked.product_id,
                'size':       locked.size,
                'order_type': locked.order_type,
            }
            for field_name, field_value in locked_values.items():
                self.initial[field_name] = field_value
                self.fields[field_name].disabled = True
            self.locked_display = {
                'product': self._product_label(locked.product_id),
                'size': self._choice_label('size', locked.size),
                'order_type': self._choice_label(
                    'order_type', locked.order_type,
                ),
            }

    def _product_label(self, product_id):
        """Show a product name even when the product is no longer active."""
        product = self._product_map.get(str(product_id))
        if product is None:
            from apps.menu.models import Product as _MenuProduct
            product = _MenuProduct.objects.filter(pk=product_id).first()
        return product.name if product is not None else str(product_id)

    def _choice_label(self, field_name, value):
        """Return the human label the dropdown would show for a value."""
        for choice_value, choice_label in self.fields[field_name].choices:
            if str(choice_value) == str(value):
                return choice_label
        return str(value)

    def clean(self):
        cleaned = super().clean()
        use_packaging_profile = cleaned.get('use_packaging_profile', False)
        profile_id = cleaned.get('profile_id')

        # Form-level mapping to the existing backend field.  OFF always means
        # no packaging, even if a hand-crafted POST still sends a profile.  ON
        # means a profile-based rule and requires an approved profile.
        no_packaging = not use_packaging_profile
        cleaned['no_packaging'] = no_packaging
        if not use_packaging_profile:
            cleaned['profile_id'] = None
            profile_id = None
        elif not profile_id:
            self.add_error(
                'profile_id',
                'Select an approved packaging profile for this product, '
                'size, and order type.',
            )

        # A disabled option can be skipped by a hand-crafted request, so the
        # same rule is checked here: a product that already has an active rule
        # for every valid size and order type cannot receive a new rule.
        if self._guard_enabled:
            product = self._product_map.get(str(cleaned.get('product_id')))
            if product is not None and _is_fully_configured(product):
                self.add_error(
                    'product_id',
                    fully_configured_message(product),
                )
                return cleaned

        # The dropdown disables a taken combination, but the rule is enforced
        # here too so a hand-crafted request cannot reach the service.  On the
        # Edit form the rule being changed (and a proposal that targets it) is
        # already excluded from these configurations, so its own combination
        # stays allowed.
        product_pk = str(cleaned.get('product_id'))
        size = cleaned.get('size')
        order_type = cleaned.get('order_type')
        if size and order_type:
            status = self._packaging_configs.get(product_pk, {}).get(
                (size, order_type),
            )
            if status == 'has_rule':
                self.add_error(
                    'order_type',
                    'An active packaging rule already covers this product, '
                    'size and order type. Edit that rule instead of creating '
                    'a new one.',
                )
            elif status == 'pending':
                self.add_error(
                    'order_type',
                    'A proposal for this product, size and order type is '
                    'already waiting for Owner/Admin approval. Wait for the '
                    'review first.',
                )
        return cleaned


# ══════════════════════════════════════════════════════════════════════════════
# Phase 3-3B — Purchase unit (UnitConversion) management form
# ══════════════════════════════════════════════════════════════════════════════


def _readable_base_unit(item):
    """Return only the readable base-unit name, without its abbreviation."""
    return item.get_base_unit_display().split(' (', 1)[0].strip()


class PurchaseItemSelect(forms.Select):
    """Inventory item select that marks already-configured items.

    Configured items stay visible and searchable by their normal item name,
    but their option is disabled and labelled "(Already configured)".
    Server-side validation still rejects a duplicate create attempt.
    """

    configured_item_pks = frozenset()

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        item = getattr(value, 'instance', None)
        if item is not None and str(item.pk) in self.configured_item_pks:
            option['attrs']['disabled'] = True
            option['attrs']['data-already-configured'] = 'true'
            option['label'] = f'{option["label"]} (Already configured)'
        return option


class PurchaseUnitForm(forms.ModelForm):
    """Create or edit a purchase-unit conversion for an inventory item.

    Eligibility contract mirrored from the purchase flow:

    * the inventory item must be ACTIVE to receive a new conversion — an
      inactive item is never purchasable, so configuring purchase units for
      it is deferred until it is reactivated (the item itself stays
      selectable on EDIT so an existing conversion remains manageable);
    * ``conversion_factor`` is the quantity of the item's BASE UNIT contained
      in ONE purchase unit (1 kg = 1000 g → factor 1000). It is positive and
      server-controlled: the purchase screen never accepts a factor from the
      client, it always re-resolves this row;
    * duplicate units for the same item are rejected case-insensitively here
      so the DB's ``conv_unique_unit_per_item`` constraint surfaces as a form
      error instead of an IntegrityError page.
    """

    class Meta:
        model = _UnitConversion
        fields = ['inventory_item', 'purchase_unit', 'conversion_factor',
                  'is_active', 'notes']
        widgets = {
            'inventory_item': PurchaseItemSelect(attrs={'class': 'form-control'}),
            'purchase_unit': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. kg, L, box, pack',
            }),
            'conversion_factor': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.0001',
                'min': '0.0001',
                'placeholder': '1000.0000',
            }),
            'notes': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 2,
                'placeholder': 'Optional note (e.g. supplier pack size).',
            }),
            'is_active': forms.CheckboxInput(attrs={'role': 'switch'}),
        }
        labels = {
            'inventory_item': 'Inventory Item',
            'purchase_unit': 'Purchase Unit',
            'conversion_factor': 'Conversion Factor',
            'is_active': 'Active',
            'notes': 'Notes',
        }
        help_texts = {
            'is_active': (
                'Inactive conversions are hidden from the Record Purchase '
                'screen and from purchase submission.'
            ),
        }

    def __init__(self, *args, include_active=True, **kwargs):
        self.include_active = include_active
        super().__init__(*args, **kwargs)
        for field_name in ('purchase_unit', 'conversion_factor'):
            self.fields[field_name].help_text = ''
        if not self.include_active:
            self.fields.pop('is_active', None)
        if not self.instance.pk:
            self.fields['inventory_item'].widget.attrs.update({
                'data-searchable-select': 'inventory-item',
                'data-placeholder': 'Search ingredients or packaging items…',
                'data-noun': 'items',
                'data-empty-label': 'No item selected',
            })
            configured_ids = _UnitConversion.objects.values_list(
                'inventory_item_id', flat=True,
            )
            self.fields['inventory_item'].widget.configured_item_pks = (
                frozenset(str(pk) for pk in configured_ids)
            )
        item_qs = (_InventoryItem.objects
                   .filter(is_active=True)
                   .order_by('item_type', 'name'))
        if self.instance and self.instance.pk:
            # Editing: keep the bound item selectable even if it has since
            # been deactivated, so an existing conversion can still be
            # managed. The item itself is rendered disabled (see below)
            # because moving a factor between items would silently change
            # what it means.
            item_qs = _InventoryItem.objects.filter(
                Q(is_active=True) | Q(pk=self.instance.inventory_item_id),
            ).order_by('item_type', 'name')
            self.fields['inventory_item'].disabled = True
        self.fields['inventory_item'].queryset = item_qs
        self.fields['inventory_item'].label_from_instance = (
            lambda item: f'{item.name} ({_readable_base_unit(item)})'
        )

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance._state.adding or not self.include_active:
            instance.is_active = True
        if commit:
            instance.save()
            self.save_m2m()
        return instance

    def clean_purchase_unit(self):
        unit = (self.cleaned_data.get('purchase_unit') or '').strip()
        if not unit:
            raise forms.ValidationError('Purchase unit cannot be empty.')
        return unit

    def clean_conversion_factor(self):
        from decimal import Decimal
        factor = self.cleaned_data.get('conversion_factor')
        if factor is None or factor <= Decimal('0'):
            raise forms.ValidationError(
                'Conversion factor must be greater than zero.')
        return factor

    def clean(self):
        from django.db.models.functions import Lower
        cleaned = super().clean()
        item = cleaned.get('inventory_item')
        if item is None and self.instance and self.instance.pk:
            # The item select is disabled on edit; the bound instance keeps
            # the authoritative pairing.
            item = self.instance.inventory_item
            cleaned['inventory_item'] = item
        unit = cleaned.get('purchase_unit')
        if item is None or not unit:
            return cleaned
        duplicates = _UnitConversion.objects.filter(
            inventory_item=item,
        ).annotate(unit_lower=Lower('purchase_unit')).filter(
            unit_lower=unit.lower(),
        )
        if self.instance and self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError(
                f'A purchase unit "{unit}" is already configured for '
                f'"{item.name}". Choose a different unit name.'
            )
        if (
            not self.instance.pk
            and _UnitConversion.objects.filter(inventory_item=item).exists()
        ):
            self.add_error(
                'inventory_item',
                f'A purchase unit is already configured for "{item.name}". '
                'Edit the existing purchase unit instead.',
            )
        return cleaned
