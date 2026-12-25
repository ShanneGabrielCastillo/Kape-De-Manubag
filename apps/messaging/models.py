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
from django.utils import timezone


class Conversation(models.Model):
    """One persistent conversation per customer account."""

    customer = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='conversation',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # Lifecycle: closed_at is the single source of truth for the current
    # open/closed state. status_version increments on every real transition
    # and lets clients ignore older status snapshots.
    closed_at = models.DateTimeField(null=True, blank=True)
    status_version = models.PositiveIntegerField(default=0)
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

    @property
    def is_closed(self):
        return self.closed_at is not None

    def __str__(self):
        return f'Conversation with customer #{self.customer_id}'


class ConversationStatusHistory(models.Model):
    """Durable append-only history of conversation lifecycle transitions.

    One row is written atomically with each real open/closed transition. The
    row keeps the staff actor and the resulting status_version so history is
    guaranteed even if the best-effort audit log fails.

    Instance-level guards: ``save()`` rejects changes to an existing row, and
    ``delete()`` rejects instance deletion. New rows are still created through
    normal ``ConversationStatusHistory.objects.create()`` calls.

    Admin restrictions: ``ConversationStatusHistoryAdmin`` is read-only and
    disables add, change, and delete permissions.

    Database constraints: the check constraint validates the transition value,
    and the unique constraint prevents duplicate ``(conversation,
    status_version)`` pairs. These constraints do not prevent arbitrary bulk
    edits or deletions.

    PROTECT foreign keys: history rows cannot be cascade-deleted through their
    conversation or actor, and those parent rows cannot be deleted while
    history references them.

    Bulk ORM limitation: ``QuerySet.update()`` and ``QuerySet.delete()`` bypass
    the model-level ``save()`` and ``delete()`` guards. Direct bulk operations
    can alter or remove history rows, so application code must not use them on
    this model.
    """

    TRANSITION_CLOSED = 'closed'
    TRANSITION_REOPENED = 'reopened'
    TRANSITION_CHOICES = [
        (TRANSITION_CLOSED, 'Closed'),
        (TRANSITION_REOPENED, 'Reopened'),
    ]

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.PROTECT,
        related_name='status_history',
    )
    transition = models.CharField(max_length=10, choices=TRANSITION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='conversation_status_transitions',
    )
    status_version = models.PositiveIntegerField()
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-changed_at', '-pk']
        verbose_name = 'Conversation status history'
        verbose_name_plural = 'Conversation status history'
        indexes = [
            models.Index(
                fields=['conversation', '-changed_at', '-id'],
                name='msg_status_conv_idx',
            ),
            models.Index(
                fields=['actor', '-changed_at'],
                name='msg_status_actor_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(transition__in=['closed', 'reopened']),
                name='msg_status_valid_transition',
            ),
            models.UniqueConstraint(
                fields=['conversation', 'status_version'],
                name='msg_status_unique_version',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(
                'Conversation status history is append-only and cannot be modified.'
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Conversation status history is append-only and cannot be deleted.'
        )

    def __str__(self):
        return (
            f'Conversation #{self.conversation_id} '
            f'{self.transition} v{self.status_version}'
        )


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


class StaffReplyNotification(models.Model):
    """Durable outbox record for one customer email per staff reply.

    One record is created inside the staff-message transaction and stores only
    delivery state. It does not store the message body, the staff actor, or a
    recipient email snapshot: the recipient is resolved from the customer's
    current stored account email when a delivery attempt starts, so an email
    change or deactivation is respected by later retries.

    ``messages_url`` is the safe customer messaging page URL used by the email
    template. It contains no token, session credential, or customer identifier
    beyond the site host and the fixed customer messages path.

    ``message`` uses CASCADE so deleting a message keeps its existing deletion
    behavior and removes only its own notification record. Customer messages
    are rejected by ``save()``; only staff messages may have a notification.
    """

    STATUS_PENDING = 'pending'
    STATUS_SENDING = 'sending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_SKIPPED = 'skipped'
    STATUS_NEEDS_REVIEW = 'needs_review'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENDING, 'Sending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_SKIPPED, 'Skipped'),
        (STATUS_NEEDS_REVIEW, 'Needs review'),
    ]
    STAFF_ROLES = (Message.ROLE_CASHIER, Message.ROLE_ADMIN)

    message = models.OneToOneField(
        Message,
        on_delete=models.CASCADE,
        related_name='staff_reply_notification',
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING,
    )
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    first_dispatch_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            'Timestamp of the first claim that set status to sending. '
            'Written once, never overwritten on retry. '
            'Used as the anchor for the Resend idempotency-window check: '
            'the window is measured from this timestamp, not from the most '
            'recent attempt, because Resend\'s 24-hour key retention period '
            'starts at first submission.'
        ),
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    provider_message_id = models.CharField(
        max_length=255, blank=True, default='',
    )
    last_error_code = models.CharField(max_length=64, blank=True, default='')
    messages_url = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'Staff reply notification'
        verbose_name_plural = 'Staff reply notifications'
        indexes = [
            models.Index(
                fields=['status', 'created_at'],
                name='msg_notify_status_idx',
            ),
            models.Index(
                fields=['status', 'last_attempt_at'],
                name='msg_notify_retry_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=[
                    'pending', 'sending', 'sent', 'failed', 'skipped',
                    'needs_review',
                ]),
                name='msg_notify_valid_status',
            ),
            models.CheckConstraint(
                check=Q(attempts__gte=0),
                name='msg_notify_nonneg_attempts',
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            if self.message.sender_role not in self.STAFF_ROLES:
                raise ValidationError(
                    'Notifications can only be created for staff messages.'
                )
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'StaffReplyNotification #{self.pk} ({self.status})'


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
