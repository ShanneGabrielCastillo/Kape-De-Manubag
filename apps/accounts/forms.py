from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth import password_validation
from .models import CustomUser, EMAIL_DUPLICATE_MESSAGE, normalize_email
from .validators import (
    MAX_SIZE_MB,
    SUPPORTED_FORMATS_LABEL,
    validate_profile_image_upload,
    validate_password_strength,
)

EMAIL_CHANGE_UNAVAILABLE_RESPONSE = (
    'If that address is eligible, a verification email has been sent.'
)


# Public registration does not say whether a matching account belongs to a
# customer or staff member. Keep this message generic for both duplicate
# usernames and duplicate email addresses.
REGISTRATION_DUPLICATE_MESSAGE = (
    'An account with these details already exists. '
    'Please sign in or use different details.'
)


class LoginForm(AuthenticationForm):
    username = forms.CharField(widget=forms.TextInput(attrs={
        'class': 'form-control',
        'placeholder': 'Username',
        'autofocus': True,
        'autocomplete': 'username',
        'autocapitalize': 'none',
        'autocorrect': 'off',
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Password',
        'autocomplete': 'current-password',
    }))


class CustomerRegistrationForm(UserCreationForm):
    """Public self-service registration for customer accounts only.

    Role and permission fields are intentionally absent from the form. The
    save path forces the safe customer values regardless of any extra POST
    data.
    """

    first_name = forms.CharField(
        required=True,
        max_length=150,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'First name',
            'autocomplete': 'given-name',
        }),
    )
    last_name = forms.CharField(
        required=True,
        max_length=150,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Last name',
            'autocomplete': 'family-name',
        }),
    )
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={
            'class': 'form-control',
            'placeholder': 'Email address',
            'autocomplete': 'email',
        }),
    )

    class Meta:
        model = CustomUser
        fields = ['username', 'first_name', 'last_name', 'email', 'password1', 'password2']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['username'].widget.attrs.update({
            'class': 'form-control',
            'placeholder': 'Username',
            'autocomplete': 'username',
            'autocapitalize': 'none',
            'autocorrect': 'off',
        })
        self.fields['password1'].widget.attrs.update({
            'class': 'form-control',
            'placeholder': 'Password',
            'autocomplete': 'new-password',
        })
        self.fields['password2'].widget.attrs.update({
            'class': 'form-control',
            'placeholder': 'Confirm password',
            'autocomplete': 'new-password',
        })

    def clean_username(self):
        username = self.cleaned_data.get('username')
        if username and CustomUser.objects.filter(username=username).exists():
            raise forms.ValidationError(REGISTRATION_DUPLICATE_MESSAGE)
        return username

    def clean_email(self):
        email = normalize_email(self.cleaned_data.get('email'))
        if email and CustomUser.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(REGISTRATION_DUPLICATE_MESSAGE)
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = normalize_email(user.email)
        # Never trust posted role/permission values. These assignments are
        # authoritative for every public registration.
        user.role = 'customer'
        user.is_staff = False
        user.is_superuser = False
        user.is_active = True
        if commit:
            user.save()
        return user


class StaffCreateForm(UserCreationForm):
    """Form for admin to create cashier/staff accounts"""
    first_name = forms.CharField(required=True, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(required=True, widget=forms.TextInput(attrs={'class': 'form-control'}))
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={'class': 'form-control'}))
    role = forms.ChoiceField(
        choices=[('cashier', 'Cashier'), ('admin', 'Admin'), ('kitchen_staff', 'Kitchen Staff')],
        widget=forms.Select(attrs={'class': 'form-control'})
    )

    class Meta:
        model = CustomUser
        fields = ['username', 'first_name', 'last_name', 'email', 'role', 'password1', 'password2']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields:
            if field not in ['role']:
                self.fields[field].widget.attrs['class'] = 'form-control'

    def clean_email(self):
        email = normalize_email(self.cleaned_data.get('email'))
        if email and CustomUser.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(EMAIL_DUPLICATE_MESSAGE)
        return email


class ProfileUpdateForm(forms.ModelForm):
    # profile_image is declared explicitly to attach the upload validation
    # (see apps/accounts/validators.py). The widget stays the standard
    # ClearableFileInput, so the existing upload workflow is unchanged.
    profile_image = forms.ImageField(
        required=False,
        validators=[validate_profile_image_upload],
        widget=forms.FileInput(attrs={
            'accept': 'image/jpeg,image/png,image/gif,image/webp',
            'id': 'id_profile_image',
        }),
        help_text=f'{SUPPORTED_FORMATS_LABEL}, up to {MAX_SIZE_MB} MB.',
    )

    class Meta:
        model = CustomUser
        fields = ['first_name', 'last_name', 'phone', 'profile_image']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': 'form-control'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control'}),
            'phone': forms.TextInput(attrs={'class': 'form-control'}),
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        # Capture the original filename when a new image is uploaded
        new_image = self.cleaned_data.get('profile_image')
        from django.core.files.uploadedfile import UploadedFile
        if isinstance(new_image, UploadedFile):
            import os
            user.profile_image_filename = os.path.basename(new_image.name or '')
        if commit:
            user.save()
        return user


# ── Password Management Forms ─────────────────────────────────────────────────

class StaffPasswordChangeForm(forms.Form):
    """Authenticated password-change form for staff (admin + cashier).

    Uses Django's built-in ``password_validation`` pipeline so every
    configured AUTH_PASSWORD_VALIDATORS rule applies.  The current password
    is verified before the change is committed; neither the current nor the
    new password is ever stored in plaintext or surfaced in logs.
    """
    current_password = forms.CharField(
        label='Current Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter your current password',
            'autocomplete': 'current-password',
            'id': 'id_current_password',
        }),
    )
    new_password1 = forms.CharField(
        label='New Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter new password',
            'autocomplete': 'new-password',
            'id': 'id_new_password1',
        }),
        help_text=password_validation.password_validators_help_text_html(),
    )
    new_password2 = forms.CharField(
        label='Confirm New Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Confirm new password',
            'autocomplete': 'new-password',
            'id': 'id_new_password2',
        }),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        current = self.cleaned_data.get('current_password')
        if not self.user.check_password(current):
            # Generic message — does not confirm whether a specific password
            # is "close" or what the current password is.
            raise forms.ValidationError(
                'Your current password is incorrect.',
                code='password_incorrect',
            )
        return current

    def clean_new_password2(self):
        pw1 = self.cleaned_data.get('new_password1')
        pw2 = self.cleaned_data.get('new_password2')
        if pw1 and pw2 and pw1 != pw2:
            raise forms.ValidationError(
                'The two password fields did not match.',
                code='password_mismatch',
            )
        return pw2

    def clean(self):
        cleaned = super().clean()
        new_pw = cleaned.get('new_password1')
        if new_pw:
            # 1) Strength check (mirrors frontend JS indicator — score >= 4/5)
            try:
                validate_password_strength(new_pw)
            except forms.ValidationError as exc:
                self.add_error('new_password1', exc)
                return cleaned  # stop here; skip Django validators on weak pw
            # 2) Django's built-in validators (length, common, numeric, similarity)
            try:
                password_validation.validate_password(new_pw, self.user)
            except forms.ValidationError as exc:
                self.add_error('new_password1', exc)
        return cleaned

    def save(self, commit=True):
        """Set the new password using Django's secure hashing pipeline."""
        self.user.set_password(self.cleaned_data['new_password1'])
        if commit:
            self.user.save(update_fields=['password'])
        return self.user


class PasswordResetRequestForm(forms.Form):
    """Asks for an email address to send a reset link.

    Deliberately produces the same success message whether or not the address
    matches any account (anti-enumeration: see password_reset_request view).
    """
    email = forms.EmailField(
        label='Email Address',
        widget=forms.EmailInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter your account email address',
            'autocomplete': 'email',
            'autofocus': True,
        }),
    )


class EmailChangeForm(forms.Form):
    """Email-change request: current password plus a syntactically valid email.

    Availability is checked privately inside the view after the form
    validates — it is never disclosed to the submitter. A fresh email OTP is
    still required before the new-address confirmation link is issued.
    """
    current_password = forms.CharField(
        label='Current Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'autocomplete': 'current-password',
            'placeholder': 'Confirm your current password',
        }),
    )
    new_email = forms.EmailField(
        label='New Email Address',
        widget=forms.EmailInput(attrs={
            'class': 'form-control',
            'autocomplete': 'email',
        }),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        current = self.cleaned_data.get('current_password') or ''
        if not self.user.check_password(current):
            raise forms.ValidationError('Your current password is incorrect.')
        return current

    def clean_new_email(self):
        # Syntax check only via Django's EmailField validator.
        # Availability is checked in the view — never disclosed here.
        return normalize_email(self.cleaned_data.get('new_email', ''))
