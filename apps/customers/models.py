from django.conf import settings
from django.db import models
from django.db.models import Q


class CustomerAddress(models.Model):
    """A saved delivery address belonging to one customer account.

    Orders keep their own text snapshots of delivery information, so editing
    or deleting an address never changes historical orders.
    """

    LABEL_HOME = 'home'
    LABEL_SCHOOL = 'school'
    LABEL_WORK = 'work'
    LABEL_OTHER = 'other'
    LABEL_CHOICES = [
        (LABEL_HOME, 'Home'),
        (LABEL_SCHOOL, 'School'),
        (LABEL_WORK, 'Work'),
        (LABEL_OTHER, 'Other'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='addresses',
    )
    label = models.CharField(
        max_length=10, choices=LABEL_CHOICES, default=LABEL_HOME,
    )
    recipient_name = models.CharField(max_length=200)
    mobile_number = models.CharField(max_length=15)
    delivery_address = models.CharField(max_length=255)
    barangay = models.CharField(max_length=120)
    landmark = models.CharField(max_length=200, blank=True, default='')
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', '-updated_at', 'pk']
        verbose_name = 'Customer address'
        verbose_name_plural = 'Customer addresses'
        constraints = [
            models.UniqueConstraint(
                fields=['user'],
                condition=Q(is_default=True),
                name='unique_default_address_per_customer',
            ),
            models.CheckConstraint(
                check=Q(label__in=['home', 'school', 'work', 'other']),
                name='valid_address_label',
            ),
        ]

    def __str__(self):
        return f'{self.recipient_name} ({self.get_label_display()})'
