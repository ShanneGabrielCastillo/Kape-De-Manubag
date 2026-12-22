import re
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from .models import Order, DeliveryZone, DeliveryZoneArea, normalize_area_name
from apps.accounts.validators import (
    validate_payment_proof_upload,
    normalize_ph_mobile as _normalize_ph_mobile,
)


# ``_normalize_ph_mobile`` used to live in this module; it now lives in
# apps.accounts.validators as ``normalize_ph_mobile`` so GCash Settings and
# checkout share one canonical PH-mobile rule. The alias above keeps every
# existing internal reference working unchanged.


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
    # Phase 3: optional saved-address selector for authenticated customers.
    # Ownership is never validated here — that happens in checkout_view where
    # request.user is available.  Guests and staff will never submit this
    # field, but it must be safe to ignore when it is absent or zero.
    saved_address_id = forms.IntegerField(
        required=False,
        widget=forms.HiddenInput(),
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


class DeliveryZoneForm(forms.ModelForm):
    """Create or edit a delivery zone and its covered area names."""

    reassign_areas = forms.BooleanField(
        required=False,
        label='Reassign listed areas from other zones',
        help_text='Tick this to move a listed area out of its current zone.',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    areas = forms.CharField(
        required=False,
        label='Covered areas / barangays',
        help_text='Enter one area per line or separate with commas. Do not use duplicates.',
        widget=forms.Textarea(attrs={
            'class': 'form-control', 'rows': 5,
            'placeholder': 'One barangay or area per line',
        }),
    )

    class Meta:
        model = DeliveryZone
        fields = [
            'name', 'default_fee', 'minimum_order_amount',
            'is_active', 'notes',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'default_fee': forms.NumberInput(attrs={
                'class': 'form-control', 'step': '0.01', 'min': '0',
            }),
            'minimum_order_amount': forms.NumberInput(attrs={
                'class': 'form-control', 'step': '0.01', 'min': '0',
            }),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.area_names = []
        self.area_conflicts = []
        if self.instance.pk:
            self.fields['areas'].initial = '\n'.join(
                self.instance.areas.values_list('area_name', flat=True)
            )

    def clean_name(self):
        name = ' '.join(self.cleaned_data['name'].split())
        qs = DeliveryZone.objects.filter(name__iexact=name)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError('A delivery zone with this name already exists.')
        return name

    def clean_default_fee(self):
        fee = self.cleaned_data['default_fee']
        if fee is not None and fee < Decimal('0'):
            raise ValidationError('Default fee cannot be negative.')
        return fee

    def clean_minimum_order_amount(self):
        amount = self.cleaned_data['minimum_order_amount']
        if amount is not None and amount < Decimal('0'):
            raise ValidationError('Minimum order amount cannot be negative.')
        return amount

    def clean_areas(self):
        raw = self.cleaned_data.get('areas', '')
        names = []
        seen = set()
        duplicates = []
        for part in re.split(r'[\n,]+', raw):
            display = ' '.join(part.split())
            if not display:
                continue
            key = normalize_area_name(display)
            if key in seen:
                duplicates.append(display)
                continue
            seen.add(key)
            names.append(display)
        if duplicates:
            raise ValidationError(
                'Duplicate area names are not allowed: '
                + ', '.join(duplicates)
                + '.'
            )
        self.area_names = names
        conflicts = DeliveryZoneArea.objects.filter(
            normalized_name__in=list(seen)
        ).select_related('zone')
        if self.instance.pk:
            conflicts = conflicts.exclude(zone_id=self.instance.pk)
        self.area_conflicts = list(conflicts)
        if self.area_conflicts and not self.cleaned_data.get('reassign_areas'):
            listed = ', '.join(
                f'{a.area_name} ({a.zone.name})' for a in self.area_conflicts
            )
            raise ValidationError(
                'These areas already belong to another zone: '
                f'{listed}. Tick "Reassign listed areas from other zones" '
                'to move them to this zone.'
            )
        return raw

    def save(self, commit=True):
        zone = super().save(commit=False)
        if commit:
            with transaction.atomic():
                zone.save()
                self._sync_areas(zone)
        return zone

    def _sync_areas(self, zone):
        wanted = {}
        for name in self.area_names:
            wanted[normalize_area_name(name)] = name

        existing = list(
            DeliveryZoneArea.objects.select_for_update().filter(zone=zone)
        )
        existing_by_key = {a.normalized_name: a for a in existing}

        for area in existing:
            if area.normalized_name not in wanted:
                area.delete()

        reassign = bool(self.cleaned_data.get('reassign_areas'))
        for key, display in wanted.items():
            area = existing_by_key.get(key)
            if area is not None:
                if area.area_name != display:
                    area.area_name = display
                    area.save(update_fields=['area_name'])
                continue
            other = DeliveryZoneArea.objects.select_for_update().filter(
                normalized_name=key
            ).first()
            if other is not None:
                if not reassign:
                    raise ValidationError(
                        f'{display} already belongs to {other.zone.name}.'
                    )
                other.zone = zone
                other.area_name = display
                other.save(update_fields=['zone', 'area_name'])
                continue
            try:
                DeliveryZoneArea.objects.create(
                    zone=zone, area_name=display, normalized_name=key,
                )
            except IntegrityError:
                raise ValidationError(
                    f'{display} already belongs to another zone.'
                )


class DeliveryQuotationForm(forms.Form):
    """Staff form to create an initial delivery quotation or a revision.

    There are no drafts: a valid submit creates an official quotation.
    Server-side validation enforces the fee and reason rules.
    """

    quoted_fee = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal('0'),
        error_messages={
            'min_value': 'Quoted delivery fee cannot be negative.',
        },
        label='Quoted delivery fee',
        widget=forms.NumberInput(attrs={
            'class': 'form-control', 'step': '0.01', 'min': '0',
        }),
    )
    adjustment_reason = forms.CharField(
        required=False,
        label='Adjustment / revision reason',
        widget=forms.Textarea(attrs={
            'class': 'form-control', 'rows': 3,
            'placeholder': 'Required when the fee differs from the zone default, when no zone is assigned, or for every revision.',
        }),
    )

    def __init__(self, *args, order=None, is_revision=False, **kwargs):
        self.order = order
        self.is_revision = is_revision
        super().__init__(*args, **kwargs)

    def clean_quoted_fee(self):
        fee = self.cleaned_data['quoted_fee']
        if fee is None or fee < Decimal('0'):
            raise ValidationError('Quoted delivery fee cannot be negative.')
        return fee

    def clean_adjustment_reason(self):
        return ' '.join((self.cleaned_data.get('adjustment_reason') or '').split())

    def clean(self):
        cleaned = super().clean()
        fee = cleaned.get('quoted_fee')
        reason = cleaned.get('adjustment_reason', '')
        if fee is None:
            return cleaned

        if not reason:
            if self.is_revision:
                self.add_error(
                    'adjustment_reason',
                    'A reason is required for every quotation revision.',
                )
                return cleaned
            zone = self.order.delivery_zone if self.order else None
            if zone is None:
                self.add_error(
                    'adjustment_reason',
                    'A reason is required when no delivery zone is assigned.',
                )
            elif fee != zone.default_fee:
                self.add_error(
                    'adjustment_reason',
                    'A reason is required when the quoted fee differs from '
                    'the delivery zone default fee.',
                )
        return cleaned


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
