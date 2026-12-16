import re

from django import forms
from .models import Order
from apps.accounts.validators import validate_payment_proof_upload


def _normalize_ph_mobile(raw):
    """Return a PH mobile number as 09XXXXXXXXX, or None when invalid."""
    compact = re.sub(r'[\s\-()]', '', (raw or '').strip())
    if compact.startswith('+63'):
        digits = '0' + compact[3:]
    elif compact.startswith('63') and len(compact) == 12:
        digits = '0' + compact[2:]
    else:
        digits = compact
    if not re.fullmatch(r'09\d{9}', digits):
        return None
    return digits


class CheckoutForm(forms.Form):
    customer_name = forms.CharField(
        max_length=200,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Your name',
            'autocomplete': 'name',
            'autocapitalize': 'words',
        })
    )
    customer_phone = forms.CharField(
        required=False,
        # Accepts common formatted PH inputs (spaces, hyphens, +63) and
        # normalizes to 09XXXXXXXXX before saving to the 15-char model field.
        max_length=20,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. 0917 123 4567',
            'autocomplete': 'tel',
            'inputmode': 'tel',
            'maxlength': '20',
        }),
    )
    order_type = forms.ChoiceField(
        # Reference the model's canonical choices so a future order-type
        # addition only needs updating in one place.
        choices=Order.ORDER_TYPE_CHOICES,
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'})
    )
    delivery_address = forms.CharField(
        required=False,
        max_length=255,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'House/unit no., street, subdivision, city/municipality',
            'autocomplete': 'street-address',
            'maxlength': '255',
        }),
    )
    barangay = forms.CharField(
        required=False,
        max_length=120,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Barangay / area',
            'autocomplete': 'address-level3',
            'maxlength': '120',
        }),
    )
    landmark = forms.CharField(
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Optional landmark (e.g. near sari-sari store)',
            'maxlength': '200',
        }),
    )
    # Payment method chosen at checkout.  Cash = pay at counter.
    # GCash = customer pays online and submits a reference for staff verification.
    payment_method = forms.ChoiceField(
        choices=Order.PAYMENT_METHOD_CHOICES,
        initial='cash',
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'}),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 2,
            'placeholder': 'Special instructions...',
        })
    )

    def clean(self):
        cleaned = super().clean()
        order_type = cleaned.get('order_type')

        if order_type != 'delivery':
            # Dine-in and takeout keep their existing requirements. Delivery
            # fields are ignored and not saved on non-delivery orders.
            for field in ('customer_phone', 'delivery_address', 'barangay', 'landmark'):
                cleaned[field] = ''
            return cleaned

        phone_raw = cleaned.get('customer_phone', '')
        if not phone_raw.strip():
            self.add_error(
                'customer_phone', 'Mobile number is required for delivery orders.'
            )
        else:
            normalized = _normalize_ph_mobile(phone_raw)
            if normalized is None:
                self.add_error(
                    'customer_phone',
                    'Enter a valid Philippine mobile number (e.g. 09171234567).',
                )
            else:
                cleaned['customer_phone'] = normalized

        if not cleaned.get('delivery_address', '').strip():
            self.add_error(
                'delivery_address',
                'Complete delivery address is required for delivery orders.',
            )
        if not cleaned.get('barangay', '').strip():
            self.add_error(
                'barangay',
                'Barangay / area is required for delivery orders.',
            )
        return cleaned


# ── Phase 6A: Cancellation Disposition Forms ────────────────────────────────


class CancellationDispositionForm(forms.Form):
    """Per-order-item disposition input for cancellation from ``preparing``
    or ``ready`` status.

    For ``preparing``: both ``prepared_units`` and ``discarded_units`` are
    required.  For ``ready``: only ``discarded_units`` is required (the
    service derives ``prepared_units = quantity``).

    An explicitly submitted ``0`` is valid.  A missing field produces a
    validation error — the form does NOT silently default to zero.
    """

    prepared_units = forms.IntegerField(
        required=False,  # required only for preparing; set dynamically
        min_value=0,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'min': '0',
            'style': 'width: 80px',
        }),
    )
    discarded_units = forms.IntegerField(
        required=False,  # required only when staff input is needed; set dynamically
        min_value=0,
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'min': '0',
            'style': 'width: 80px',
        }),
    )


class GCashSubmissionForm(forms.Form):
    """Submitted by the customer to provide GCash payment evidence.

    A screenshot of the payment is required.  The reference number field has
    been removed from the customer-facing flow — staff verifies the actual
    payment using the uploaded screenshot.

    IMPORTANT: submitting this form NEVER sets is_paid=True.  Only an
    authorized staff member can confirm the payment via the staff-side
    verify_gcash_payment view.
    """
    gcash_proof = forms.ImageField(
        required=True,
        validators=[validate_payment_proof_upload],
        widget=forms.FileInput(attrs={
            'class': 'form-control',
            'accept': 'image/*',
        }),
        help_text='Upload a screenshot of your GCash payment receipt.',
    )
