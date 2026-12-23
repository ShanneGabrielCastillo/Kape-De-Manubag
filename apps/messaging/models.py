"""Customer-to-cashier messaging models (Phase 5).

A customer owns at most one conversation. Messages are append-only and keep a
snapshot of the sender's role, so the history stays readable even if the
sender's account role changes later. Read positions are stored as an explicit
``(created_at, pk)`` position instead of a bare timestamp; the primary key
breaks ties when two messages share a timestamp.
"""
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver


class Conversation(models.Model):
    """One persistent conversation per customer account."""

    customer = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='conversation',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # Customer read position: the newest message position this customer has
    # actually been shown and acknowledged.
    customer_read_at = models.DateTimeField(null=True, blank=True)
    customer_read_pk = models.BigIntegerField(null=True, blank=True)
    # Shared staff read position (cashiers and administrators share one inbox).
    staff_read_at = models.DateTimeField(null=True, blank=True)
    staff_read_pk = models.BigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['-last_message_at', '-pk']
        verbose_name = 'Conversation'
        verbose_name_plural = 'Conversations'
        indexes = [
            models.Index(
                fields=['-last_message_at', '-id'],
                name='msg_conv_last_idx',
            ),
        ]

    def __str__(self):
        return f'Conversation with customer #{self.customer_id}'


class Message(models.Model):
    """One append-only message in a conversation."""

    ROLE_CUSTOMER = 'customer'
    ROLE_CASHIER = 'cashier'
    ROLE_ADMIN = 'admin'
    ROLE_CHOICES = [
        (ROLE_CUSTOMER, 'Customer'),
        (ROLE_CASHIER, 'Cashier'),
        (ROLE_ADMIN, 'Admin'),
    ]
    VALID_ROLES = (ROLE_CUSTOMER, ROLE_CASHIER, ROLE_ADMIN)

    MAX_LENGTH = 2000

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='messages',
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_chat_messages',
    )
    sender_role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    body = models.TextField(max_length=MAX_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']
        verbose_name = 'Message'
        verbose_name_plural = 'Messages'
        indexes = [
            models.Index(
                fields=['conversation', 'created_at', 'id'],
                name='msg_conv_position_idx',
            ),
            models.Index(fields=['sender'], name='msg_sender_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(sender_role__in=['customer', 'cashier', 'admin']),
                name='valid_message_sender_role',
            ),
            models.CheckConstraint(
                check=Q(body__regex=r'\S'),
                name='nonblank_message_body',
            ),
        ]

    def clean(self):
        super().clean()
        body = self.body or ''
        if not body.strip():
            raise ValidationError({'body': 'Message cannot be empty.'})
        if len(body.strip()) > self.MAX_LENGTH:
            raise ValidationError({
                'body': f'Message must be at most {self.MAX_LENGTH} characters.',
            })

    def __str__(self):
        return f'Message #{self.pk} ({self.sender_role})'


@receiver(post_save, sender=Message)
def _update_conversation_activity(sender, instance, created, **kwargs):
    """Keep Conversation.last_message_at current for every new message."""
    if not created:
        return
    Conversation.objects.filter(pk=instance.conversation_id).filter(
        Q(last_message_at__isnull=True)
        | Q(last_message_at__lt=instance.created_at)
    ).update(last_message_at=instance.created_at)


class MessageRateLimitSlot(models.Model):
    """Database-backed sliding-window send slots (20 per customer).

    Each customer has 20 slot rows. A send claims one free or expired slot
    with a single conditional UPDATE (``used_at IS NULL OR used_at <= cutoff``),
    which is atomic on both PostgreSQL and SQLite. A claimed slot cannot be
    claimed again until 60 seconds have passed, so at most 20 customer messages
    can be accepted in any rolling 60-second window.
    """

    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='message_rate_slots',
    )
    slot_index = models.PositiveSmallIntegerField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Message rate limit slot'
        verbose_name_plural = 'Message rate limit slots'
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'slot_index'],
                name='unique_message_rate_slot',
            ),
        ]
        indexes = [
            models.Index(
                fields=['customer', 'used_at'], name='msg_rate_customer_idx',
            ),
        ]

    def __str__(self):
        return f'Customer #{self.customer_id} slot {self.slot_index}'


class StaffMessageRateLimitSlot(models.Model):
    """Database-backed sliding-window send slots for staff replies.

    Mirrors ``MessageRateLimitSlot`` but keyed to a staff user so that the
    customer and staff counters are entirely independent — no row in this
    table is ever read or written by the customer rate-limiter, and vice versa.

    Default limit: 60 messages per 60-second rolling window.  Both values are
    overridable via ``CHAT_STAFF_MESSAGE_RATE_LIMIT`` /
    ``CHAT_STAFF_MESSAGE_RATE_WINDOW`` in Django settings.
    """
    staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='staff_message_rate_slots',
    )
    slot_index = models.PositiveSmallIntegerField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Staff message rate limit slot'
        verbose_name_plural = 'Staff message rate limit slots'
        constraints = [
            models.UniqueConstraint(
                fields=['staff', 'slot_index'],
                name='unique_staff_message_rate_slot',
            ),
        ]
        indexes = [
            models.Index(
                fields=['staff', 'used_at'], name='msg_rate_staff_idx',
            ),
        ]

    def __str__(self):
        return f'Staff #{self.staff_id} slot {self.slot_index}'
