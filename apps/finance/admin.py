from django.contrib import admin
from django.contrib import messages

from .models import DailyFinance, FINANCE_DELETE_ERROR


@admin.register(DailyFinance)
class DailyFinanceAdmin(admin.ModelAdmin):
    list_display = [
        'date', 'previous_retained_coins', 'additional_starting_cash',
        'retained_coins', 'cash_remitted_display', 'verification_display',
        'is_auto_generated', 'prepared_by', 'created_at',
    ]
    list_filter = ['date', 'is_auto_generated']
    search_fields = ['date']
    readonly_fields = ['created_at', 'updated_at']
    ordering = ['-date']

    def cash_remitted_display(self, obj):
        value = obj.cash_remitted_to_owner
        if value is None:
            return 'Pending verification'
        return f'₱{value:.2f}'
    cash_remitted_display.short_description = 'Cash Remitted to Owner'

    def verification_display(self, obj):
        return 'Verified' if obj.inputs_verified else 'Pending verification'
    verification_display.short_description = 'Verification'

    # ── Delete guards ─────────────────────────────────────────────────────────
    # The pre_delete signal already blocks ORM-level deletes. These overrides
    # give the admin a clear message instead of an unhandled exception.

    def delete_model(self, request, obj):
        self.message_user(
            request,
            FINANCE_DELETE_ERROR,
            level=messages.ERROR,
        )

    def delete_queryset(self, request, queryset):
        self.message_user(
            request,
            FINANCE_DELETE_ERROR,
            level=messages.ERROR,
        )
