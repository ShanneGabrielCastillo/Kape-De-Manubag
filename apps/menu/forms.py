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

    class Meta:
        model = Product
        fields = ['category', 'name', 'description', 'image', 'price', 'price_medium',
                  'price_large', 'price_hot', 'has_sizes', 'is_available', 'is_featured',
                  'stock_quantity', 'low_stock_threshold']
        widgets = {
            'category': forms.Select(attrs={'class': 'form-control'}),
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Product name'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'price': _price_input(),
            'price_medium': _price_input(),
            'price_large': _price_input(),
            'price_hot': _price_input(),
            'stock_quantity': _stock_input(),
            'low_stock_threshold': _stock_input(),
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
            'is_packaging_required',  # packaging fee rule (separate from type)
            'is_active',
            # 'order' is intentionally excluded: display order is assigned and
            # maintained automatically (see apps.menu.services). Excluding it
            # also means a crafted POST cannot overwrite the managed position.
        ]
        widgets = {
            'name':        forms.TextInput(attrs={'class': 'form-control'}),
            'icon':        forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Emoji icon'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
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
