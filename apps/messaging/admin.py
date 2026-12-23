from django.contrib import admin

from .models import Conversation, Message


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ('id', 'customer', 'last_message_at', 'created_at')
    list_select_related = ('customer',)
    readonly_fields = (
        'customer', 'created_at',
        'customer_read_at', 'customer_read_pk',
        'staff_read_at', 'staff_read_pk',
    )


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'conversation', 'sender_role', 'created_at')
    list_select_related = ('conversation', 'sender')
    readonly_fields = (
        'conversation', 'sender', 'sender_role', 'body', 'created_at',
    )
