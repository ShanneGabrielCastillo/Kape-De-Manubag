from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Sum
from django.db.models.signals import pre_delete
from django.dispatch import receiver


class DailyFinance(models.Model):
    """
    Daily cash reconciliation record.
    One record per calendar day.

    NULL means "not verified / not recorded".
    A Decimal value (including 0.00) means a cashier verified and entered it.
    Computed properties return None when a required input is unverified.
    """

    date = models.DateField(
        unique=True,
        help_text="Date of this cash reconciliation."
    )
    previous_retained_coins = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        help_text=(
            "Retained coins carried from the latest earlier record. "
            "NULL means not verified."
        )
    )
    additional_starting_cash = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        help_text=(
            "Starting cash provided by the owner for this shift. "
            "NULL means not verified."
        )
    )
    is_auto_generated = models.BooleanField(
        default=False,
        help_text=(
            "True if this record was auto-generated because the cashier did not "
            "save a finance record for this day. All cashier inputs are NULL "
            "until the cashier reviews and saves this record."
        )
    )

    # Cashier-entered deductions — nullable so unverified days stay unknown.
    expenses = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None
    )
    expenses_notes = models.TextField(
        blank=True,
        help_text="Description of expenses paid today."
    )
    cash_advance = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        help_text="Cash advances given to staff today."
    )
    floating_cash = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        help_text="Change float reserved for tomorrow."
    )
    retained_coins = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        help_text=(
            "Coins kept for the next shift's Opening COH. "
            "NULL means not verified."
        )
    )

    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='finance_records'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # ── Order queries (filters unchanged so Finance matches Reports) ──────────

    def _cash_orders_qs(self):
        """Base queryset for completed, paid, cash orders on this date."""
        from apps.orders.models import Order
        return Order.objects.filter(
            created_at__date=self.date,
            is_paid=True,
            payment_method='cash',
            status='completed',
        )

    def _gcash_orders_qs(self):
        """Base queryset for completed, paid, GCash orders on this date."""
        from apps.orders.models import Order
        return Order.objects.filter(
            created_at__date=self.date,
            is_paid=True,
            payment_method='gcash',
            status='completed',
        )

    def get_cash_sales(self):
        """Sum of completed, paid, cash orders for this date. Never stored."""
        result = self._cash_orders_qs().aggregate(total=Sum('total'))
        return result['total'] or Decimal('0.00')

    def get_cash_order_count(self):
        return self._cash_orders_qs().count()

    def get_gcash_sales(self):
        """Sum of completed, paid, GCash orders for this date. Never stored."""
        result = self._gcash_orders_qs().aggregate(total=Sum('total'))
        return result['total'] or Decimal('0.00')

    def get_gcash_order_count(self):
        return self._gcash_orders_qs().count()

    @property
    def cash_sales(self):
        return self.get_cash_sales()

    @property
    def gcash_sales(self):
        return self.get_gcash_sales()

    # ── Computed figures (None-safe) ──────────────────────────────────────────

    @property
    def inputs_verified(self):
        """True when every stored cashier input is a number (not NULL)."""
        return all(
            value is not None for value in (
                self.previous_retained_coins,
                self.additional_starting_cash,
                self.expenses,
                self.cash_advance,
                self.floating_cash,
                self.retained_coins,
            )
        )

    @property
    def total_sales(self):
        """Cash Sales + GCash Sales."""
        return self.cash_sales + self.gcash_sales

    @property
    def opening_coh(self):
        """Previous Retained Coins + Additional Starting Cash."""
        if self.previous_retained_coins is None or self.additional_starting_cash is None:
            return None
        return self.previous_retained_coins + self.additional_starting_cash

    @property
    def physical_cash_available(self):
        """Opening COH + Cash Sales. GCash is excluded."""
        opening = self.opening_coh
        if opening is None:
            return None
        return opening + self.cash_sales

    @property
    def total_deductions(self):
        """Expenses + Cash Advance + Floating Cash + Retained Coins."""
        values = (
            self.expenses,
            self.cash_advance,
            self.floating_cash,
            self.retained_coins,
        )
        if any(value is None for value in values):
            return None
        return sum(values, Decimal('0.00'))

    @property
    def cash_remitted_to_owner(self):
        """
        Opening COH + Cash Sales - Expenses - Cash Advance - Floating Cash
        - Retained Coins - Additional Starting Cash.
        Returns None when a required input is unverified.
        """
        opening = self.opening_coh
        if opening is None or self.total_deductions is None:
            return None
        return (
            opening
            + self.cash_sales
            - self.expenses
            - self.cash_advance
            - self.floating_cash
            - self.retained_coins
            - self.additional_starting_cash
        )

    def __str__(self):
        return f"Finance {self.date}"

    def delete(self, *args, **kwargs):
        # Finance records are permanent financial audit documents.
        # Hard-deleting a record would corrupt the retained-coins carry-forward
        # chain and destroy stored values that cannot be recomputed.
        raise ValidationError(FINANCE_DELETE_ERROR)

    class Meta:
        ordering = ['-date']
        verbose_name = 'Daily Finance Record'
        verbose_name_plural = 'Daily Finance Records'


FINANCE_DELETE_ERROR = (
    'Finance records cannot be deleted from the database. '
    'Edit the record to correct any mistakes — deleting would corrupt '
    'the retained-coins carry-forward chain and permanently destroy '
    'stored financial values that cannot be recomputed.'
)


@receiver(pre_delete, sender=DailyFinance)
def _block_finance_hard_delete(sender, instance, **kwargs):
    """Block *any* hard delete of a DailyFinance row.

    Covers:
    - ``record.delete()`` instance calls (also blocked by the method above)
    - ``DailyFinance.objects.filter(...).delete()`` bulk queryset deletes,
      which bypass the instance method entirely
    - Django admin "delete selected" list action
    - ``DailyFinanceAdmin.delete_model()`` (blocked separately in admin.py)

    Modelled on the identical guards for Order and Product in this codebase.
    """
    raise ValidationError(FINANCE_DELETE_ERROR)
