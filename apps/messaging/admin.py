from django.contrib import admin

from .models import (
    Conversation, ConversationStatusHistory, Message, StaffReplyNotification,
)


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'customer', 'is_closed', 'last_message_at', 'created_at',
    )
    list_select_related = ('customer',)
    readonly_fields = (
        'customer', 'created_at', 'closed_at', 'status_version',
        'customer_read_at', 'customer_read_pk',
        'staff_read_at', 'staff_read_pk',
    )

    @admin.display(boolean=True, description='Closed')
    def is_closed(self, obj):
        return obj.is_closed


@admin.register(ConversationStatusHistory)
class ConversationStatusHistoryAdmin(admin.ModelAdmin):
    """Read-only review interface for durable conversation status history."""

    list_display = (
        'id', 'conversation', 'transition', 'actor', 'status_version',
        'changed_at',
    )
    list_select_related = ('conversation', 'actor')
    list_filter = ('transition',)
    search_fields = ('conversation__id', 'actor__username')
    date_hierarchy = 'changed_at'
    readonly_fields = (
        'conversation', 'transition', 'actor', 'status_version', 'changed_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StaffReplyNotification)
class StaffReplyNotificationAdmin(admin.ModelAdmin):
    """Read-only delivery review interface for the notification outbox."""

    list_display = (
        'id', 'message', 'status', 'attempts', 'last_attempt_at',
        'sent_at', 'last_error_code', 'created_at',
    )
    list_select_related = ('message', 'message__conversation')
    list_filter = ('status',)
    search_fields = ('message__id', 'message__conversation__id')
    date_hierarchy = 'created_at'
    readonly_fields = (
        'message', 'status', 'attempts', 'last_attempt_at',
        'first_dispatch_at', 'sent_at',
        'provider_message_id', 'last_error_code', 'messages_url',
        'created_at', 'updated_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'conversation', 'sender_role', 'created_at')
    list_select_related = ('conversation', 'sender')
    readonly_fields = (
        'conversation', 'sender', 'sender_role', 'body', 'created_at',
    )
