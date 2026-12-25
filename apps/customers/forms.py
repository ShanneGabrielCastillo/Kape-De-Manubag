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

    Pass ``user=request.user`` when constructing the form for the *add* view
    so that ``recipient_name`` is pre-filled with the account holder's full
    name.  The field remains editable because the delivery recipient may differ
    from the account holder.  The initial is not applied when the form is
    re-rendered after a validation error (POST data already carries whatever
    the user typed) or when editing an existing instance.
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
        # Pop the optional user kwarg before passing anything to super().
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields['is_default'].initial = self.instance.is_default
        # Pre-fill recipient_name with the account holder's full name only when:
        #   • this is a new address (no existing instance pk), AND
        #   • the form is unbound (not bound to POST data, so a validation
        #     error re-render keeps the user's typed value), AND
        #   • a user object was supplied.
        if (
            user is not None
            and not (self.instance and self.instance.pk)
            and not self.is_bound  # unbound only — not a bound POST form
        ):
            full_name = ' '.join(
                part for part in (user.first_name, user.last_name) if part
            ).strip()
            if full_name:
                self.fields['recipient_name'].initial = full_name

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


class CustomerOrderCancelForm(forms.Form):
    """Optional reason for a customer self-service order cancellation.

    The reason is optional.  Server-side ``max_length`` validation rejects
    oversized input; no client-side validation is trusted.  The view and
    service still enforce ownership and order eligibility.
    """

    reason = forms.CharField(
        required=False,
        max_length=500,
        label='Reason (optional)',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'maxlength': '500',
            'placeholder': 'Optional: tell us why you are cancelling (max 500 characters)',
            'autocomplete': 'off',
            'id': 'id_cancel_reason',
        }),
        error_messages={
            'max_length': 'Cancellation reason must be 500 characters or fewer.',
        },
    )

    def clean_reason(self):
        return (self.cleaned_data.get('reason') or '').strip()


class CustomerCloseAccountForm(forms.Form):
    """Confirmation form for customer self-service account closure.

    Mirrors ``StaffPasswordChangeForm.clean_current_password``: the current
    password is verified against the already-authenticated account with
    ``check_password`` only.  The submitted value is never stored, echoed, or
    logged, and the error message is generic.
    """
    current_password = forms.CharField(
        label='Current Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter your current password',
            'autocomplete': 'current-password',
            'id': 'id_close_current_password',
        }),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        current = self.cleaned_data.get('current_password')
        if not self.user.check_password(current):
            raise forms.ValidationError(
                'Your current password is incorrect.',
                code='password_incorrect',
            )
        return current
