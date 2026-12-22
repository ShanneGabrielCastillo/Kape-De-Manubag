from django import forms

from apps.accounts.validators import (
    PH_MOBILE_INVALID_MESSAGE,
    normalize_ph_mobile,
)

from .models import CustomerAddress


class CustomerAddressForm(forms.ModelForm):
    """Create or edit one saved delivery address for the current customer.

    Ownership is never accepted from the client; the views and services assign
    ``request.user`` server-side. ``is_default`` is handled by the default
    address service, not by direct model assignment.
    """

    mobile_number = forms.CharField(
        max_length=20,
        label='Mobile Number',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. 0917 123 4567',
            'autocomplete': 'tel',
            'inputmode': 'tel',
            'maxlength': '20',
        }),
    )
    is_default = forms.BooleanField(
        required=False,
        label='Set as default address',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )

    class Meta:
        model = CustomerAddress
        fields = [
            'label', 'recipient_name', 'mobile_number',
            'delivery_address', 'barangay', 'landmark',
        ]
        widgets = {
            'label': forms.Select(attrs={'class': 'form-control'}),
            'recipient_name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Recipient full name',
                'autocomplete': 'name',
                'autocapitalize': 'words',
                'maxlength': '200',
            }),
            'delivery_address': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'House/unit no., street, subdivision, city/municipality',
                'autocomplete': 'street-address',
                'maxlength': '255',
            }),
            'barangay': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Barangay / area',
                'autocomplete': 'address-level3',
                'maxlength': '120',
            }),
            'landmark': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Optional landmark (e.g. near sari-sari store)',
                'maxlength': '200',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields['is_default'].initial = self.instance.is_default

    def clean_recipient_name(self):
        value = (self.cleaned_data.get('recipient_name') or '').strip()
        if not value:
            raise forms.ValidationError('Recipient name is required.')
        return value

    def clean_delivery_address(self):
        value = (self.cleaned_data.get('delivery_address') or '').strip()
        if not value:
            raise forms.ValidationError('Complete delivery address is required.')
        return value

    def clean_barangay(self):
        value = (self.cleaned_data.get('barangay') or '').strip()
        if not value:
            raise forms.ValidationError('Barangay / area is required.')
        return value

    def clean_landmark(self):
        return (self.cleaned_data.get('landmark') or '').strip()

    def clean_mobile_number(self):
        raw = (self.cleaned_data.get('mobile_number') or '').strip()
        normalized = normalize_ph_mobile(raw)
        if normalized is None:
            raise forms.ValidationError(PH_MOBILE_INVALID_MESSAGE)
        return normalized
