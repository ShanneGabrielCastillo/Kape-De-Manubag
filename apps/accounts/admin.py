from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from .models import CustomUser, FailedLoginAttempt, LAST_ADMIN_ERROR


class CustomUserAdminCreationForm(UserCreationForm):
    """Admin add-user form bound to CustomUser with required valid email."""

    class Meta:
        model = CustomUser
        fields = (
            'username', 'email', 'first_name', 'last_name', 'role', 'phone',
        )


@admin.register(FailedLoginAttempt)
class FailedLoginAttemptAdmin(admin.ModelAdmin):
    list_display = ['scope', 'value', 'attempts', 'last_attempt_at']
    list_filter = ['scope']
    search_fields = ['value']
    readonly_fields = ['scope', 'value', 'attempts', 'last_attempt_at']
    date_hierarchy = 'last_attempt_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    add_form = CustomUserAdminCreationForm
    list_display = ['username', 'email', 'first_name', 'last_name', 'role',
                    'is_active', 'deactivated_at']
    list_filter = ['role', 'is_active', 'is_staff']
    actions = ['deactivate_users', 'activate_users']
    # deactivated_at is set programmatically by deactivate()/activate(); it is
    # shown read-only so admins cannot backdate or clear it by hand.
    readonly_fields = ['deactivated_at']

    # Permanent deletion is disabled for user accounts (see
    # CustomUser.delete and the pre_delete signal). Without this override the
    # admin's delete button / bulk delete would hard-delete users and orphan
    # their historical records, so it is removed from the interface entirely.
    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # CustomUser.save() enforces email validation/uniqueness and applies
        # auth_version/challenge invalidation for direct admin email changes
        # and deactivation. Keep the admin write in one transaction.
        with transaction.atomic():
            super().save_model(request, obj, form, change)

    def delete_queryset(self, request, queryset):
        # Never reached through the UI (has_delete_permission is False), but
        # kept as a guard so a programmatic bulk delete can never hard-delete
        # users either -- it soft-deactivates them instead.
        self.deactivate_users(request, queryset)

    @admin.action(description='Deactivate selected users')
    def deactivate_users(self, request, queryset):
        # One transaction covers every selected account. Lock all selected
        # user rows in pk order before any save acquires the shared admin
        # advisory lock. This matches the model path (target row first, then
        # advisory lock) and avoids bulk-vs-individual deadlocks.
        try:
            with transaction.atomic():
                selected_pks = sorted(
                    queryset.order_by('pk').values_list('pk', flat=True)
                )
                locked_users = []
                for pk in selected_pks:
                    user = (
                        CustomUser.objects.select_for_update()
                        .filter(pk=pk)
                        .first()
                    )
                    if user is not None:
                        locked_users.append(user)
                active_users = [u for u in locked_users if u.is_active]

                # Keep the existing early last-admin check, now evaluated
                # while the selected rows are locked. The model guard still
                # rechecks each removal after taking the advisory lock.
                admin_q = Q(role='admin') | Q(is_superuser=True)
                if any(
                    u.role == 'admin' or u.is_superuser for u in active_users
                ):
                    remaining = CustomUser.objects.filter(admin_q).filter(
                        is_active=True,
                    ).exclude(pk__in=[u.pk for u in locked_users])
                    if not remaining.exists():
                        raise ValidationError(LAST_ADMIN_ERROR)

                for user in active_users:
                    user.deactivate()
        except ValidationError as exc:
            # The atomic block has rolled back every deactivation in this
            # bulk action. Report one clear error and no partial success.
            self.message_user(
                request, ' '.join(exc.messages), level=messages.ERROR,
            )
            return
        self.message_user(request, 'Selected users have been deactivated.')

    @admin.action(description='Activate selected users')
    def activate_users(self, request, queryset):
        for user in queryset.filter(is_active=False):
            user.activate()
        self.message_user(request, 'Selected users have been activated.')
    fieldsets = UserAdmin.fieldsets + (
        ('Additional Info', {'fields': ('role', 'phone', 'profile_image')}),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        ('Additional Info', {'fields': ('role', 'phone', 'first_name', 'last_name', 'email')}),
    )
