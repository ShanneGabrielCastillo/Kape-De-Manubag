import json
from decimal import Decimal

from django import forms
from django.db import transaction

from .models import Product, Category
from .services import assign_next_category_order


def _price_input():
    """NumberInput widget shared by the four price fields (one price per
    size variant, all with the same attributes)."""
    return forms.NumberInput(attrs={
        'class': 'form-control', 'step': '0.01', 'inputmode': 'decimal',
    })


def _stock_input():
    """NumberInput widget shared by the stock fields."""
    return forms.NumberInput(attrs={'class': 'form-control', 'inputmode': 'numeric'})


class ProductForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Product creation offers only active categories; inactive (soft-
        # deleted) categories stay hidden from the dropdown. Exception: when
        # editing a product that already belongs to an inactive category, that
        # category remains selectable so the edit doesn't silently move the
        # product -- the admin can keep or change it explicitly.
        categories = Category.objects.active()
        if self.instance.pk and self.instance.category_id:
            categories = categories | Category.objects.filter(
                pk=self.instance.category_id,
            )
        self.fields['category'].queryset = categories

        # ── Category-based hot pricing ───────────────────────────────────────
        # The Hot Price is a drinks-only variant. The category's existing
        # ``category_type`` classification is the single source of truth
        # (no new field, no hardcoded category IDs): categories classified as
        # ``Category.DRINK`` get the hot price field, every other type does
        # not. The id→type map is exposed to the template/JS through the
        # category widget so the field can update as soon as the selection
        # changes, and ``hot_price_visible`` gives the server-rendered
        # initial state (correct on edit pages and after a failed POST).
        self.category_type_map = {
            str(category.pk): category.category_type for category in categories
        }
        self.fields['category'].widget.attrs['data-category-types'] = json.dumps(
            self.category_type_map
        )
        self.hot_price_visible = (
            self._selected_category_type() == Category.DRINK
        )

        # ── Category-based size labels ───────────────────────────────────────
        # Beverages have no "Regular" size: their base price is the Small
        # size (the same mapping ``apps.inventory.recipe_sizes`` uses). The
        # template renders the initial labels from this flag, and
        # product-form.js keeps them in sync with the category dropdown via
        # the same category_type map. Food/meal products keep "Regular Price".
        self.beverage_pricing = self._selected_category_type() == Category.DRINK

        # ── Beverage pricing rules ───────────────────────────────────────────
        # A beverage may not sell a Small size, so its base price is optional.
        # Medium is required only while the product has size variations on;
        # Large stays optional. Both blanks mean "that size is unavailable" --
        # no price is copied from another size. Food/meal products keep the
        # model's original behaviour (base price required).
        self.fields['price'].required = not self.beverage_pricing
        self.fields['price_medium'].required = (
            self.beverage_pricing and self._selected_has_sizes()
        )

        # Server-rendered required indicators, matching the rules above:
        # a beverage needs the base (Small) price only while sizes are off,
        # and needs Medium only while sizes are on. The template renders the
        # initial asterisks from these flags; product-form.js updates them
        # when the category or the has-sizes toggle changes.
        sizes_selected = self._selected_has_sizes()
        self.base_price_required_visible = not (
            self.beverage_pricing and sizes_selected
        )
        self.medium_price_required_visible = (
            self.beverage_pricing and sizes_selected
        )

        # Take-Out packaging fee: optional on the form. A product form that
        # omits it (older clients, tests, quick API edits) means ₱0.00 rather
        # than an invalid form. The model default stays Decimal('0.00').
        fee_field = self.fields['takeout_packaging_fee']
        fee_field.required = False
        if not self.is_bound and self.instance.pk is None:
            fee_field.initial = Decimal('0.00')

        # Phase 7C-1: legacy finished-product stock controls are relevant
        # only to products still tracked by the legacy ledger. New products
        # default to ingredient tracking (and the mode is not editable here),
        # so an ordinary create/edit must neither present nor write these
        # frozen fields. Disabled fields ignore submitted values server-side,
        # so a crafted POST cannot overwrite stock_quantity or
        # low_stock_threshold for an ingredient-tracked product.
        #
        # Phase 8B (Rev 3 §E.3b): the same frozen-field rule has always
        # applied to ingredient products' stock_quantity; this extends it to
        # the low-stock threshold and to product creation.
        tracking_mode = (
            self.instance.inventory_tracking_mode
            if self.instance.pk else Product.INVENTORY_TRACKING_INGREDIENT
        )
        self.show_legacy_stock_fields = (
            tracking_mode == Product.INVENTORY_TRACKING_LEGACY
        )
        if not self.show_legacy_stock_fields:
            for field_name in ('stock_quantity', 'low_stock_threshold'):
                self.fields[field_name].disabled = True
                self.fields[field_name].help_text = (
                    'Managed by the ingredient ledger — adjust stock through '
                    'the ingredient inventory screen.')

    def _selected_has_sizes(self):
        """Whether the form currently has size variations enabled.

        Uses the submitted value for bound forms (so validation and a failed
        POST follow the user's choice) and the saved product otherwise.
        """
        if self.is_bound:
            return bool(self.data.get(self.add_prefix('has_sizes')))
        return bool(self.instance.pk and self.instance.has_sizes)

    def _selected_category_type(self):
        """The ``category_type`` of the category this submission selects.

        Uses the submitted value for bound forms (so a failed POST keeps the
        user's choice) and the saved product's category for unbound edit
        forms. Returns None when no category is selected yet.
        """
        if self.is_bound:
            selected_id = self.data.get(self.add_prefix('category'))
        elif self.instance.pk:
            selected_id = self.instance.category_id
        else:
            selected_id = None
        if not selected_id:
            return None
        category_type = self.category_type_map.get(str(selected_id))
        if category_type is None and not self.is_bound and self.instance.pk:
            # Category outside the active queryset (inactive legacy row).
            category_type = getattr(self.instance.category, 'category_type', None)
        return category_type

    def clean_takeout_packaging_fee(self):
        """Empty input means no fee; the value is never negative (validator)."""
        value = self.cleaned_data.get('takeout_packaging_fee')
        return Decimal('0.00') if value is None else value

    def clean(self):
        """Enforce the drinks-only rule for Hot Price on the server.

        JavaScript only hides the field; the rule itself lives here so a
        crafted POST cannot store a hot price for a Food/Meal (or Other)
        product. When the selected category is not a drink, any submitted
        hot price is discarded instead of raising an error, so switching a
        product's category never blocks the save -- the value is simply not
        retained.
        """
        cleaned_data = super().clean()
        category = cleaned_data.get('category')
        if category is not None and category.category_type == Category.DRINK:
            # Beverages: Small is optional, Medium is required while sizes
            # are enabled, Large is optional. A blank Medium/Large is left
            # blank ("size unavailable"); it is never filled from another
            # size's price.
            if cleaned_data.get('has_sizes'):
                if cleaned_data.get('price_medium') is None:
                    self.add_error(
                        'price_medium',
                        'Medium price is required when beverage sizes are enabled.',
                    )
            else:
                # No size variations: the base (Small) price is the only
                # price the menu can charge, so it cannot be blank here.
                if cleaned_data.get('price') is None:
                    self.add_error(
                        'price',
                        'Small price is required when beverage sizes are disabled.',
                    )
            if (cleaned_data.get('price') is None
                    and cleaned_data.get('price_medium') is None
                    and cleaned_data.get('price_large') is None):
                self.add_error(
                    'price', 'Enter a price for at least one beverage size.',
                )
        elif category is not None:
            # Non-beverage products still require a base price; making the
            # model column nullable for beverages must not relax this.
            if cleaned_data.get('price') is None:
                self.add_error('price', 'This field is required.')
            cleaned_data['price_hot'] = None
        return cleaned_data

    class Meta:
        model = Product
        fields = ['category', 'name', 'description', 'image', 'price', 'price_medium',
                  'price_large', 'price_hot', 'has_sizes', 'takeout_packaging_fee',
                  'is_available', 'is_featured',
                  'stock_quantity', 'low_stock_threshold']
        widgets = {
            'category': forms.Select(attrs={'class': 'form-control'}),
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Product name'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'price': _price_input(),
            'price_medium': _price_input(),
            'price_large': _price_input(),
            'price_hot': _price_input(),
            'takeout_packaging_fee': _price_input(),
            'stock_quantity': _stock_input(),
            'low_stock_threshold': _stock_input(),
            'has_sizes': forms.CheckboxInput(attrs={'role': 'switch'}),
            'is_available': forms.CheckboxInput(attrs={'role': 'switch'}),
            'is_featured': forms.CheckboxInput(attrs={'role': 'switch'}),
        }


class CategoryForm(forms.ModelForm):
    # Make category_type explicitly required — the model default is 'other'
    # which is a valid fallback, but staff should consciously choose the type
    # so the AI chatbot can filter correctly.  The empty-label prompts them
    # to pick rather than silently accepting the default.
    category_type = forms.ChoiceField(
        choices=[('', '— Select category type —')] + Category.CATEGORY_TYPE_CHOICES,
        required=True,
        label='Category Type',
        help_text=(
            'Used by the AI chatbot to classify drink vs food queries. '
            'Select "Other" only if the category does not fit either.'
        ),
        widget=forms.Select(attrs={'class': 'form-control'}),
    )

    class Meta:
        model = Category
        fields = [
            'name', 'icon', 'description',
            'category_type',          # ← now explicit and required
            'is_active',
            # 'order' is intentionally excluded: display order is assigned and
            # maintained automatically (see apps.menu.services). Excluding it
            # also means a crafted POST cannot overwrite the managed position.
        ]
        widgets = {
            'name':        forms.TextInput(attrs={'class': 'form-control'}),
            'icon':        forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Emoji icon'}),
                        'description':   forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'is_active':     forms.CheckboxInput(attrs={'role': 'switch'}),
        }

    def save(self, commit=True):
        """Append new categories at the end of the automatic sequence.

        Edits keep the stored position untouched and a new category is
        normalized-in (gaps closed) and appended as ``count + 1`` inside one
        transaction. The form has no many-to-many fields, so the
        ``commit=False`` path behaves like ModelForm's.
        """
        if not self.instance._state.adding:
            return super().save(commit=commit)
        with transaction.atomic():
            instance = super().save(commit=False)
            assign_next_category_order(instance)
            if commit:
                instance.save()
                self._save_m2m()
            return instance

    def clean_category_type(self):
        value = self.cleaned_data.get('category_type', '')
        if not value:
            raise forms.ValidationError('Please select a category type.')
        valid = {choice[0] for choice in Category.CATEGORY_TYPE_CHOICES}
        if value not in valid:
            raise forms.ValidationError('Invalid category type.')
        return value
