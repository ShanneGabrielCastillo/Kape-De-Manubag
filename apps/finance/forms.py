from decimal import Decimal

from django import forms
from django.utils import timezone

from .models import DailyFinance

# Monetary fields that share the same "empty = zero" coercion rule for a
# cashier-submitted (verified) record. NULL is only written by auto-fill.
_MONETARY_FIELDS = [
    'previous_retained_coins',
    'additional_starting_cash',
    'expenses',
    'cash_advance',
    'floating_cash',
    'retained_coins',
]


class DailyFinanceForm(forms.ModelForm):
    """
    Finance reconciliation form.

    When bound to an existing instance the ``date`` field is removed entirely:
    the date of a record must never change after creation.

    Manual submissions mean the cashier reviewed and verified the values, so
    an empty monetary field becomes 0.00 — except Previous Retained Coins when
    the earlier record is unverified: then the cashier must type the counted
    amount so an unknown value is never silently treated as zero.
    """

    def __init__(self, *args, prior_retained_coins=None,
                 require_previous_retained_coins=False, **kwargs):
        self.prior_retained_coins = prior_retained_coins
        self.require_previous_retained_coins = require_previous_retained_coins
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields.pop('date', None)
        for field_name in _MONETARY_FIELDS:
            if field_name in self.fields:
                self.fields[field_name].required = False

    def _coerce_decimal(self, field_name):
        value = self.cleaned_data.get(field_name)
        return value if value is not None else Decimal('0.00')

    def clean_previous_retained_coins(self):
        value = self.cleaned_data.get('previous_retained_coins')
        if value is None:
            if self.require_previous_retained_coins:
                raise forms.ValidationError(
                    "Enter the counted Previous Retained Coins. "
                    "The earlier record is not verified."
                )
            return Decimal('0.00')
        return value

    def clean_additional_starting_cash(self):
        return self._coerce_decimal('additional_starting_cash')

    def clean_expenses(self):
        return self._coerce_decimal('expenses')

    def clean_cash_advance(self):
        return self._coerce_decimal('cash_advance')

    def clean_floating_cash(self):
        return self._coerce_decimal('floating_cash')

    def clean_retained_coins(self):
        return self._coerce_decimal('retained_coins')

    class Meta:
        model = DailyFinance
        fields = [
            'date',
            'previous_retained_coins',
            'additional_starting_cash',
            'expenses',
            'expenses_notes',
            'cash_advance',
            'floating_cash',
            'retained_coins',
        ]
        widgets = {
            'date': forms.DateInput(attrs={
                'class': 'form-control',
                'type': 'date',
            }),
            'previous_retained_coins': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
            'additional_starting_cash': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
            'expenses': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
            'expenses_notes': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 2,
                'placeholder': 'What were the expenses for?',
            }),
            'cash_advance': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
            'floating_cash': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
            'retained_coins': forms.NumberInput(attrs={
                'class': 'form-control',
                'step': '0.01',
                'min': '0',
                'inputmode': 'decimal',
                'placeholder': '0.00',
            }),
        }

    def clean_date(self):
        date = self.cleaned_data.get('date')
        if not date:
            raise forms.ValidationError("Date is required.")
        today = timezone.localdate()
        if date > today:
            raise forms.ValidationError(
                "Finance records cannot be created for future dates."
            )
        return date

    def clean(self):
        cleaned_data = super().clean()
        for field_name in _MONETARY_FIELDS:
            value = cleaned_data.get(field_name)
            if value is not None and value < Decimal('0.00'):
                self.add_error(field_name, "This value cannot be negative.")
        return cleaned_data
