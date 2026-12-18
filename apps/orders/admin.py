from django.contrib import admin
from django.db import transaction
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from .models import Order, OrderItem, Cart, CartItem
from apps.orders.services import validate_status_transition

# Terminal statuses — orders in these states are permanent financial records
# and must never be modified or deleted through the admin interface.
_TERMINAL_STATUSES = frozenset({'completed', 'cancelled'})

# All Order fields that are financial snapshots, inventory-settlement state or
# audit timestamps.  Rendered read-only for every order; double-locked for
# terminal orders.
#
# stock_deducted records whether the legacy ledger was actually deducted for
# this order.  restore_inventory_for_order() treats it as the idempotency guard
# (True means "stock is out and must be restored"), so letting an administrator
# toggle it could skip restoration or duplicate it.  Only the inventory
# services (place_order_inventory / restore_inventory_for_order) may write it.
_ORDER_READONLY_BASE = [
    'order_number', 'order_type', 'created_at', 'cancelled_at',
    'stock_deducted', 'request_token', 'tracking_token',
    # Delivery zone snapshots and fee fields are written only by the delivery
    # workflow (Phase 2 stores them for future use).
    'delivery_zone', 'delivery_zone_name', 'delivery_zone_area',
    'quoted_delivery_fee', 'delivery_fee', 'delivery_fee_adjusted_by',
    'delivery_fee_adjustment_reason',
    'delivery_confirmed_at', 'delivery_confirmed_by',
    # The GCash screenshot is evidence attached to the payment.  It is
    # viewable here (the widget renders a link) but never replaceable or
    # removable through the admin form -- only the customer submission flow
    # may write it.
    'gcash_proof',
]
# Payment fields that must not be changed through the admin form for an
# active delivery order.  The protected COD collection and GCash verification
# views are the only writers for these fields.
_DELIVERY_PAYMENT_PROTECTED = [
    'is_paid', 'paid_at', 'payment_method', 'amount_paid', 'change_amount',
    'cashier', 'gcash_status', 'gcash_reference', 'gcash_notes',
    'gcash_submitted_at', 'gcash_verified_at', 'gcash_verified_by',
]
# Financial snapshot fields that must not be changed through the admin form
# for an active delivery order.  Quotation approval, item creation, and the
# declared pricing rules are the only writers for these values.
_DELIVERY_FINANCIAL_PROTECTED = [
    'subtotal', 'discount', 'packaging_fee', 'total',
]
_DELIVERY_ADMIN_PROTECTED = (
    _DELIVERY_PAYMENT_PROTECTED + _DELIVERY_FINANCIAL_PROTECTED
)
_ORDER_READONLY_TERMINAL = [
    'order_number', 'customer_name', 'customer_phone',
    'delivery_address', 'barangay', 'landmark', 'table_number',
    'delivery_zone', 'delivery_zone_name', 'delivery_zone_area',
    'quoted_delivery_fee', 'delivery_fee', 'delivery_fee_adjusted_by',
    'delivery_fee_adjustment_reason',
    'delivery_confirmed_at', 'delivery_confirmed_by',
    'order_type', 'status', 'notes',
    'subtotal', 'discount', 'packaging_fee', 'total',
    'is_paid', 'paid_at', 'payment_method', 'amount_paid', 'change_amount',
    'stock_deducted', 'request_token', 'tracking_token', 'cashier',
    'created_at', 'updated_at', 'completed_at', 'cancelled_at',
    'queue_number', 'queued_at', 'ready_at',
    'gcash_proof', 'gcash_status', 'gcash_reference', 'gcash_notes',
    'gcash_submitted_at', 'gcash_verified_at', 'gcash_verified_by',
]


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    # Deletion of individual line items is always blocked: removing a line
    # item from a placed order makes the stored subtotals inconsistent and
    # corrupts finance/inventory history.
    can_delete = False
    # Base set of read-only fields for every order item (snapshot fields that
    # were captured at order time and must never be retroactively altered).
    #
    # inventory_mode records which ledger handled this line (legacy
    # Product.stock_quantity vs ingredient reservations).  Cancellation and
    # restoration select lines by this value, so changing it would settle the
    # order against the wrong ledger.  It is a placement-time snapshot and is
    # written only by the inventory coordinator.
    readonly_fields = [
        'product', 'product_name', 'category_name', 'packaging_eligible',
        # Per-unit packaging fee snapshot: a financial record of what the line
        # was charged. Read-only so an admin save can never re-price it or
        # write today's product fee onto a legacy line. Only order placement
        # (create_order_item) may set it.
        'packaging_fee_unit',
        'size', 'quantity', 'unit_price', 'subtotal', 'notes',
        'inventory_mode',
    ]

    def has_add_permission(self, request, obj=None):
        # Adding items to a placed order would make stored totals wrong.
        # New items can only be added through the POS / checkout flow, which
        # recalculates totals atomically.
        if obj is not None:
            return False
        return super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        # Line items on terminal orders are immutable records.
        if obj is not None and obj.status in _TERMINAL_STATUSES:
            return False
        return super().has_change_permission(request, obj)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    def get_urls(self):
        """Add the admin intermediate cancellation page URL."""
        from apps.orders import admin_views
        urls = super().get_urls()
        custom = [
            path(
                '<int:pk>/cancel/',
                self.admin_site.admin_view(admin_views.admin_cancel_order),
                name='orders_order_cancel',
            ),
        ]
        return custom + urls

    def cancel_order_link(self, obj):
        """Render a 'Cancel Order' action link for non-terminal active orders."""
        if obj and obj.status not in _TERMINAL_STATUSES:
            url = reverse('admin:orders_order_cancel', args=[obj.pk])
            return format_html(
                '<a class="button" href="{}" style="'
                'background:#dc3545;color:#fff;padding:4px 10px;'
                'border-radius:4px;text-decoration:none;font-size:0.85rem">'
                'Cancel Order</a>',
                url,
            )
        return '—'

    cancel_order_link.short_description = 'Cancel'

    list_display = ['order_number', 'customer_name', 'status', 'total', 'is_paid', 'created_at', 'cancel_order_link']
    list_filter = ['status', 'is_paid', 'order_type']
    search_fields = ['order_number', 'customer_name']
    inlines = [OrderItemInline]
    readonly_fields = _ORDER_READONLY_BASE

    def has_add_permission(self, request):
        """Orders must be created through checkout/POS and inventory placement."""
        return False

    # ── Deletion protection ───────────────────────────────────────────────────
    # The pre_delete signal on Order already raises ValidationError for every
    # hard-delete path (including bulk queryset.delete()).  These overrides
    # provide an earlier, friendlier rejection with a clear admin message
    # before any DB round-trip is attempted.

    def has_delete_permission(self, request, obj=None):
        """Orders cannot be deleted — cancel them instead."""
        return False

    def delete_model(self, request, obj):
        """Safety net: called by the change-page Delete button."""
        self.message_user(
            request,
            'Orders cannot be deleted. Cancel the order instead — '
            'cancelled orders remain fully traceable in finance, inventory, '
            'and order history.',
            level='error',
        )

    def delete_queryset(self, request, queryset):
        """Safety net: called by the list-view "Delete selected" action."""
        self.message_user(
            request,
            f'Cannot delete {queryset.count()} order(s). '
            'Orders are permanent financial records. '
            'Cancel individual orders instead.',
            level='error',
        )

    # ── Field-level write protection for terminal orders ──────────────────────

    def get_readonly_fields(self, request, obj=None):
        """Lock all fields once an order reaches a terminal state.

        Completed and cancelled orders are permanent records — every field
        on them (customer info, payment amounts, status, timestamps) is part
        of the financial audit trail and must not be editable after the fact.
        Active orders still allow status transitions via the normal workflow.
        """
        if obj is not None and obj.status in _TERMINAL_STATUSES:
            return _ORDER_READONLY_TERMINAL
        if obj is not None and obj.order_type == 'delivery':
            return list(_ORDER_READONLY_BASE) + [
                field for field in _DELIVERY_ADMIN_PROTECTED
                if field not in _ORDER_READONLY_BASE
            ]
        return _ORDER_READONLY_BASE

    def save_model(self, request, obj, form, change):
        """Enforce admin write protections in server-side save logic.

        Admin forms hide protected fields, but crafted POST data must also be
        rejected or neutralised here:

        * ``order_type`` is immutable for every order after creation.
        * An active delivery order cannot change payment, GCash, or financial
          fields.
        * Terminal orders cannot be modified at all.
        * A rejected status transition must not save other submitted edits.
        * Direct cancellation still requires the cancellation workflow.
        """
        if not change:
            super().save_model(request, obj, form, change)
            return

        new_status = obj.status

        try:
            with transaction.atomic():
                # Lock the existing Order row so we read the authoritative
                # status and no concurrent transition can race us.
                try:
                    locked = Order.objects.select_for_update().get(pk=obj.pk)
                except Order.DoesNotExist:
                    super().save_model(request, obj, form, change)
                    return

                # ── Order type is immutable after creation ────────────────
                # Check both the model object (direct save_model calls) and
                # raw POST data (a crafted form submission even though the
                # field is excluded from the admin form).
                posted_order_type = None
                if request.method == 'POST':
                    posted_order_type = request.POST.get('order_type')
                order_type_changed = (
                    obj.order_type != locked.order_type
                    or (
                        posted_order_type is not None
                        and posted_order_type != locked.order_type
                    )
                )
                if order_type_changed:
                    obj.order_type = locked.order_type
                    self.message_user(
                        request,
                        'Order type cannot be changed after an order is created. '
                        'No changes were saved.',
                        level='error',
                    )
                    return

                # ── Terminal orders are permanent records ─────────────────
                if locked.status in _TERMINAL_STATUSES:
                    self.message_user(
                        request,
                        'Completed and cancelled orders cannot be modified. '
                        'No changes were saved.',
                        level='error',
                    )
                    return

                # ── Protect active delivery payment and financial fields ──
                if locked.order_type == 'delivery':
                    protected_changed = False
                    for field in _DELIVERY_ADMIN_PROTECTED:
                        if field in ('cashier', 'gcash_verified_by'):
                            current = getattr(obj, f'{field}_id')
                            original = getattr(locked, f'{field}_id')
                            if current != original:
                                setattr(obj, f'{field}_id', original)
                                protected_changed = True
                        else:
                            current = getattr(obj, field)
                            original = getattr(locked, field)
                            if current != original:
                                setattr(obj, field, original)
                                protected_changed = True
                    if protected_changed:
                        self.message_user(
                            request,
                            'Delivery payment and financial fields cannot be '
                            'modified through the Admin form. The protected '
                            'fields were restored; other permitted edits were '
                            'saved.',
                            level='error',
                        )

                original_status = locked.status

                # No status change — save permitted edits (protected fields
                # have already been restored to their locked values).
                if original_status == new_status:
                    super().save_model(request, obj, form, change)
                    return

                # ── Block direct cancellation (do not save any other edits) ──
                if new_status == 'cancelled' and original_status != 'cancelled':
                    self.message_user(
                        request,
                        'Direct cancellation is not permitted from the Admin change '
                        'form.  Use the "Cancel Order" button to open the cancellation '
                        'workflow, which collects the required disposition data. '
                        'No changes were saved.',
                        level='error',
                    )
                    return

                # ── Validate non-cancel transition ────────────────────────
                try:
                    validate_status_transition(original_status, new_status, order=locked)
                except ValueError as e:
                    self.message_user(
                        request,
                        f'Status change blocked: {e} The status was not changed '
                        'and no other changes were saved.',
                        level='error',
                    )
                    return

                # ── Call coordinator before saving ────────────────────────
                # Phase 5B-3: no-op for non-cancel.  Phase 6B will add
                # consumption on preparing → ready.
                from apps.orders.services import on_status_changed
                on_status_changed(obj.pk, new_status, actor=request.user)

                super().save_model(request, obj, form, change)

        except Exception as e:
            self.message_user(
                request,
                f'Status change failed due to an inventory error: {e} '
                'The status was not changed.',
                level='error',
            )


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    list_display = ['session_key', 'item_count', 'total', 'created_at']
