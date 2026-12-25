"""
Order views - Cart, Checkout, Order management for cashier/admin
"""
import json
import logging
import secrets
import time
from datetime import timedelta

from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_POST, require_GET
from django.utils import timezone
from django.db import connection, transaction, IntegrityError, OperationalError
from django.db.models import Count, Q, Max
from django.core.paginator import Paginator
from decimal import Decimal, InvalidOperation
from .models import (
    Order,
    OrderItem,
    Cart,
    CartItem,
    DeliveryZone,
    DeliveryQuotation,
    CustomerOrderCancellation,
)
from .forms import CheckoutForm, DeliveryZoneForm, DeliveryQuotationForm
from apps.menu.models import Category, Product
from apps.customers.models import CustomerAddress
from apps.accounts.decorators import (
    cashier_or_admin_required,
    admin_required,
    poll_staff_required,
)
from .polling import (
    BATCH_SIZE,
    CursorError,
    KIND_PAGE,
    KIND_WATERMARK,
    MAX_BATCHES,
    OVERLAP_SECONDS,
    PAGE_RENDER_WINDOW_SECONDS,
    advance_watermark,
    decode_cursor,
    encode_page_cursor,
    encode_watermark,
    fetch_batch,
    parse_page_timestamp,
    serialize_row,
)
from apps.orders.services import (
    validate_status_transition,
    calculate_packaging_fee,
    calculate_packaging_fee_for_items,
    create_order_item,
    place_order_inventory,
    on_status_changed,
    DispositionRequired,
    VALID_TRANSITIONS,
    get_approved_quotation,
    get_active_quotation,
    delivery_confirmation_error,
    delivery_financial_breakdown_error,
    delivery_quotation_total_error,
    cod_collection_error,
    cod_collection_matches_order,
    record_cod_collection,
)
from apps.audit.services import log_action

# ── Anonymous order rate limiting ─────────────────────────────────────────────
# Session key under which the sliding-window counter is stored.
# Format: {'timestamps': [epoch_float, ...]}  — list of successful order
# creation times within the current window.  Stored in the Django session so
# it persists across processes (PostgreSQL-backed session store on Render) and
# is automatically scoped to one browser session.
_ORDER_RATE_SESSION_KEY = 'order_rate_timestamps'


def _check_order_rate_limit(request):
    """Return (allowed: bool, wait_seconds: int).

    Reads ORDER_RATE_LIMIT (max orders) and ORDER_RATE_WINDOW (seconds) from
    Django settings.  Only timestamps of *successfully created* orders within
    the current sliding window are counted — failed validation attempts never
    consume quota.

    The counter is session-stored, which is appropriate for anonymous customers
    and compatible with multi-worker deployments (sessions are PostgreSQL-backed
    on Render).  We accept a small race window for truly simultaneous requests
    from the same session (an extremely rare edge case for a physical café); a
    database-level solution would add significant complexity for negligible
    practical benefit at this scale.
    """
    limit = getattr(settings, 'ORDER_RATE_LIMIT', 3)
    window = getattr(settings, 'ORDER_RATE_WINDOW', 600)
    now = time.time()
    cutoff = now - window

    timestamps = request.session.get(_ORDER_RATE_SESSION_KEY, [])
    # Prune timestamps that are outside the current window.
    timestamps = [t for t in timestamps if t > cutoff]

    if len(timestamps) >= limit:
        oldest = min(timestamps)
        wait = int(oldest + window - now) + 1  # +1 so display is never 0
        return False, max(wait, 1)

    return True, 0


def _record_order_created(request):
    """Append the current timestamp to the session's order rate counter.

    Called exactly once per *successfully created* order so that failed
    checkouts (validation errors, stock issues, etc.) do not penalise the
    customer.
    """
    window = getattr(settings, 'ORDER_RATE_WINDOW', 600)
    now = time.time()
    cutoff = now - window

    timestamps = request.session.get(_ORDER_RATE_SESSION_KEY, [])
    timestamps = [t for t in timestamps if t > cutoff]  # prune expired
    timestamps.append(now)
    request.session[_ORDER_RATE_SESSION_KEY] = timestamps

logger = logging.getLogger(__name__)


# ========== CART VIEWS ==========

def get_or_create_cart(request):
    """Get or create cart for current session"""
    if not request.session.session_key:
        request.session.create()
    from apps.orders.cart import retry_pending_guest_cart_recovery
    retry_pending_guest_cart_recovery(request)
    cart, _ = Cart.objects.get_or_create(session_key=request.session.session_key)
    return cart


def cart_view(request):
    cart = get_or_create_cart(request)
    items = cart.cart_items.select_related('product').all()

    # Refresh every CartItem against live product data on each cart page load.
    # This ensures the cart is self-consistent before the customer reviews it:
    # - Inactive / unavailable products are removed immediately.
    # - Items whose requested quantity exceeds current stock are capped.
    # - unit_price is refreshed so the displayed subtotals are current.
    # None of these changes affect historical orders — they only update the
    # temporary CartItem rows in the session's cart.
    for item in items:
        product = item.product
        if not product.is_active or not product.is_available:
            item.delete()
            continue
        changed = False
        live_price = product.get_price_for_size(item.size)
        if live_price is None:
            # The product no longer prices this size (e.g. a beverage's Small
            # price was cleared). The size is unavailable, and unit_price is
            # NOT NULL, so the stale line cannot stay in the cart.
            item.delete()
            continue
        if item.unit_price != live_price:
            item.unit_price = live_price
            changed = True
        # Phase 8B (Rev 3 §E.3b): availability from the centralized service.
        # Legacy products: units == stock_quantity (identical behaviour).
        # Ingredient products: units derive from the approved recipe and the
        # available ingredient/packaging stock; an incomplete configuration
        # means the line cannot be ordered and is removed.
        from apps.inventory.services import get_available_units  # noqa: E402
        availability = get_available_units(product, item.size, None)
        if not availability.configuration_complete or availability.units <= 0:
            item.delete()
            continue
        if item.quantity > availability.units:
            item.quantity = availability.units
            changed = True
        if changed:
            item.save(update_fields=['quantity', 'unit_price'])

    # Re-fetch after modifications so the template sees the updated data.
    items = cart.cart_items.select_related('product').all()
    return render(request, 'orders/cart.html', {'cart': cart, 'items': items})


@require_POST
def add_to_cart(request, product_id):
    # Inactive (deactivated) or unavailable products are not sellable.
    product = get_object_or_404(Product.objects.sellable(), pk=product_id)
    cart = get_or_create_cart(request)
    size = request.POST.get('size', 'none')
    try:
        quantity = int(request.POST.get('quantity', 1))
    except (TypeError, ValueError):
        quantity = 1
    quantity = max(quantity, 1)
    unit_price = product.get_price_for_size(size)

    def _reject(message):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': message})
        messages.error(request, message)
        return redirect('menu:index')

    # A size the product does not price must never reach the cart: the menu
    # hides it, but a crafted/stale POST could otherwise request it. Beverages
    # without a Small price have no 'none' (Regular) size.
    from apps.menu.views import configured_sizes_for_product  # noqa: E402
    if size not in configured_sizes_for_product(product):
        return _reject(f'{product.name} is not available in that size.')

    # Server-side availability guard (the menu already disables the button,
    # but a stale page or a direct request must never add an unorderable
    # product). The check here is a pre-check only -- checkout re-validates
    # against live availability inside its transaction, and the placement
    # reservation remains the final authority.
    #
    # Phase 8B (Rev 3 §E.3b): centralized availability. Legacy products:
    # units == stock_quantity (identical behaviour). Ingredient products:
    # units derive from the approved recipe and available ingredient/
    # packaging stock, for the SELECTED size; order_type=None applies the
    # most restrictive applicable plan because the cart stage has no order
    # type yet. An incomplete configuration means the product is currently
    # unsellable — reported to the customer without internal details.
    from apps.inventory.services import get_available_units  # noqa: E402
    availability = get_available_units(product, size, None)
    if not availability.configuration_complete:
        return _reject(
            f'{product.name} is currently unavailable and cannot be added '
            'to your cart.'
        )
    if availability.units <= 0:
        return _reject(
            f'{product.name} is out of stock and cannot be added to your cart.'
        )
    if quantity > availability.units:
        return _reject(
            f'Only {availability.units} {product.name} left in stock. '
            'Please adjust the quantity.'
        )

    cart_item, created = CartItem.objects.get_or_create(
        cart=cart,
        product=product,
        size=size,
        defaults={'quantity': quantity, 'unit_price': unit_price}
    )

    if not created:
        cart_item.quantity += quantity
        cart_item.save()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'cart_count': cart.item_count,
            'message': f'{product.name} added to cart!'
        })
    messages.success(request, f'{product.name} added to cart!')
    return redirect('orders:cart')


@require_POST
def update_cart(request, item_id):
    # Ownership check: only fetch the CartItem if it belongs to the current
    # session's cart.  A CartItem from another session resolves to 404 so
    # the response is identical to "item not found" — no information leak.
    cart = get_or_create_cart(request)
    item = get_object_or_404(CartItem, pk=item_id, cart=cart)

    def _response(**extra):
        data = {
            'success': True,
            'cart_total': float(cart.total),
            'cart_count': cart.item_count,
        }
        data.update(extra)
        return JsonResponse(data)

    try:
        quantity = int(request.POST.get('quantity', 1))
    except (TypeError, ValueError):
        quantity = 1

    if quantity <= 0:
        item.delete()
        return _response(removed=True, quantity=0, item_subtotal=0)

    product = item.product
    # Items whose product is no longer sellable (deactivated / marked
    # unavailable) are dropped with a notice, matching checkout.
    if not product.is_active or not product.is_available:
        name = product.name
        item.delete()
        return _response(
            removed=True, quantity=0, item_subtotal=0,
            message=f'{name} is no longer available and was removed from your cart.',
        )
    # Phase 8B (Rev 3 §E.3b): centralized availability. Out-of-stock items
    # (zero units, or a configuration that is no longer complete) cannot be
    # ordered; remove them instead of leaving a dead row that would fail
    # checkout. Legacy products: units == stock_quantity (identical
    # behaviour).
    from apps.inventory.services import get_available_units  # noqa: E402
    availability = get_available_units(product, item.size, None)
    if not availability.configuration_complete or availability.units <= 0:
        name = product.name
        item.delete()
        return _response(
            removed=True, quantity=0, item_subtotal=0,
            message=f'{name} is out of stock and was removed from your cart.',
        )
    # Cap the quantity at what is actually available, telling the customer
    # instead of silently changing their order.
    capped = min(quantity, availability.units)
    # Refresh the unit price from the current product price so the cart
    # always displays the up-to-date price and checkout uses the correct
    # value.  The price is authoritative at the DB level, not from the
    # browser.
    item.quantity = capped
    item.unit_price = product.get_price_for_size(item.size)
    item.save()
    message = None
    if capped < quantity:
        message = (
            f'Only {availability.units} {product.name} left in stock. '
            'Quantity adjusted.'
        )
    return _response(
        quantity=capped,
        item_subtotal=float(item.subtotal),
        message=message,
    )


@require_POST
def remove_from_cart(request, item_id):
    # Ownership check: only delete the CartItem if it belongs to the current
    # session's cart.  Items from other sessions resolve to 404.
    cart = get_or_create_cart(request)
    item = get_object_or_404(CartItem, pk=item_id, cart=cart)
    item.delete()
    return JsonResponse({
        'success': True,
        'cart_total': float(cart.total),
        'cart_count': cart.item_count
    })


@require_POST
def clear_cart(request):
    """Remove all items from the current session's cart in one operation.

    Used by the "Clear cart" button on the cart page.  Returns JSON when
    called via AJAX, otherwise redirects to the menu so the customer can
    start a fresh order.
    """
    cart = get_or_create_cart(request)
    cart.cart_items.all().delete()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'cart_count': 0})
    messages.info(request, 'Your cart has been cleared.')
    return redirect('menu:index')


def _get_saved_addresses(user):
    """Return a list of CustomerAddress objects for a verified customer account.

    Returns an empty list for guests, staff, and any user that is not an
    active customer account.  The list is ordered so that the default address
    comes first, making it easy for the template to pre-select it.
    """
    if not (user.is_authenticated and user.is_customer_account):
        return []
    return list(
        CustomerAddress.objects
        .filter(user=user)
        .order_by('-is_default', '-updated_at', 'pk')
    )


def checkout_view(request):
    cart = get_or_create_cart(request)

    # Duplicate-order protection: the checkout form carries a request_token
    # (rendered from this view). Replaying an already-placed order -- a
    # double-click, a retry after a lost response -- returns the original
    # order's success page instead of creating a duplicate. Checked before
    # the empty-cart redirect, because the first submission already cleared
    # the cart.
    posted_token = request.POST.get('request_token') if request.method == 'POST' else None
    if posted_token:
        duplicate = Order.objects.filter(request_token=posted_token).first()
        if duplicate:
            request.session['last_order_id'] = duplicate.pk
            # Payment-first: awaiting_payment orders → payment waiting page.
            if duplicate.status == 'awaiting_payment':
                return redirect('orders:payment_waiting', tracking_token=duplicate.tracking_token)
            # Already past payment → tracker.
            if duplicate.status not in ('cancelled',):
                return redirect('orders:order_tracker', tracking_token=duplicate.tracking_token)
            return redirect('orders:order_success', pk=duplicate.pk)

    items = cart.cart_items.select_related('product__category').all()

    if not items:
        messages.warning(request, 'Your cart is empty!')
        return redirect('menu:index')

    # Stable per-checkout token: generated once and kept while the form is
    # being filled in or fixed (nothing is created until a successful POST),
    # so a re-submit after a validation error reuses the same key. The
    # session copy is consumed once an order is actually created.
    if 'checkout_request_token' not in request.session:
        request.session['checkout_request_token'] = secrets.token_urlsafe(32)
    request_token = posted_token or request.session['checkout_request_token']

    if request.method == 'POST':
        form = CheckoutForm(request.POST)
        if form.is_valid():
            # Items that are no longer sellable (deactivated, marked
            # unavailable, or out of stock) are dropped with a clear notice
            # so the customer can review the remaining cart before checking
            # out -- an unorderable product must never end up in an order.
            # Phase 8B (Rev 3 §E.3b): the legacy stock_quantity=0 clause is
            # deliberately NOT applied here — ingredient-tracked products'
            # sellability derives from the availability function (checked
            # per line in the loop below), never from the frozen legacy
            # stock field.
            unorderable_items = items.filter(
                Q(product__is_active=False)
                | Q(product__is_available=False)
            )
            if unorderable_items.exists():
                unorderable_items.delete()
                messages.warning(
                    request,
                    'Some items in your cart are no longer available '
                    'and were removed.',
                )
                return redirect('orders:cart')

            # Quantity-over-stock check: if any item's requested quantity
            # exceeds the current available stock (but stock is still > 0),
            # cap the CartItem quantity to what is available and bounce the
            # customer back to the cart to review the change before placing
            # the order.  This replaces the previous silent cap inside the
            # atomic block — customers deserve to see a clear message before
            # their order quantity is reduced.
            adjusted_items = []
            for cart_item in items:
                # Phase 8B (Rev 3 §E.3b): centralized availability. The
                # checkout stage knows the order type — pass it through.
                from apps.inventory.services import get_available_units  # noqa: E402
                availability = get_available_units(
                    cart_item.product, cart_item.size,
                    form.cleaned_data['order_type'],
                )
                available = availability.units
                if not availability.configuration_complete:
                    available = 0
                if cart_item.quantity > available:
                    cart_item.quantity = available
                    cart_item.unit_price = cart_item.product.get_price_for_size(cart_item.size)
                    cart_item.save(update_fields=['quantity', 'unit_price'])
                    adjusted_items.append(cart_item.product.name)

            if adjusted_items:
                names = ', '.join(adjusted_items)
                messages.warning(
                    request,
                    f'Stock has changed for: {names}. '
                    'Quantities have been updated — please review your cart '
                    'before placing your order.',
                )
                return redirect('orders:cart')

            # Create the order, its items, the totals and the stock deduction
            # in ONE transaction: if any step fails (e.g. insufficient stock)
            # everything rolls back, so a failed checkout can never leave a
            # half-created order, a partial deduction or an inventory log
            # without the matching order.
            #
            # Rate-limit check: enforce the per-session order limit BEFORE
            # attempting to create anything.  This sits here (after all
            # cart-validation bounces) so that failed validation attempts
            # (empty cart, unavailable products, quantity adjustments) never
            # consume quota — only a genuine new-order attempt does.
            # The idempotency check above already short-circuits replays of
            # an already-created order, so those never reach this point.
            rate_allowed, rate_wait = _check_order_rate_limit(request)
            if not rate_allowed:
                wait_minutes = (rate_wait + 59) // 60  # ceil to whole minutes
                messages.error(
                    request,
                    f"You've reached the ordering limit. "
                    f"Please wait about {wait_minutes} minute"
                    f"{'s' if wait_minutes != 1 else ''} before placing "
                    "another order.",
                )
                # Do not clear the cart — the customer's items are preserved
                # so they can retry once the window expires.
                return render(request, 'orders/checkout.html', {
                    'cart': cart,
                    'items': items,
                    'form': form,
                    'request_token': request_token,
                    'saved_addresses': _get_saved_addresses(request.user),
                })

            try:
                with transaction.atomic():
                    # ── Phase 3: resolve saved address ──────────────────────
                    # Only authenticated customers may use a saved address.
                    # If the PK is submitted but not found under request.user,
                    # it means the address is deleted, stale, or belongs to
                    # another customer. All three cases are treated identically:
                    # fall back to the manual form fields.
                    # We re-read from the database (not the client's submitted
                    # text values) so the order snapshot reflects the
                    # server-authoritative address data.
                    resolved_address = None
                    addr_id = form.cleaned_data.get('saved_address_id')
                    if (
                        addr_id
                        and request.user.is_authenticated
                        and request.user.is_customer_account
                    ):
                        try:
                            resolved_address = CustomerAddress.objects.get(
                                pk=addr_id,
                                user=request.user,
                            )
                        except CustomerAddress.DoesNotExist:
                            # Address gone or cross-customer attempt — the
                            # form already required delivery fields (manual
                            # entry validation still ran), so we raise a
                            # descriptive error and let the customer retry.
                            raise ValueError(
                                'The selected delivery address is no longer '
                                'available. Please select another address or '
                                'enter your delivery details manually.'
                            )

                    # Determine the delivery field values for the Order
                    # snapshot.  When a saved address was successfully
                    # resolved, its database values are used; otherwise the
                    # validated form fields are used.
                    is_delivery = form.cleaned_data.get('order_type') == 'delivery'
                    if resolved_address is not None and is_delivery:
                        snap_phone    = resolved_address.mobile_number
                        snap_address  = resolved_address.delivery_address
                        snap_barangay = resolved_address.barangay
                        snap_landmark = resolved_address.landmark
                    else:
                        snap_phone    = form.cleaned_data.get('customer_phone', '')
                        snap_address  = form.cleaned_data.get('delivery_address', '')
                        snap_barangay = form.cleaned_data.get('barangay', '')
                        snap_landmark = form.cleaned_data.get('landmark', '')

                    # Ownership: only an active, non-staff customer account
                    # owns the order. Guests and staff accounts stay unowned.
                    order_customer = (
                        request.user
                        if (
                            request.user.is_authenticated
                            and request.user.is_customer_account
                        )
                        else None
                    )
                    order = Order.objects.create(
                        customer=order_customer,
                        customer_name=form.cleaned_data['customer_name'],
                        customer_phone=snap_phone,
                        delivery_address=snap_address,
                        barangay=snap_barangay,
                        landmark=snap_landmark,
                        table_number=form.cleaned_data.get('table_number', ''),
                        order_type=form.cleaned_data['order_type'],
                        notes=form.cleaned_data.get('notes', ''),
                        request_token=request_token,
                        # Payment-first flow: customer orders start in
                        # awaiting_payment. Confirming payment moves them
                        # straight to preparing in one step.
                        status='awaiting_payment',
                        # Store the chosen payment method at order creation so
                        # the payment_waiting page can show the correct flow.
                        payment_method=form.cleaned_data.get('payment_method', 'cash'),
                    )

                    # Add items — all prices and quantities are validated
                    # against the live database values inside this transaction
                    # so no browser-supplied or stale value can influence the
                    # final order total.
                    for cart_item in items:
                        product = cart_item.product

                        # ── Final per-item validation (inside the transaction) ──────
                        # These checks run AFTER acquiring the order row so that any
                        # race between the outer pre-flight filter and here is caught
                        # atomically.  A ValueError rolls back the entire transaction:
                        # no order, no items, no stock change, no log row.

                        # 1. Quantity must be positive — guards against a CartItem
                        #    whose quantity was set to 0 by a concurrent update_cart
                        #    call or direct manipulation after the pre-flight checks.
                        if cart_item.quantity <= 0:
                            raise ValueError(
                                f'Invalid quantity ({cart_item.quantity}) for '
                                f'"{product.name}". Please review your cart.'
                            )

                        # 2. Re-validate product status inside the transaction.
                        #    The coordinator (place_order_inventory) will
                        #    acquire Product row locks in ascending pk order
                        #    below, so we use a plain .get() here rather than
                        #    select_for_update() to avoid acquiring per-item
                        #    locks in cart-iteration order (U3 deadlock risk).
                        #    The final authoritative stock check runs under
                        #    the coordinator's ordered lock.
                        live_product = (
                            Product.objects
                            .select_related('category')
                            .get(pk=product.pk)
                        )
                        if not live_product.is_active:
                            raise ValueError(
                                f'"{live_product.name}" is no longer available '
                                '(product deactivated). Please remove it from your cart.'
                            )
                        if not live_product.is_available:
                            raise ValueError(
                                f'"{live_product.name}" is currently unavailable. '
                                'Please remove it from your cart.'
                            )
                        # Phase 8B (Rev 3 §E.3b): centralized availability.
                        # Read-only — acquires no additional locks, so the
                        # existing lock order (order row held; product rows
                        # to be locked by the coordinator in ascending order)
                        # is unchanged. For legacy products units ==
                        # stock_quantity (identical behaviour); for
                        # ingredient products units derive from the approved
                        # recipe and the available ingredient/packaging
                        # stock. The placement reservation remains the final
                        # authoritative inventory authority.
                        from apps.inventory.services import (  # noqa: E402
                            get_available_units,
                        )
                        availability = get_available_units(
                            live_product, cart_item.size,
                            form.cleaned_data['order_type'],
                        )
                        if not availability.configuration_complete:
                            raise ValueError(
                                f'"{live_product.name}" is temporarily '
                                'unavailable. Please remove it from your cart.'
                            )
                        if availability.units < cart_item.quantity:
                            raise ValueError(
                                f'Only {availability.units} {live_product.name} '
                                'left in stock. Please remove some of it from '
                                'your cart.'
                            )

                        # 3. Validate the size value is a known choice so that a
                        #    tampered CartItem cannot inject an arbitrary string.
                        valid_sizes = {k for k, _ in cart_item.SIZE_CHOICES}
                        if cart_item.size not in valid_sizes:
                            raise ValueError(
                                f'Invalid size "{cart_item.size}" for '
                                f'"{live_product.name}".'
                            )
                        # The product must still price this size (e.g. a
                        # beverage's Small price was cleared while the item
                        # sat in the cart).
                        from apps.menu.views import configured_sizes_for_product  # noqa: E402
                        if cart_item.size not in configured_sizes_for_product(
                                live_product):
                            raise ValueError(
                                f'Size "{cart_item.size}" is no longer '
                                f'available for "{live_product.name}".'
                            )

                        # Authoritative price: always read from the live product
                        # record, never from the CartItem or the POST body.
                        current_price = live_product.get_price_for_size(cart_item.size)
                        if current_price != cart_item.unit_price:
                            cart_item.unit_price = current_price
                            cart_item.save(update_fields=['unit_price'])

                        create_order_item(
                            order=order,
                            product=live_product,
                            size=cart_item.size,
                            quantity=cart_item.quantity,
                        )

                    order.calculate_total()

                    # Phase 5A Stage B: call the coordinator instead of the
                    # legacy-only deduction helper.  place_order_inventory()
                    # acquires Product locks in ascending pk order (level 2,
                    # one ordered SELECT FOR UPDATE), snapshots inventory_mode
                    # on every line, and routes each line to the correct ledger.
                    # ValueError / RecipeIncompleteError propagate to the outer
                    # except-ValueError handler exactly as before.
                    place_order_inventory(order.pk, actor=None)

                    # Clear cart
                    cart.cart_items.all().delete()

                    # Broadcast new_order AFTER totals are set and the
                    # transaction is fully committed, so the cashier dashboard
                    # always sees the correct total (not 0.00).
                    # on_commit() defers the call until the outer
                    # transaction.atomic() block commits successfully — if
                    # anything rolls back, the broadcast is never sent.
                    def _broadcast_new_order():
                        from apps.realtime.broker import publish as rt_publish
                        rt_publish('new_order', {
                            'order_id':       order.pk,
                            'order_number':   order.order_number,
                            'queue_number':   order.queue_number,
                            'customer_name':  order.customer_name,
                            'order_type':     order.get_order_type_display(),
                            'total':          float(order.total),
                            'item_count':     order.items.count(),
                            'status':         order.status,
                            'status_display': order.get_status_display(),
                            'is_paid':        order.is_paid,
                            'created_at':     order.created_at.isoformat(),
                            'request_token':  order.request_token,
                        })
                    transaction.on_commit(_broadcast_new_order)
            except ValueError as e:
                # The atomic block above was rolled back: no order, no items,
                # no stock change and no inventory log were persisted.
                messages.error(request, str(e))
                return redirect('orders:cart')
            except IntegrityError:
                # A concurrent duplicate slipped past the token lookup: the
                # unique request_token (or order_number) constraint rejected
                # the INSERT. Serve the original order when the token
                # identifies one; otherwise surface a friendly error.
                duplicate = (
                    Order.objects.filter(request_token=request_token).first()
                    if request_token else None
                )
                if duplicate:
                    request.session['last_order_id'] = duplicate.pk
                    if duplicate.status == 'awaiting_payment':
                        return redirect('orders:payment_waiting', tracking_token=duplicate.tracking_token)
                    if duplicate.status not in ('cancelled',):
                        return redirect('orders:order_tracker', tracking_token=duplicate.tracking_token)
                    return redirect('orders:order_success', pk=duplicate.pk)
                messages.error(
                    request, 'Order could not be created. Please try again.',
                )
                return redirect('orders:cart')
            except Exception:
                # Unexpected server-side failure (e.g. database unreachable,
                # programming error).  The transaction.atomic() context manager
                # already rolled back everything, so no partial order exists.
                # Log the full traceback for the server operator, but show the
                # customer only a generic, friendly message — no internal
                # details are exposed.
                logger.exception(
                    'Unexpected error during checkout for session %s',
                    request.session.session_key or 'unknown',
                )
                messages.error(
                    request,
                    'Something went wrong and your order could not be placed. '
                    'Your cart has been preserved — please try again. '
                    'If the problem continues, please let a staff member know.',
                )
                return redirect('orders:cart')

            request.session['last_order_id'] = order.pk
            # Record this successful order creation in the rate-limit counter.
            # This is called only on the genuine success path — failed
            # checkouts, stock rejections, and idempotency replays never
            # reach this line, so they never consume quota.
            _record_order_created(request)
            request.session.pop('checkout_request_token', None)
            # Payment-first flow: send the customer to the payment-waiting
            # page rather than the "Order Received" success page.  The
            # success page is only shown after staff confirms payment AND
            # accepts the order.
            return redirect('orders:payment_waiting', tracking_token=order.tracking_token)
    else:
        form = CheckoutForm()

    return render(request, 'orders/checkout.html', {
        'cart': cart, 'items': items, 'form': form,
        'request_token': request_token,
        'saved_addresses': _get_saved_addresses(request.user),
    })


def order_success(request, pk):
    # Ownership check: only the session that placed this order may view its
    # success page.  The checkout view stores the pk in session['last_order_id']
    # immediately before redirecting here; staff views that redirect to a
    # success page do the same.  Any request whose session does not contain
    # the matching pk receives a 404 — identical to "order not found" so the
    # response leaks no information about whether that pk exists at all.
    if request.session.get('last_order_id') != pk:
        raise Http404
    order = get_object_or_404(
        Order.objects.only(
            'order_number', 'customer_name', 'table_number',
            'order_type', 'total', 'subtotal', 'packaging_fee',
             'discount', 'queue_number', 'status', 'tracking_token',
        ),
        pk=pk,
    )
    # Pre-fetch items using only the snapshot fields the template reads.
    # order.items.all() in the template would hit the DB every time;
    # passing a pre-evaluated queryset avoids that extra round-trip.
    items = order.items.only(
        'product_name', 'size', 'quantity', 'unit_price', 'subtotal',
    )
    return render(request, 'orders/order_success.html', {
        'order': order,
        'items': items,
    })


def payment_waiting(request, tracking_token):
    """Customer-facing payment-waiting page.

    Shown immediately after checkout.  The page covers:
      - Cash orders: "Go to the cashier" instructions
      - GCash orders: owner GCash info + reference submission form
      - After payment confirmed: "Order Received" overlay

    Access is gated by the cryptographically random tracking_token.

    The URL carries that bearer token, so the page is marked no-store: no
    browser, proxy, or CDN may retain a customer's order or GCash details.
    """
    try:
        order = get_object_or_404(
            Order.objects.only(
                'order_number', 'queue_number', 'customer_name',
                'order_type', 'table_number', 'total', 'subtotal',
                'packaging_fee', 'delivery_fee', 'status', 'is_paid',
                'tracking_token', 'payment_method', 'gcash_status',
                'delivery_confirmed_at', 'created_at',
            ),
            tracking_token=tracking_token,
        )
    except Http404:
        return _token_not_found(request)
    items = order.items.only(
        'product_name', 'size', 'quantity', 'unit_price', 'subtotal',
    )
    from apps.dashboard.models import GCashSettings
    gcash_settings = GCashSettings.get_settings() if order.payment_method == 'gcash' else None
    from .forms import GCashSubmissionForm
    quotations = []
    current_quotation = None
    approved_quotation = None
    if order.order_type == 'delivery':
        quotations = list(order.quotations.order_by('version'))
        approved_quotation = next(
            (q for q in reversed(quotations) if q.status == 'approved'), None,
        )
        current_quotation = get_active_quotation(order)
        if current_quotation is None and quotations:
            current_quotation = quotations[-1]
    gcash_allowed = (
        order.order_type != 'delivery'
        or approved_quotation is not None
    )
    gcash_form = GCashSubmissionForm() if (
        order.payment_method == 'gcash'
        and order.gcash_status in ('none', 'rejected')
        and not order.is_paid
        and order.status == 'awaiting_payment'
        and gcash_allowed
    ) else None
    return _no_store(render(request, 'orders/payment_waiting.html', {
        'order': order,
        'items': items,
        'gcash_settings': gcash_settings,
        'gcash_form': gcash_form,
        'quotations': quotations,
        'current_quotation': current_quotation,
        'approved_quotation': approved_quotation,
        'gcash_allowed': gcash_allowed,
    }))


def api_payment_waiting_status(request, tracking_token):
    """AJAX/polling endpoint for the payment-waiting page.

    Returns the order's current status and payment state so the waiting
    page can update without a full page reload.  Only the fields needed
    by the waiting page are returned — no payment amounts or cashier info.
    """
    try:
        order = Order.objects        .only(
            'order_number', 'queue_number', 'customer_name',
            'order_type', 'status', 'is_paid', 'tracking_token',
            'payment_method', 'gcash_status', 'gcash_notes',
            'total', 'delivery_fee', 'delivery_confirmed_at',
        ).get(tracking_token=tracking_token)
    except Order.DoesNotExist:
        return _poll_json({'error': 'Order not found'}, status=404)

    # gcash_notes is written only by the staff rejection flow and is already
    # rendered to the customer on the waiting page. Expose it only for a
    # rejected GCash payment so an unrelated note can never leak, and never
    # for a paid order.
    gcash_rejection_note = ''
    if (
        order.payment_method == 'gcash'
        and order.gcash_status == 'rejected'
        and not order.is_paid
    ):
        gcash_rejection_note = order.gcash_notes or ''

    latest_quotation = order.quotations.order_by('-version').first()
    return _poll_json({
        'order_number':      order.order_number,
        'queue_number':      order.queue_number,
        'status':            order.status,
        'status_display':    order.get_status_display(),
        'is_paid':           order.is_paid,
        'payment_method':    order.payment_method,
        'gcash_status':      order.gcash_status,
        'order_type':        order.order_type,
        'total':             str(order.total),
        'delivery_fee':      str(order.delivery_fee),
        'delivery_confirmed': order.delivery_confirmed_at is not None,
        'quotation_status':  latest_quotation.status if latest_quotation else '',
        'quotation_version': latest_quotation.version if latest_quotation else None,
        'quotation_fee':     (
            str(latest_quotation.quoted_fee) if latest_quotation else '0'
        ),
        # Customer-visible rejection reason (empty unless rejected).
        'gcash_notes':       gcash_rejection_note,
        # True once the order has entered preparation (or beyond).
        'order_accepted':    order.status not in ('awaiting_payment', 'cancelled'),
        'is_cancelled':      order.status == 'cancelled',
        'tracker_url':       f'/orders/track/{order.tracking_token}/',
        'quotation_url':     f'/orders/track/{order.tracking_token}/quotation/',
    })


# ── GCash customer submission ─────────────────────────────────────────────────

def _gcash_submission_unavailable_reason(order):
    """Reason a locked order can no longer accept a GCash submission.

    Called under ``select_for_update()`` so a cancellation, payment, or
    payment-method change that happened while the request waited for the lock
    is rejected instead of writing a submission onto a stale order. Returns
    ``None`` when the submission may proceed.
    """
    if order.is_paid:
        return 'This order has already been paid.'
    if order.payment_method != 'gcash':
        return 'This order is not a GCash order.'
    if order.status != 'awaiting_payment':
        return (
            'Cannot submit payment: this order is '
            f'{order.get_status_display().lower()}.'
        )
    if order.order_type == 'delivery':
        approved = get_approved_quotation(order)
        if approved is None:
            return (
                'Please accept your delivery quotation before submitting '
                'GCash payment.'
            )
        if order.delivery_fee != approved.quoted_fee:
            return (
                'The delivery fee is not yet updated from the approved '
                'quotation. Please contact staff.'
            )
    return None


@require_POST
def submit_gcash_payment(request, tracking_token):
    """Customer submits their GCash reference number and optional proof.

    Access is gated by the cryptographically random tracking_token — the same
    mechanism used for the payment_waiting page and api_track_order.  No login
    required (anonymous customers).

    CRITICAL: This view NEVER sets is_paid=True.  It only stores the customer's
    submission data and updates gcash_status to 'pending'.  Staff must explicitly
    verify the payment via verify_gcash_payment.
    """
    # ── Fast read-only guard checks (no lock, no transaction) ─────────────
    # Validate the token and basic eligibility before doing any form parsing
    # or file processing, so invalid requests are rejected cheaply.
    order = get_object_or_404(Order, tracking_token=tracking_token)

    if order.payment_method != 'gcash':
        return JsonResponse({'success': False, 'error': 'This order is not a GCash order.'}, status=400)

    if order.is_paid:
        return JsonResponse({'success': False, 'error': 'This order has already been paid.'}, status=400)

    if order.status in ('cancelled', 'completed'):
        return JsonResponse({
            'success': False,
            'error': f'Cannot submit payment: this order has been {order.get_status_display().lower()}.',
        }, status=400)

    if order.status != 'awaiting_payment':
        return JsonResponse({
            'success': False,
            'error': 'Payment cannot be submitted for this order at this stage.',
        }, status=400)

    if order.order_type == 'delivery':
        approved = get_approved_quotation(order)
        if approved is None:
            return JsonResponse({
                'success': False,
                'error': (
                    'Please accept your delivery quotation before submitting '
                    'GCash payment.'
                ),
            }, status=400)
        if order.delivery_fee != approved.quoted_fee:
            return JsonResponse({
                'success': False,
                'error': (
                    'The delivery fee is not updated from the approved '
                    'quotation yet.'
                ),
            }, status=400)

    # Idempotent: already submitted and pending — tell the customer without re-writing.
    if order.gcash_status == 'pending':
        return JsonResponse({
            'success': True,
            'already_submitted': True,
            'message': 'Your payment is already submitted and waiting for verification.',
            'gcash_status': 'pending',
        })

    if order.gcash_status == 'verified':
        return JsonResponse({'success': False, 'error': 'This payment has already been verified.'}, status=400)

    # ── Form validation (before acquiring any lock) ───────────────────────
    from .forms import GCashSubmissionForm
    form = GCashSubmissionForm(request.POST, request.FILES)
    if not form.is_valid():
        errors = {field: errs[0] for field, errs in form.errors.items()}
        return JsonResponse({'success': False, 'errors': errors}, status=400)

    proof_file = form.cleaned_data['gcash_proof']

    # ── Atomic write — lock only for the actual update ────────────────────
    with transaction.atomic():
        # Re-read with lock inside the transaction to guard against a race
        # where two concurrent submissions arrive simultaneously.
        order = get_object_or_404(Order.objects.select_for_update(), pk=order.pk)

        # Re-check inside the lock: status, payment method and payment state
        # may have changed while this request waited for the row lock (e.g.
        # staff cancelled the order or switched it to cash). Reject rather
        # than writing a submission onto a stale order.
        unavailable = _gcash_submission_unavailable_reason(order)
        if unavailable is not None:
            return JsonResponse(
                {'success': False, 'error': unavailable}, status=400,
            )

        # Existing submission-state rule: a concurrent duplicate submission
        # is idempotent and reports success without rewriting the proof.
        if order.gcash_status not in ('none', 'rejected'):
            return JsonResponse({
                'success': True,
                'already_submitted': True,
                'message': 'Your payment has already been submitted.',
                'gcash_status': order.gcash_status,
            })

        order.gcash_status = 'pending'
        order.gcash_submitted_at = timezone.now()
        order.gcash_proof = proof_file
        # updated_at must be written explicitly: auto_now only runs for
        # fields included in update_fields, and the polling feed discovers
        # GCash submissions through (updated_at, pk).
        order.save(update_fields=[
            'gcash_status', 'gcash_submitted_at', 'gcash_proof', 'updated_at',
        ])

        log_action(
            None,
            'order.gcash_submitted',
            order,
            detail='GCash screenshot uploaded',
        )

        # Broadcast AFTER the transaction commits so the event never arrives
        # at the browser before the DB change is durable.  If the transaction
        # rolls back, no event is sent.
        def _broadcast_gcash_submitted():
            from apps.realtime.broker import publish as rt_publish
            rt_publish('gcash_submitted', {
                'order_id':      order.pk,
                'order_number':  order.order_number,
                'customer_name': order.customer_name,
                'total':         float(order.total),
                'has_proof':     True,
            })
        transaction.on_commit(_broadcast_gcash_submitted)

    return JsonResponse({
        'success': True,
        'already_submitted': False,
        'message': 'Your payment has been submitted for verification. Please wait for staff confirmation.',
        'gcash_status': 'pending',
    })


# ========== STAFF / CASHIER VIEWS ==========

@login_required
@cashier_or_admin_required
def order_list(request):
    status_filter = request.GET.get('status', '')
    search = request.GET.get('q', '')

    orders = (
        Order.objects
        .select_related('cashier')
        # Annotate the item count directly so the template reads
        # order.item_count (an integer) instead of triggering
        # order.items.count() — one extra query per row.
        .annotate(item_count=Count('items', distinct=True))
        # Defer large/unused fields that are never rendered on the list page.
        .defer('notes', 'customer_phone', 'discount',
               'amount_paid', 'change_amount', 'stock_deducted',
               'request_token', 'queued_at', 'ready_at',
               'completed_at', 'cancelled_at',
               'gcash_reference', 'gcash_notes',
               'gcash_submitted_at', 'gcash_verified_at')
        .order_by('-created_at')
    )

    if status_filter:
        orders = orders.filter(status=status_filter)
    if search:
        orders = orders.filter(
            Q(order_number__icontains=search) |
            Q(customer_name__icontains=search) |
            Q(table_number__icontains=search)
        )

    paginator = Paginator(orders, 10)
    page = request.GET.get('page', 1)

    # Polling boundary. Computed BEFORE the page query so it reflects the
    # committed state at the moment the page starts to render.
    #
    # The browser classifies a row as a new order with
    # ``order_id > baseline_max_order_id`` (never with created_at). An order
    # committed after this aggregate has a larger id, so it is classified as
    # new even though its created_at may predate the baseline response.
    #
    # This is NOT a guarantee that every rendered id is <= the boundary: an
    # order can commit between this aggregate and paginator.get_page() below,
    # and because the list is newest-first it can then be rendered on page 1
    # with an id above the boundary. The frontend must therefore upsert rows
    # by order_id and only announce an order whose id is not already in the
    # DOM (the same rule that makes the feed's overlap re-reads idempotent).
    # The boundary is one aggregate query, replacing the previous standalone
    # pending-count query, so the page's query count is unchanged.
    counts = Order.objects.aggregate(
        pending=Count('id', filter=Q(status='awaiting_payment')),
        max_id=Max('pk'),
    )
    pending_count = counts['pending'] or 0
    page_max_order_id = counts['max_id'] or 0
    page_rendered_at = timezone.now()

    orders_page = paginator.get_page(page)

    # Serialize VALID_TRANSITIONS and STATUS_LABELS as JSON for the template's
    # real-time JS handlers.  Injecting from Python keeps the JS literals in
    # sync with services.py automatically — no manual duplication required.
    valid_transitions_json = json.dumps(
        {k: sorted(v) for k, v in VALID_TRANSITIONS.items()}
    )
    status_labels_json = json.dumps(dict(Order.STATUS_CHOICES))

    return render(request, 'orders/order_list.html', {
        'orders': orders_page,
        'status_filter': status_filter,
        'search': search,
        'status_choices': Order.STATUS_CHOICES,
        'pending_count': pending_count,
        'page_max_order_id': page_max_order_id,
        'page_rendered_at': page_rendered_at,
        'valid_transitions_json': valid_transitions_json,
        'status_labels_json': status_labels_json,
    })


# ── Order polling API ────────────────────────────────────────────────────────
# Read-only endpoints used by the browser polling client (see
# apps/orders/polling.py for the cursor protocol). They are staff-only and
# marked-request-aware: a poll whose session/MFA/role check fails receives
# JSON instead of the HTML redirect used by normal navigation.

def _non_negative_int(raw):
    """Parse a non-negative integer query parameter, or return None."""
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _poll_json(payload, *, status=200):
    """JSON response for the polling API — never stored by a proxy/browser.

    Used for successes and errors alike so an error can never be served from
    a cache after the session/position that produced it has changed.
    """
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'no-store'
    return response


def _no_store(response):
    """Mark a token-bearing page or JSON response uncacheable.

    Tracker and receipt URLs carry a customer's bearer tracking token, so no
    browser, proxy, or CDN may retain the response body.
    """
    response['Cache-Control'] = 'no-store'
    return response


def _is_sqlite_lock_error(exc):
    """Return True only for SQLite lock/busy OperationalError messages."""
    message = str(exc).lower()
    return connection.vendor == 'sqlite' and any(token in message for token in (
        'database is locked',
        'database table is locked',
        'database is busy',
        'sqlite_busy',
    ))


def _token_not_found(request):
    """Project 404 response for an unknown tracking token, marked no-store.

    ``get_object_or_404`` raises, so the response is produced by Django's
    error handler, which has no way to add the header on these token URLs.
    Using the default handler keeps the response body/behaviour unchanged.
    """
    from django.views.defaults import page_not_found
    return _no_store(page_not_found(request, Http404()))


def _invalid_cursor_response():
    return _poll_json({
        'error': 'invalid_cursor',
        'message': 'The live-update position is no longer valid. '
                   'Refresh the page to resume.',
    }, status=400)


def _invalid_parameter_response(name):
    return _poll_json({
        'error': 'invalid_parameter',
        'message': f'Invalid {name} parameter.',
    }, status=400)


@require_GET
@poll_staff_required
def order_live_baseline(request):
    """Return the polling baseline for a staff page.

    ``watermark`` is the newest committed ``(updated_at, pk)`` pair; it is
    the position the first feed cycle starts from (minus the overlap).

    ``baseline_max_order_id`` is the page-render boundary supplied by the
    page, clamped to ids that actually exist. The browser must classify a
    row as a new order with ``order_id > baseline_max_order_id`` — never
    with ``created_at``, which is assigned before the insert commits and is
    therefore invisible to a baseline taken during that transaction.

    ``min()`` matters here: a stale boundary above the current maximum would
    classify every order as an update, and a boundary below it is exactly
    what lets an order committed during page load (before the baseline)
    still be recognised as new.
    """
    counts = Order.objects.aggregate(
        pending=Count('id', filter=Q(status='awaiting_payment')),
        preparing=Count('id', filter=Q(status='preparing')),
        max_id=Max('pk'),
    )
    endpoint_max = counts['max_id'] or 0

    # C8: The watermark's (updated_at, pk) must come from the SAME row —
    # the one with the greatest (updated_at, pk) pair — so the cursor is
    # always a real position in the keyset order. MAX(updated_at) and
    # MAX(pk) computed independently can belong to different orders,
    # producing a pair that exists on no row and (because the pk then
    # exceeds every row sharing the watermark's timestamp) freezes the
    # watermark advance on a quiet system.
    anchor = (
        Order.objects
        .order_by('-updated_at', '-pk')
        .values('pk', 'updated_at')
        .first()
    )

    # 0 is a real boundary — the page rendered an empty order list — so only
    # an absent/unparsable parameter falls back to the endpoint's max id.
    page_max = _non_negative_int(request.GET.get('page_max_order_id'))
    baseline_max_order_id = (
        endpoint_max if page_max is None else min(page_max, endpoint_max)
    )

    now = timezone.now()
    page_ts = parse_page_timestamp(request.GET.get('page_rendered_at'))
    if page_ts is None:
        baseline_ts = now
    else:
        earliest = now - timedelta(seconds=PAGE_RENDER_WINDOW_SECONDS)
        baseline_ts = min(max(page_ts, earliest), now)

    if anchor is not None:
        watermark = encode_watermark(anchor['updated_at'], anchor['pk'])
    else:
        # No committed orders yet. Start one overlap window back so the
        # first cycle cannot skip an order that commits immediately after
        # this response.
        watermark = encode_watermark(
            now - timedelta(seconds=OVERLAP_SECONDS), 0,
        )

    return _poll_json({
        'watermark': watermark,
        'baseline_ts': baseline_ts.timestamp(),
        'baseline_max_order_id': baseline_max_order_id,
        'sections': {
            'orders': {
                'pending': counts['pending'] or 0,
                'preparing': counts['preparing'] or 0,
            },
        },
    })


@require_GET
@poll_staff_required
def order_live_feed(request):
    """Return one bounded batch of order changes for a polling cycle.

    First request of a cycle: pass only ``watermark``; the server scans from
    ``watermark - OVERLAP_SECONDS``.
    Continuation: pass ``cursor`` (the previous response's ``next_cursor``)
    and the same ``watermark``; pagination resumes strictly after the cursor
    with no overlap.

    The watermark is advanced only on the final batch of a cycle, so a
    failed/abandoned cycle can simply be retried from the persisted value.
    """
    watermark_token = request.GET.get('watermark', '')
    if not watermark_token:
        return _poll_json({
            'error': 'watermark_required',
            'message': 'A watermark from the baseline is required.',
        }, status=400)
    try:
        watermark_updated_at, watermark_pk = decode_cursor(
            watermark_token, KIND_WATERMARK,
        )
    except CursorError:
        return _invalid_cursor_response()

    try:
        batch = int(str(request.GET.get('batch', '1')).strip())
    except (TypeError, ValueError):
        return _invalid_parameter_response('batch')
    if batch < 1:
        return _invalid_parameter_response('batch')
    if batch > MAX_BATCHES:
        # The client exhausted its cycle budget without catching up. Stop
        # paging and let it reload rather than chase a feed that may be
        # growing faster than it can be consumed.
        return _poll_json({
            'orders': [],
            'has_more': False,
            'next_cursor': None,
            'watermark': watermark_token,
            'batch': batch,
            'resync_required': True,
        })

    raw_limit = request.GET.get('limit')
    if raw_limit is None:
        limit = BATCH_SIZE
    else:
        try:
            limit = int(str(raw_limit).strip())
        except (TypeError, ValueError):
            return _invalid_parameter_response('limit')
        limit = max(1, min(limit, BATCH_SIZE))

    cursor_token = request.GET.get('cursor')
    if cursor_token:
        # Continuation: resume strictly after the last returned row. The
        # overlap must NOT be applied here or every page would re-read the
        # tail of the previous one.
        try:
            start_updated_at, start_pk = decode_cursor(cursor_token, KIND_PAGE)
        except CursorError:
            return _invalid_cursor_response()
    else:
        # First request of a cycle: scan back OVERLAP_SECONDS from the
        # watermark to catch updates that committed while the previous cycle
        # was running.
        #
        # Gap fix: if the client supplies page_rendered_at, also scan back
        # to that timestamp (clamped to the same PAGE_RENDER_WINDOW_SECONDS
        # policy the baseline applies, so a client-controlled timestamp can
        # never force an arbitrarily large historical scan).  An order
        # updated after the page rendered but before the baseline would
        # otherwise be missed when the overlap floor — anchored to the
        # watermark, not to the page render — has moved past it.  min()
        # keeps the normal overlap as the safety floor: the scan start is
        # the OLDER of the two, never later than the overlap alone.
        overlap_start = watermark_updated_at - timedelta(seconds=OVERLAP_SECONDS)
        page_ts = parse_page_timestamp(request.GET.get('page_rendered_at'))
        if page_ts is not None:
            page_floor = timezone.now() - timedelta(
                seconds=PAGE_RENDER_WINDOW_SECONDS,
            )
            page_ts = max(page_ts, page_floor)
            start_updated_at = min(overlap_start, page_ts)
        else:
            start_updated_at = overlap_start
        start_pk = 0

    rows = fetch_batch(start_updated_at, start_pk, limit)
    has_more = len(rows) > limit
    rows = rows[:limit]

    if has_more:
        next_cursor = encode_page_cursor(rows[-1]['updated_at'], rows[-1]['pk'])
        next_watermark = watermark_token   # never advanced mid-cycle
    else:
        next_cursor = None
        next_updated_at, next_pk = advance_watermark(
            watermark_updated_at, watermark_pk,
            rows[-1] if rows else None,
        )
        next_watermark = encode_watermark(next_updated_at, next_pk)

    return _poll_json({
        'orders': [serialize_row(row) for row in rows],
        'has_more': has_more,
        'next_cursor': next_cursor,
        'watermark': next_watermark,
        'batch': batch,
        'resync_required': False,
    })


def _delivery_quotation_context(order, quotation_form=None):
    """Build the delivery quotation/workflow context for the order detail page."""
    quotations = list(
        order.quotations.select_related('created_by', 'zone').order_by('version')
    )
    latest = quotations[-1] if quotations else None
    approved_quotation = next(
        (q for q in reversed(quotations) if q.status == 'approved'), None,
    )
    can_quote = (
        order.order_type == 'delivery'
        and order.status not in ('completed', 'cancelled')
        and approved_quotation is None
    )
    confirmation_error = None
    can_confirm = False
    if order.order_type == 'delivery' and order.delivery_confirmed_at is None:
        confirmation_error = delivery_confirmation_error(order)
        can_confirm = confirmation_error is None
    cod_error = cod_collection_error(order) if order.order_type == 'delivery' else None
    cod_collection_for_display = None
    if order.order_type == 'delivery' and order.payment_method == 'cash':
        cod_collection_for_display = getattr(order, 'cod_collection', None)
    if quotation_form is None and order.order_type == 'delivery':
        quotation_form = DeliveryQuotationForm(
            order=order, is_revision=latest is not None,
        )
    customer_cancellation = (
        CustomerOrderCancellation.objects
        .filter(order=order)
        .select_related('cancelled_by')
        .first()
    )
    return {
        'order': order,
        'customer_cancellation': customer_cancellation,
        'items': order.items.select_related('product').all(),
        'status_choices': Order.STATUS_CHOICES,
        'quotations': quotations,
        'latest_quotation': latest,
        'approved_quotation': approved_quotation,
        'can_quote_delivery': can_quote,
        'quotation_form': quotation_form,
        'next_quotation_version': (latest.version + 1) if latest else 1,
        'can_confirm_delivery': can_confirm,
        'delivery_confirmation_error': confirmation_error,
        'can_collect_cod': order.order_type == 'delivery' and cod_error is None,
        'cod_collection_error': cod_error,
        'cod_collection_recorded_for_display': cod_collection_matches_order(
            order, cod_collection_for_display,
        ),
    }


@login_required
@cashier_or_admin_required
def order_detail(request, pk):
    # select_related preloads FK staff members shown on the page — one query.
    order = get_object_or_404(
        Order.objects.select_related(
            'cashier', 'gcash_verified_by', 'delivery_zone', 'cod_collection',
        ),
        pk=pk,
    )
    return render(
        request, 'orders/order_detail.html',
        _delivery_quotation_context(order),
    )


# ── Phase 6A: Disposition POST parsing helper ───────────────────────────────


def _parse_disposition_post(request, order, previous_status):
    """
    Parse per-order-item disposition data from the POST body.

    For ``preparing``: expects ``prepared_<item_pk>`` and ``discarded_<item_pk>``
    for every order item.

    For ``ready``: expects ``discarded_<item_pk>`` for every applicable legacy
    order item.  Ingredient items do not require staff input in Phase 6A.

    Returns ``(disposition_dict, None)`` on success, ``(None, error_message)``
    on validation failure.  Missing required fields produce errors — they do
    NOT silently default to zero.  An explicitly submitted ``0`` is valid.
    """
    from apps.orders.models import OrderItem

    disposition = {}
    order_items = list(order.items.all().select_related('product'))

    for item in order_items:
        item_pk = item.pk
        entry = {}

        if previous_status == 'preparing':
            # Staff must provide prepared_units and discarded_units.
            prepared_key = f'prepared_{item_pk}'
            discarded_key = f'discarded_{item_pk}'

            if prepared_key not in request.POST:
                return None, (
                    f'Missing prepared quantity for "{item.product_name}". '
                    'Please enter how many units were prepared.'
                )
            if discarded_key not in request.POST:
                return None, (
                    f'Missing discarded quantity for "{item.product_name}". '
                    'Please enter how many prepared units were discarded.'
                )

            try:
                prepared = int(request.POST.get(prepared_key))
            except (TypeError, ValueError):
                return None, (
                    f'Invalid prepared quantity for "{item.product_name}". '
                    'Must be a whole number.'
                )

            try:
                discarded = int(request.POST.get(discarded_key))
            except (TypeError, ValueError):
                return None, (
                    f'Invalid discarded quantity for "{item.product_name}". '
                    'Must be a whole number.'
                )

            entry['prepared_units'] = prepared
            entry['discarded_units'] = discarded

        elif previous_status == 'ready':
            # All units are prepared. Staff provides discarded_units for
            # legacy items only. Ingredient items need no staff input.
            if item.inventory_mode == OrderItem.INVENTORY_MODE_LEGACY:
                discarded_key = f'discarded_{item_pk}'

                if discarded_key not in request.POST:
                    return None, (
                        f'Missing discarded quantity for "{item.product_name}". '
                        'Please enter how many prepared units were discarded '
                        '(enter 0 if none were discarded).'
                    )

                try:
                    discarded = int(request.POST.get(discarded_key))
                except (TypeError, ValueError):
                    return None, (
                        f'Invalid discarded quantity for "{item.product_name}". '
                        'Must be a whole number.'
                    )

                entry['discarded_units'] = discarded
            else:
                entry['discarded_units'] = 0

        disposition[item_pk] = entry

    return disposition, None


@login_required
@cashier_or_admin_required
def update_order_status(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status in dict(Order.STATUS_CHOICES):
            # Validate the transition before acquiring the lock so invalid
            # requests are rejected cheaply without touching the database row.
            try:
                validate_status_transition(order.status, new_status)
            except ValueError as e:
                return JsonResponse({'success': False, 'error': str(e)})

            # -- Phase 6A: disposition input parsing (before atomic) ---------
            # Parse disposition POST data before entering the atomic block so
            # that a missing-field error never touches the database.
            cancellation_disposition = None
            if new_status == 'cancelled' and order.status in ('preparing', 'ready'):
                cancellation_disposition, disp_error = _parse_disposition_post(
                    request, order, order.status
                )
                if cancellation_disposition is None:
                    return JsonResponse({'success': False, 'error': disp_error})

            # -- Errors from on_status_changed() must escape the atomic block --
            # Catching ValueError *inside* transaction.atomic() lets Django
            # commit partial writes.  Let the exception propagate out of the
            # atomic block so Django rolls back everything, then catch it here.
            try:
                with transaction.atomic():
                    # Re-read the order inside the transaction with a row-level
                    # lock so a concurrent transition cannot race this one.
                    order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
                    # Capture the previous status now, after the lock is acquired.
                    previous_status = order.status
                    # Re-validate inside the lock.
                    try:
                        validate_status_transition(order.status, new_status, order=order)
                    except ValueError as e:
                        return JsonResponse({'success': False, 'error': str(e)})

                    # Already cancelled: return idempotent success without
                    # repeating cancellation side effects or audit entries.
                    if new_status == 'cancelled' and previous_status == 'cancelled':
                        return JsonResponse({
                            'success': True,
                            'status': order.get_status_display(),
                        })

                    # -- Phase 6A: disposition-based cancellation ---------------
                    if new_status == 'cancelled':
                        if previous_status in ('preparing', 'ready'):
                            if cancellation_disposition is None:
                                cancellation_disposition, disp_error = _parse_disposition_post(
                                    request, order, previous_status
                                )
                                if cancellation_disposition is None:
                                    return JsonResponse({
                                        'success': False,
                                        'error': disp_error,
                                    })

                        # Call the coordinator.  Any ValueError or
                        # DispositionRequired it raises propagates out of this
                        # atomic block so Django rolls back all writes.
                        on_status_changed(
                            order.pk, 'cancelled',
                            actor=request.user,
                            disposition=cancellation_disposition,
                        )

                        # Refresh to pick up coordinator's stock_deducted update.
                        order.refresh_from_db()

                    # Timestamp logic
                    now = timezone.now()
                    if new_status == 'ready' and not order.ready_at:
                        order.ready_at = now
                    elif new_status == 'completed':
                        order.completed_at = now
                        # Delivery COD orders must keep the collector recorded
                        # by CODCollection.  Other order flows keep the
                        # existing completing-user behaviour.
                        if not (
                            order.order_type == 'delivery'
                            and order.payment_method == 'cash'
                        ):
                            order.cashier = request.user
                    elif new_status == 'cancelled' and not order.cancelled_at:
                        order.cancelled_at = now

                    # Phase 5B-3: for non-cancel transitions, call coordinator
                    # before persisting the new status.  No-op in Phase 5B-3;
                    # Phase 6B will add consumption on ready and completion.
                    if new_status != 'cancelled':
                        on_status_changed(order.pk, new_status, actor=request.user)

                    order.status = new_status
                    order.save()

                    if new_status == 'cancelled':
                        log_action(
                            request.user, 'order.cancel', order,
                            detail=f'Cancelled -- was {previous_status}',
                            strict=True,
                        )
                    else:
                        log_action(
                            request.user, 'order.status_changed', order,
                            detail=f'{previous_status} -> {new_status}',
                        )

            except (DispositionRequired, ValueError) as e:
                # Atomic block has rolled back all partial writes before here.
                return JsonResponse({'success': False, 'error': str(e)})

            return JsonResponse({'success': True, 'status': order.get_status_display()})
    return JsonResponse({'success': False})


@login_required
@cashier_or_admin_required
def process_payment(request, pk):
    if request.method != 'POST':
        # Payment is handled via AJAX POST only (see main.js).
        return JsonResponse({'success': False})

    # Parse the submitted amount as Decimal via str() to avoid IEEE 754
    # float imprecision.  float('123.10') → 123.09999999999999; whereas
    # Decimal('123.10') → Decimal('123.10') exactly.  Never convert monetary
    # POST values through float — store and compare as Decimal throughout.
    raw_amount = request.POST.get('amount_paid', '0')
    try:
        amount_paid = Decimal(str(raw_amount))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid payment amount.'})
    payment_method = request.POST.get('payment_method', 'cash')

    VALID_PAYMENT_METHODS = ['cash', 'gcash']
    if payment_method not in VALID_PAYMENT_METHODS:
        return JsonResponse({
            'success': False,
            'error': 'Invalid payment method. Only Cash and GCash are accepted.',
        })
    # Wrap the entire read-check-write in a transaction with a row-level lock
    # so two concurrent payment submissions for the same order (two cashier
    # windows, a double-tap, a network retry) cannot both pass the is_paid
    # check and record two separate payments.
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_for_update(), pk=pk
        )

        if order.order_type == 'delivery':
            return JsonResponse({
                'success': False,
                'error': (
                    'Delivery orders cannot use the generic payment action. '
                    'GCash payments require an approved quotation and cashier '
                    'verification; COD is collected upon delivery.'
                ),
            }, status=400)

        # Idempotency guard: if payment was already recorded (by a concurrent
        # request that won the lock, or a previous submission) return the
        # original result instead of writing again.
        if order.is_paid:
            return JsonResponse({
                'success': False,
                'error': 'This order has already been paid.',
            })

        # Terminal-state guard: payment must not be processed on a cancelled
        # order (stock was already restored on cancellation, and completing a
        # void order would corrupt finance totals and queue state) or on a
        # completed order that somehow isn't marked is_paid yet.
        if order.status in ('cancelled', 'completed'):
            return JsonResponse({
                'success': False,
                'error': (
                    'Cannot process payment: this order has been '
                    f'{order.get_status_display().lower()}.'
                ),
            })

        # Decimal comparison — both sides are Decimal so no float imprecision.
        if amount_paid < order.total:
            return JsonResponse({'success': False, 'error': 'Insufficient payment amount'})

        order.is_paid = True
        # Record the confirmation timestamp on the first successful payment
        # only — duplicate requests must not reset the original timestamp.
        if not order.paid_at:
            order.paid_at = timezone.now()
        # Always use the order's stored payment_method — never trust the
        # browser-submitted value.  The browser sends it for UI purposes
        # but the DB record is authoritative.
        order.payment_method = order.payment_method or payment_method

        # For GCash onsite (no customer-submitted reference), amount_paid is
        # the order total and change is zero.  For Cash, the cashier enters
        # the actual amount received.
        if order.payment_method == 'gcash' and order.gcash_status in ('none', 'rejected'):
            order.amount_paid  = order.total
            order.change_amount = Decimal('0.00')
        else:
            order.amount_paid  = amount_paid
            order.change_amount = amount_paid - order.total

        # ── GCash routing: onsite vs remote ─────────────────────────────────
        # Customer GCash orders without a submitted reference (gcash_status='none'
        # or 'rejected') are ONSITE orders — the customer is physically present
        # and shows the cashier their GCash transaction.  Staff can confirm
        # these directly via this endpoint, just like Cash.
        #
        # Customer GCash orders WITH a submitted reference (gcash_status='pending')
        # are REMOTE orders — the customer submitted a reference number for
        # remote verification.  These must go through verify_gcash_payment so
        # the reference/proof data is properly recorded and the gcash_status
        # field is updated correctly.
        #
        # POS orders (cashier is already set) always go through this endpoint
        # regardless of payment method — unchanged behaviour.
        if (order.status == 'awaiting_payment'
                and order.payment_method == 'gcash'
                and order.cashier_id is None
                and order.gcash_status == 'pending'):
            return JsonResponse({
                'success': False,
                'error': (
                    'This GCash order has a submitted reference awaiting verification. '
                    'Please use the "Verify Payment" button to confirm after '
                    'checking your GCash account.'
                ),
            })

        # ── Customer order vs POS order ──────────────────────────────────────
        # Customer orders (placed anonymously via checkout, cashier is None)
        # now auto-accept on payment: confirming payment moves the order
        # straight from awaiting_payment → pending so the kitchen can start
        # immediately.  No separate "Accept Order" step is needed.
        #
        # POS orders (placed by staff, cashier is set) complete immediately
        # on payment — the legacy single-step POS workflow is unchanged.
        if order.status == 'awaiting_payment':
            # Payment confirmed → automatically move to preparing.
            # Applies to both customer checkout orders and POS orders.
            # Phase 5B-3: call coordinator before persisting the new status.
            # This is a no-op in Phase 5B-3 (non-cancel); Phase 6B will add
            # consumption here.  Must be called before order.save().
            try:
                validate_status_transition(order.status, 'preparing', order=order)
            except ValueError as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=400)
            # Persist payment fields first so the coordinator's locked read
            # sees is_paid=True (the transition guard requires it).
            order.save(update_fields=[
                'is_paid', 'paid_at', 'payment_method',
                'amount_paid', 'change_amount',
            ])
            on_status_changed(order.pk, 'preparing', actor=request.user)
            order.status = 'preparing'
            order.cashier = request.user
            order.save()
        else:
            # Order is already past awaiting_payment (e.g. a manual reprocess
            # attempt on a preparing/ready order). Just record the payment
            # without changing the status.
            order.cashier = request.user
            order.save()

        # ── Audit log ────────────────────────────────────────────────────────
        log_action(
            request.user, 'order.payment', order,
            detail=(
                f'{order.get_payment_method_display()} '
                f'₱{order.amount_paid}'
                + (f' — Change ₱{order.change_amount}' if order.change_amount else '')
            ),
        )
        if order.status == 'preparing':
            # Auto-accepted and moved to preparing.
            log_action(
                request.user, 'order.accepted', order,
                detail='Payment confirmed — order auto-accepted and moved to Preparing.',
            )

        # Broadcast payment_confirmed + order_accepted so the customer's
        # waiting page transitions straight to "Order Received".
        from apps.realtime.broker import publish as rt_publish
        rt_publish('payment_confirmed', {
            'order_id':     order.pk,
            'order_number': order.order_number,
            'is_paid':      True,
            'status':       order.status,
        })
        if order.status == 'preparing':
            rt_publish('order_accepted', {
                'order_id':           order.pk,
                'order_number':       order.order_number,
                'new_status':         order.status,
                'new_status_display': order.get_status_display(),
            })

    return JsonResponse({
        'success': True,
        'change': float(order.change_amount),
        'order_number': order.order_number,
    })


@login_required
@cashier_or_admin_required
def accept_order(request, pk):
    """Accept a paid customer order, moving it from PENDING → PREPARING.

    This is the staff-side "Accept Order" action in the payment-first flow.
    Server-side enforcement:
      - The order must be PENDING (the only valid pre-preparation status).
      - The order must be a customer order (cashier is None).
      - The order must already be marked is_paid=True.
      - Only authenticated cashier/admin staff can call this endpoint.
    Attempting to accept an unpaid order returns a 400 JSON error regardless
    of UI state — the client-side button being disabled is defence-in-depth only.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), pk=pk)

        if order.order_type == 'delivery':
            return JsonResponse({
                'success': False,
                'error': (
                    'Delivery orders cannot be accepted through the generic '
                    'order acceptance action. Use staff delivery confirmation '
                    'after the customer approves the quotation.'
                ),
            }, status=400)

        # ── Guard: must be in awaiting_payment ───────────────────────────
        if order.status != 'awaiting_payment':
            return JsonResponse({
                'success': False,
                'error': (
                    f'Cannot accept order: current status is '
                    f'"{order.get_status_display()}", not Awaiting Payment.'
                ),
            }, status=400)

        if order.cashier_id is not None:
            return JsonResponse({
                'success': False,
                'error': (
                    'Cannot accept order: this is a POS order and does not '
                    'require staff acceptance.'
                ),
            }, status=400)

        # ── Server-side payment gate — NOT just a UI guard ────────────────
        # Even if the button is hidden for unpaid orders in the UI, a direct
        # API call must be rejected here so the invariant cannot be bypassed.
        if not order.is_paid:
            return JsonResponse({
                'success': False,
                'error': (
                    'Cannot accept order: payment has not been confirmed yet. '
                    'Please process the payment first.'
                ),
            }, status=400)

        try:
            validate_status_transition(order.status, 'preparing', order=order)
        except ValueError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        # All checks pass — accept the order and move it into the prep queue.
        # Phase 5B-3: call coordinator before persisting the new status.
        # No-op for non-cancel in Phase 5B-3; Phase 6B will add consumption.
        on_status_changed(order.pk, 'preparing', actor=request.user)
        order.status = 'preparing'
        order.cashier = request.user
        order.queued_at = timezone.now()
        order.save()

        log_action(
            request.user, 'order.accepted', order,
            detail='Order accepted after payment confirmation — moved to Preparing.',
        )

        # Broadcast a dedicated order_accepted event.  The customer's waiting
        # page listens for this to show the "Order Received" overlay and
        # redirect to the tracker.
        from apps.realtime.broker import publish as rt_publish
        rt_publish('order_accepted', {
            'order_id':           order.pk,
            'order_number':       order.order_number,
            'new_status':         order.status,
            'new_status_display': order.get_status_display(),
        })

    return JsonResponse({
        'success':            True,
        'order_number':       order.order_number,
        'new_status':         order.status,
        'new_status_display': order.get_status_display(),
    })


@login_required
@cashier_or_admin_required
def verify_gcash_payment(request, pk):
    """Staff confirms a customer's GCash payment is legitimate.

    After verification:
    - gcash_status → 'verified'
    - is_paid → True
    - payment fields filled in (amount = order.total, change = 0)
    - gcash_verified_at and gcash_verified_by recorded
    - order status advances awaiting_payment → preparing
    - realtime: payment_confirmed + order_accepted sent to customer
    - audit log entry created

    CRITICAL security checks (all server-side):
    - Requires authenticated cashier/admin
    - Order must exist
    - payment_method must be 'gcash'
    - gcash_status must be 'pending' (customer must have submitted)
    - is_paid must still be False (idempotency guard)
    - Order must be in 'awaiting_payment' status
    - Not cancelled / completed
    - Uses SELECT FOR UPDATE to prevent concurrent double-verification
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), pk=pk)

        if order.payment_method != 'gcash':
            return JsonResponse({
                'success': False,
                'error': 'This is not a GCash order.',
            }, status=400)

        if order.is_paid:
            return JsonResponse({
                'success': False,
                'error': 'This order has already been marked as paid.',
            }, status=400)

        is_delivery = order.order_type == 'delivery'
        if is_delivery:
            if order.gcash_status != 'pending':
                return JsonResponse({
                    'success': False,
                    'error': (
                        'Cannot verify: a delivery GCash payment can only be '
                        'verified after the customer submits it for review.'
                    ),
                }, status=400)
        elif order.gcash_status not in ('pending', 'none', 'rejected'):
            return JsonResponse({
                'success': False,
                'error': (
                    'Cannot verify: payment has already been processed '
                    'or is in an unexpected state.'
                ),
            }, status=400)

        if order.status in ('cancelled', 'completed'):
            return JsonResponse({
                'success': False,
                'error': f'Cannot verify: order is {order.get_status_display().lower()}.',
            }, status=400)

        if order.status != 'awaiting_payment':
            return JsonResponse({
                'success': False,
                'error': f'Cannot verify: order status is "{order.get_status_display()}".',
            }, status=400)

        expected_approved_total = None
        if is_delivery:
            financial_error, expected_approved_total = (
                delivery_financial_breakdown_error(order)
            )
            if financial_error:
                return JsonResponse({
                    'success': False,
                    'error': f'Cannot verify: {financial_error}',
                }, status=400)

        now = timezone.now()

        # Mark payment as verified + paid.
        order.gcash_status = 'verified'
        order.gcash_verified_at = now
        order.gcash_verified_by = request.user
        order.is_paid = True
        # Record the confirmation timestamp on the first successful verification
        # only — duplicate requests must not reset the original timestamp.
        if not order.paid_at:
            order.paid_at = now
        order.amount_paid = (
            expected_approved_total if expected_approved_total is not None
            else order.total
        )
        order.change_amount = Decimal('0.00')
        order.cashier = request.user

        # Advance order into preparation queue (same as process_payment for Cash).
        # Phase 5B-3: call coordinator before persisting the new status.
        # No-op for non-cancel in Phase 5B-3; Phase 6B will add consumption.
        if not is_delivery:
            try:
                validate_status_transition(order.status, 'preparing', order=order)
            except ValueError as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        # Persist payment fields first so the coordinator's locked read
        # sees is_paid=True (the transition guard requires it).
        order.save(update_fields=[
            'gcash_status', 'gcash_verified_at', 'gcash_verified_by',
            'is_paid', 'paid_at', 'amount_paid', 'change_amount', 'cashier',
        ])
        if not is_delivery:
            on_status_changed(order.pk, 'preparing', actor=request.user)
            order.status = 'preparing'
            order.save()

        log_action(
            request.user, 'order.gcash_verified', order,
            detail=(
                f'GCash ref {order.gcash_reference} verified — '
                + (
                    'awaiting staff delivery confirmation.'
                    if is_delivery else 'order moved to Preparing.'
                )
            ),
        )
        log_action(
            request.user, 'order.payment', order,
            detail=f'GCash ₱{order.amount_paid} — verified by staff',
        )

        from apps.realtime.broker import publish as rt_publish
        rt_publish('payment_confirmed', {
            'order_id':      order.pk,
            'order_number':  order.order_number,
            'is_paid':       True,
            'status':        order.status,
        })
        if not is_delivery:
            rt_publish('order_accepted', {
                'order_id':           order.pk,
                'order_number':       order.order_number,
                'new_status':         order.status,
                'new_status_display': order.get_status_display(),
            })

    return JsonResponse({
        'success':           True,
        'order_number':      order.order_number,
        'new_status':        order.status,
        'new_status_display': order.get_status_display(),
    })


#: Maximum length for a staff GCash rejection note (server-side validation).
GCASH_REJECTION_NOTE_MAX_LENGTH = 500


@login_required
@cashier_or_admin_required
def reject_gcash_payment(request, pk):
    """Staff rejects an unverifiable GCash payment submission.

    After rejection:
    - gcash_status → 'rejected'
    - is_paid stays False
    - order status is unchanged ('awaiting_payment' or 'cancelled')
    - gcash_verified_at and gcash_verified_by recorded
    - optional rejection note stored (max 500 characters)
    - realtime: gcash_rejected sent to customer
    - strict audit log entry created in the same transaction

    A pending submission on a customer-cancelled order may be rejected so the
    proof does not stay pending forever.  Verification stays blocked for
    cancelled orders.  The customer may re-submit corrected payment
    information only while the order is still awaiting payment.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), pk=pk)

        if order.payment_method != 'gcash':
            return JsonResponse({'success': False, 'error': 'Not a GCash order.'}, status=400)

        if order.is_paid:
            return JsonResponse({'success': False, 'error': 'Order is already paid.'}, status=400)

        if order.gcash_status != 'pending':
            return JsonResponse({
                'success': False,
                'error': 'No pending GCash submission to reject.',
            }, status=400)

        # Approved scope: normal awaiting-payment submissions and pending
        # proof on a cancelled order.  Completed and all other statuses stay
        # ineligible.
        if order.status not in ('awaiting_payment', 'cancelled'):
            return JsonResponse({
                'success': False,
                'error': f'Order is {order.get_status_display().lower()}.',
            }, status=400)

        rejection_note = request.POST.get('rejection_note', '').strip()
        if len(rejection_note) > GCASH_REJECTION_NOTE_MAX_LENGTH:
            return JsonResponse({
                'success': False,
                'error': (
                    'Rejection reason is too long. Please use '
                    f'{GCASH_REJECTION_NOTE_MAX_LENGTH} characters or fewer.'
                ),
            }, status=400)

        now = timezone.now()

        order.gcash_status = 'rejected'
        order.gcash_verified_at = now
        order.gcash_verified_by = request.user
        order.gcash_notes = rejection_note
        # See submit_gcash_payment: the polling feed uses updated_at to find
        # the rejection, so it must be part of this partial save.
        order.save(update_fields=[
            'gcash_status', 'gcash_verified_at', 'gcash_verified_by',
            'gcash_notes', 'updated_at',
        ])

        # Strict audit: if the audit entry cannot be written, the whole
        # rejection rolls back.  No raw rejection-note text goes into audit
        # metadata.
        log_action(
            request.user, 'order.gcash_rejected', order,
            detail=(
                f'GCash ref {order.gcash_reference} rejected; '
                f'order_status={order.status}'
            ),
            strict=True,
        )

        from apps.realtime.broker import publish as rt_publish
        rt_publish('gcash_rejected', {
            'order_id':      order.pk,
            'order_number':  order.order_number,
            'rejection_note': rejection_note,
        })

    message = (
        'Payment submission rejected. Order remains cancelled.'
        if order.status == 'cancelled'
        else 'Payment submission rejected. Customer can re-submit.'
    )
    return JsonResponse({
        'success': True,
        'order_number': order.order_number,
        'message': message,
    })


def gcash_payment_detail(request, pk):
    """Return GCash payment fields for a pending order as JSON.

    Used by the in-page verification modal on the Order Management table so
    staff can review and act on a GCash submission without leaving the page.

    The endpoint deliberately loads only the fields needed by the modal and
    nothing else (no tracking_token, no internal flags).  The order_list view
    defers gcash_reference, gcash_submitted_at and gcash_proof, so those
    fields are fetched here via a targeted query on demand.

    Guard: returns 400 if the order is not a pending GCash order — opening
    the modal must never show stale or irrelevant payment data.

    Auth: returns JSON 401/403 instead of an HTML redirect so the modal JS
    can handle session-expiry gracefully without receiving an unexpected HTML
    page that breaks JSON.parse().
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    # Inline auth checks — return JSON errors instead of HTML redirects so
    # the modal fetch handler can display a meaningful message rather than
    # crashing on ``Unexpected token '<'``.
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Authentication required. Please log in again.'}, status=401)
    if not (request.user.is_admin_user or request.user.is_cashier):
        return JsonResponse({'error': 'Access denied. Staff privileges required.'}, status=403)

    order = get_object_or_404(
        Order.objects.only(
            'order_number', 'customer_name', 'total',
            'payment_method', 'is_paid', 'status',
            'gcash_status', 'gcash_reference',
            'gcash_submitted_at', 'gcash_proof',
        ),
        pk=pk,
    )

    if (
        order.payment_method != 'gcash'
        or order.gcash_status != 'pending'
        or order.is_paid
        or order.status not in ('awaiting_payment', 'cancelled')
    ):
        return JsonResponse({'error': 'Not a pending GCash order'}, status=400)

    gcash_submitted_at = None
    if order.gcash_submitted_at:
        local_dt = timezone.localtime(order.gcash_submitted_at)
        # %-d and %-I are Linux-only strftime codes (no leading zero) and
        # raise ValueError on Windows.  Build the string cross-platform.
        day_str    = str(local_dt.day)
        hour_12    = local_dt.hour % 12 or 12
        hour_str   = str(hour_12)
        minute_str = local_dt.strftime('%M')
        period     = local_dt.strftime('%p')
        gcash_submitted_at = (
            local_dt.strftime('%B ')
            + day_str
            + local_dt.strftime(', %Y ')
            + hour_str + ':' + minute_str + ' ' + period
        )

    gcash_proof_url = None
    if order.gcash_proof and order.gcash_proof.name:
        gcash_proof_url = order.gcash_proof.url

    return JsonResponse({
        'order_number':      order.order_number,
        'customer_name':     order.customer_name,
        'total':             float(order.total),
        'order_status':      order.status,
        'is_cancelled':      order.status == 'cancelled',
        'gcash_status':      order.gcash_status,
        'gcash_reference':   order.gcash_reference,
        'gcash_submitted_at': gcash_submitted_at,
        'gcash_proof_url':   gcash_proof_url,
    })


@login_required
@cashier_or_admin_required
def print_receipt(request, pk):
    # select_related('cashier') preloads the staff member printed on the
    # receipt (order.cashier.get_full_name) -- one query instead of a lazy
    # fetch.
    order = get_object_or_404(Order.objects.select_related('cashier'), pk=pk)
    # Receipt uses only snapshot fields (product_name, size, unit_price,
    # subtotal, quantity) — no FK traversal — so select_related('product')
    # is not needed. only() avoids loading unused OrderItem columns.
    items = order.items.only(
        'product_name', 'size', 'quantity', 'unit_price', 'subtotal',
    )
    return render(request, 'orders/receipt.html', {'order': order, 'items': items})


@login_required
@cashier_or_admin_required
def cashier_pos(request):
    """POS interface for cashier to create orders directly"""
    # Polling boundary: the POS exposes the same render-time position as the
    # order list and dashboard, so an order committed between this render and
    # the polling baseline is still classified as new by the POS client.
    page_max_order_id = Order.objects.aggregate(max_id=Max('pk'))['max_id'] or 0
    page_rendered_at = timezone.now()

    # Only sellable products (Product.objects.sellable()) are offered on the
    # POS; deactivated products stay hidden and keep their order history.
    # Category.objects.with_sellable_products() prefetches them in one query.
    categories = Category.objects.with_sellable_products()

    # Phase 8B (Rev 3 §E.3b): availability for ingredient-tracked products,
    # derived per configured size (the grid shows product-level status; the
    # selected size determines the actual quantity limit at placement).
    from apps.inventory.services import get_available_units  # noqa: E402
    from apps.menu.views import configured_sizes_for_product  # noqa: E402

    for category in categories:
        for product in category.products.all():
            if product.inventory_tracking_mode != 'ingredient':
                continue
            max_units = 0
            configuration_complete = True
            for size in configured_sizes_for_product(product):
                r = get_available_units(product, size)
                configuration_complete = (
                    configuration_complete and r.configuration_complete)
                max_units = max(max_units, r.units)
            # Annotate the prefetched instances for the template (the same
            # objects the POS grid iterates).
            product.ingredient_units = max_units
            product.ingredient_complete = configuration_complete
            product.ingredient_sellable = (
                configuration_complete and max_units > 0)

    return render(request, 'orders/pos.html', {
        'categories': categories,
        'page_max_order_id': page_max_order_id,
        'page_rendered_at': page_rendered_at,
    })


def _invalid_pos_payload(message):
    """Consistent HTTP 400 JSON error for a malformed POS payload.

    The message is fixed text chosen by this module — never an exception or
    raw payload value — so Python internals are never exposed to the client.
    """
    return JsonResponse({'success': False, 'error': message}, status=400)


def _parse_pos_json(request):
    """Parse the POS JSON body into a dict, or return a 400 response."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
        return None, _invalid_pos_payload('Invalid JSON payload.')
    if not isinstance(data, dict):
        return None, _invalid_pos_payload(
            'Order payload must be a JSON object.'
        )
    return data, None


def _validate_pos_items(items_data):
    """Validate every POS order line, or return a 400 response.

    Each line must be a JSON object with an integer ``product_id``, an integer
    ``quantity >= 1`` and a string ``size`` (default ``'none'``). Validation is
    intentionally strict (no numeric strings, no booleans, no arrays/objects)
    so the view can use the values directly. There is no product lookup here:
    the configured size set is checked against the product below. Messages are
    fixed text: no exception or raw payload value reaches the client.
    """
    items = []
    for index, item_data in enumerate(items_data):
        if not isinstance(item_data, dict):
            return None, _invalid_pos_payload(
                f'Order line {index + 1} must be a JSON object.'
            )
        product_id = item_data.get('product_id')
        quantity = item_data.get('quantity')
        size = item_data.get('size', 'none')
        if isinstance(product_id, bool) or not isinstance(product_id, int):
            return None, _invalid_pos_payload(
                f'Order line {index + 1} has an invalid product_id.'
            )
        if (
            isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or quantity < 1
        ):
            return None, _invalid_pos_payload(
                f'Order line {index + 1} has an invalid quantity.'
            )
        # Reject lists, dicts, numbers and other non-string size values before
        # any product/price lookup can raise on an unhashable value.
        if not isinstance(size, str):
            return None, _invalid_pos_payload(
                f'Order line {index + 1} has an invalid size.'
            )
        items.append({
            'product_id': product_id,
            'size': size,
            'quantity': quantity,
        })
    return items, None


def _validate_pos_customer_name(data):
    """Return ``(customer_name, error_response)`` for a POS payload.

    The model stores ``customer_name`` as a 200-character CharField. A missing
    field keeps the existing default; an explicit value must be a string (no
    null/array/object/number) and must fit the column. A blank string is
    intentionally accepted: POS treats the name as optional and blank has
    always been stored as blank rather than being replaced or truncated.
    """
    if 'customer_name' not in data:
        return 'Walk-in Customer', None
    customer_name = data.get('customer_name')
    if not isinstance(customer_name, str):
        return None, _invalid_pos_payload('Customer name must be a string.')
    # Order.customer_name.max_length — read from the model rather than
    # duplicating the number in a second place that can drift.
    max_length = Order._meta.get_field('customer_name').max_length
    if len(customer_name) > max_length:
        return None, _invalid_pos_payload(
            f'Customer name must be {max_length} characters or fewer.'
        )
    return customer_name, None


@login_required
@cashier_or_admin_required
def create_pos_order(request):
    """Create order from POS terminal"""
    if request.method != 'POST':
        return JsonResponse({'success': False})

    data, payload_error = _parse_pos_json(request)
    if payload_error is not None:
        return payload_error

    items_data = data.get('items')
    if not isinstance(items_data, list) or not items_data:
        return _invalid_pos_payload('No items in order')

    # Duplicate-order protection: the POS client sends a request_token with
    # every submission. Replaying the same token -- a double-click, a retry
    # after a lost response -- returns the original order instead of
    # creating a duplicate.
    request_token = data.get('request_token') or None
    if request_token:
        existing = Order.objects.filter(request_token=request_token).first()
        if existing:
            return JsonResponse({
                'success': True,
                'order_id': existing.pk,
                'order_number': existing.order_number,
                'duplicate': True,
            })

    # Line-level validation runs after the idempotency lookup, matching the
    # previous replay behaviour: a replayed token returns the original order
    # without requiring the client's line data to be re-validated.
    items_data, payload_error = _validate_pos_items(items_data)
    if payload_error is not None:
        return payload_error

    customer_name, payload_error = _validate_pos_customer_name(data)
    if payload_error is not None:
        return payload_error

    # Fetch every product for the order in one batched query before opening
    # the transaction. This lets size validation run against the product's
    # actual configured sizes and still return a controlled 400 without any
    # order having been written. The products are reused inside the
    # transaction, so this does not add a second query.
    from apps.menu.views import configured_sizes_for_product  # noqa: E402

    products = {
        p.pk: p for p in Product.objects.select_related('category').filter(
            pk__in=[item_data['product_id'] for item_data in items_data],
        )
    }
    for index, item_data in enumerate(items_data):
        product = products.get(item_data['product_id'])
        if product is None:
            return _invalid_pos_payload(
                f'Order line {index + 1} has an unknown product_id.'
            )
        # A size the product does not configure must never reach
        # create_order_item: get_price_for_size() would silently fall back
        # to the base price and the line would be stored with a size the
        # cashier never offered.
        if item_data['size'] not in configured_sizes_for_product(product):
            return _invalid_pos_payload(
                f'Order line {index + 1} has an unsupported size.'
            )

    # Build the order, its items, the totals and the stock deduction in
    # ONE transaction: any failure (missing/inactive product, insufficient
    # stock) rolls everything back, so a rejected POS order can never
    # leave a half-created order or a partial deduction behind.

    # Validate order_type before opening the transaction — no DB work has
    # been done yet, so there is nothing to roll back on a bad payload.
    # Django does not enforce choices= at the ORM level, so an invalid
    # value would silently store bad data if we did not check here.
    # Missing field defaults to 'dine_in' for backward compatibility with
    # existing POS clients that do not send the field.
    VALID_ORDER_TYPES = {'dine_in', 'takeout'}
    raw_order_type = data.get('order_type', 'dine_in')
    if not isinstance(raw_order_type, str) or raw_order_type not in VALID_ORDER_TYPES:
        return JsonResponse({
            'success': False,
            'error': (
                f"Invalid order_type: {raw_order_type!r}. "
                "Must be 'dine_in' or 'takeout'."
            ),
        })

    try:
        with transaction.atomic():
            # Accept payment_method from the POS payload.  Validate it
            # server-side against the known choices so the browser cannot
            # inject an arbitrary string.  Default to 'cash' so existing
            # POS clients without the field continue to work.
            raw_payment_method = data.get('payment_method', 'cash')
            if raw_payment_method not in ('cash', 'gcash'):
                raw_payment_method = 'cash'

            order = Order.objects.create(
                customer_name=customer_name,
                table_number=data.get('table_number', ''),
                order_type=raw_order_type,
                notes=data.get('notes', ''),
                cashier=request.user,
                request_token=request_token,
                # POS orders use the same payment-first flow as customer
                # orders: awaiting_payment → preparing on payment confirmation.
                status='awaiting_payment',
                # Store the payment method at order creation so the payment
                # modal and finance queries have it immediately.
                payment_method=raw_payment_method,
            )

            # Consolidate the payload before inserting: a buggy or malicious
            # client could send the same (product_id, size) pair in multiple
            # rows. Two separate OrderItem rows for the same product/size would
            # trigger the DB UniqueConstraint added in migration 0009 AND
            # would cause a double stock deduction for that product. Merge
            # them here so the rest of the loop always works with a clean,
            # deduplicated list.
            consolidated: dict[tuple, dict] = {}
            for item_data in items_data:
                product = products.get(item_data['product_id'])
                if product is None:
                    raise Http404('Product not found')
                if not product.is_active or not product.is_available:
                    raise ValueError(
                        f'{product.name} is no longer available. '
                        'Please refresh the POS and try again.'
                    )
                size = item_data.get('size', 'none')
                key = (product.pk, size)
                if key in consolidated:
                    consolidated[key]['quantity'] += item_data['quantity']
                else:
                    consolidated[key] = {
                        'product': product,
                        'size': size,
                        'quantity': item_data['quantity'],
                    }

            for entry in consolidated.values():
                create_order_item(
                    order=order,
                    product=entry['product'],
                    size=entry['size'],
                    quantity=entry['quantity'],
                )

            # OPT-3: compute totals into the order object in memory, then
            # save them to the DB before calling the coordinator.  The
            # coordinator writes stock_deducted internally, so we separate
            # the two writes.  A future optimisation (Phase 5B+) can merge
            # them back if the coordinator gains an extra_update_fields
            # parameter; for now the extra round-trip is acceptable.
            order.subtotal = sum(
                item.subtotal for item in order.items.all()
            )
            order.packaging_fee = calculate_packaging_fee(order)
            order.total = order.subtotal + order.packaging_fee - order.discount
            order.save(update_fields=['subtotal', 'packaging_fee', 'total'])

            # Phase 5A Stage B: call the coordinator instead of the
            # legacy-only deduction helper.  place_order_inventory()
            # acquires Product locks in ascending pk order (level 2,
            # one ordered SELECT FOR UPDATE), snapshots inventory_mode
            # on every line, and routes each line to the correct ledger.
            # ValueError / RecipeIncompleteError propagate to the outer
            # except-ValueError handler exactly as before.
            place_order_inventory(order.pk, actor=request.user)

            # Broadcast new_order after totals are committed so the
            # cashier list always shows the correct amount.
            def _broadcast_pos_order():
                from apps.realtime.broker import publish as rt_publish
                rt_publish('new_order', {
                    'order_id':       order.pk,
                    'order_number':   order.order_number,
                    'queue_number':   order.queue_number,
                    'customer_name':  order.customer_name,
                    'order_type':     order.get_order_type_display(),
                    'total':          float(order.total),
                    'item_count':     order.items.count(),
                    'status':         order.status,
                    'status_display': order.get_status_display(),
                    'is_paid':        order.is_paid,
                    'created_at':     order.created_at.isoformat(),
                    'request_token':  order.request_token,
                })
            transaction.on_commit(_broadcast_pos_order)
    except ValueError as e:
        # The atomic block rolled back: no order, no items and no stock
        # change were persisted. Same friendly error as before.
        return JsonResponse({'success': False, 'error': str(e)})
    except IntegrityError:
        # A concurrent duplicate slipped past the token lookup: the unique
        # request_token (or order_number) constraint rejected the INSERT.
        # Replay the existing order when the token identifies one.
        if request_token:
            existing = Order.objects.filter(request_token=request_token).first()
            if existing:
                return JsonResponse({
                    'success': True,
                    'order_id': existing.pk,
                    'order_number': existing.order_number,
                    'duplicate': True,
                })
        return JsonResponse({
            'success': False,
            'error': 'Order could not be created. Please try again.',
        })

    return JsonResponse({'success': True, 'order_id': order.pk, 'order_number': order.order_number})


@login_required
@cashier_or_admin_required
@require_GET
def pos_draft_status(request):
    """Whether a POS draft's request_token already created an order.

    The POS client persists its current order (sessionStorage) so an
    accidental refresh can restore it. If the refresh raced a submission that
    actually succeeded server-side, the token matches an existing order -- the
    client must NOT restore that draft (the order is already placed). This is
    purely a read of the idempotency key; it never creates or changes orders.
    """
    token = request.GET.get('request_token') or ''
    if not token:
        return JsonResponse({'success': True, 'placed': False})
    order = Order.objects.filter(request_token=token).first()
    return JsonResponse({
        'success': True,
        'placed': bool(order),
        'order_number': order.order_number if order else None,
    })


@require_GET
def packaging_fee_preview(request):
    """
    Public API endpoint to preview packaging fee for a given order type and items.
    No login required — used by checkout and POS JS.
    """
    order_type = request.GET.get('order_type', 'dine_in')

    if order_type != 'takeout':
        # Only takeout receives the takeout packaging fee. Delivery has no
        # packaging-fee policy yet, so Phase 1 previews ₱0.00 for delivery.
        return JsonResponse({
            'packaging_fee': 0,
            'packaging_fee_formatted': '₱0.00',
            'fee_per_item': 0,
            'eligible_item_count': 0,
        })

    items_raw = request.GET.get('items', '[]')
    try:
        items_data = json.loads(items_raw)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid items parameter'}, status=400)

    # Validate the decoded structure before iterating: json.loads also accepts
    # strings, numbers, objects, and null, and iterating those would either
    # raise TypeError or walk a dict's keys. Only a JSON array is meaningful.
    if not isinstance(items_data, list):
        return JsonResponse(
            {'error': 'Invalid items parameter: expected a JSON array'},
            status=400,
        )

    # Collect valid (product_id, quantity) pairs, then resolve every product
    # in a single batched query instead of one lookup per item.
    pairs = []
    for item_data in items_data:
        # A non-object entry (string, number, null, array) has no fields.
        if not isinstance(item_data, dict):
            continue
        try:
            pairs.append((
                int(item_data['product_id']),
                int(item_data.get('quantity', 1)),
            ))
        except (KeyError, TypeError, ValueError):
            continue

    products_by_id = {
        product.pk: product
        for product in Product.objects.select_related('category').filter(
            pk__in=[pid for pid, _ in pairs], is_active=True,
        )
    }
    # Pairs whose product is missing or inactive map to None; the shared
    # service skips them, matching the previous per-item skip behaviour.
    products = [(products_by_id.get(pid), qty) for pid, qty in pairs]

    total_fee, charged_units = calculate_packaging_fee_for_items(products)

    return JsonResponse({
        'packaging_fee': float(total_fee),
        'packaging_fee_formatted': f'₱{total_fee:.2f}',
        # Fees are per product, so there is no single per-item rate. The
        # charged units let the checkout note explain the amount.
        'fee_per_item': (
            float(total_fee / charged_units) if charged_units else 0
        ),
        'eligible_item_count': charged_units,
    })


# ========== QUEUE / TRACKER VIEWS ==========

def order_tracker(request, tracking_token):
    """Customer-facing live order tracker. No login required.

    Access is gated by the order's cryptographically random tracking_token
    (URL-safe, ~256 bits of entropy) rather than the predictable order_number,
    so one customer cannot enumerate another customer's order details.  The
    order_number is still displayed on the page and used for the queue board
    and staff workflows — it is just not the access key for this endpoint.
    """
    try:
        order = get_object_or_404(
            Order.objects.only(
                'order_number', 'queue_number', 'status',
                'customer_name', 'customer_phone', 'order_type', 'table_number',
                'delivery_address', 'barangay', 'landmark',
                'packaging_fee', 'delivery_fee', 'total', 'created_at',
                'tracking_token', 'is_paid', 'payment_method', 'gcash_status',
                'delivery_confirmed_at',
            ),
            tracking_token=tracking_token,
        )
    except Http404:
        return _token_not_found(request)
    items = order.items.only(
        'product_name', 'size', 'quantity', 'subtotal',
    )
    quotations = []
    current_quotation = None
    approved_quotation = None
    if order.order_type == 'delivery':
        quotations = list(order.quotations.order_by('version'))
        approved_quotation = next(
            (q for q in reversed(quotations) if q.status == 'approved'), None,
        )
        current_quotation = get_active_quotation(order)
        if current_quotation is None and quotations:
            current_quotation = quotations[-1]
    return _no_store(render(request, 'orders/order_tracker.html', {
        'order': order,
        'items': items,
        'queue_position': order.get_queue_position(),
        'quotations': quotations,
        'current_quotation': current_quotation,
        'approved_quotation': approved_quotation,
    }))


# The public queue board is visible to anyone in the store. Customer names are
# shown as a short display label (the board's own 12-character convention), so
# the full name is never sent to a public page or API response.
QUEUE_DISPLAY_NAME_LIMIT = 12


def _queue_display_name(name):
    """Return the display-safe customer label used on the public board."""
    value = name if isinstance(name, str) else ''
    return value[:QUEUE_DISPLAY_NAME_LIMIT]


def queue_board(request):
    """Public queue display board for in-store screens. No login required."""
    from .services import kitchen_eligible_order_q
    today = timezone.localdate()
    # only() limits each row to the three fields the template renders.
    _board_fields = ('queue_number', 'customer_name', 'order_type')
    eligible = kitchen_eligible_order_q()
    preparing_orders = list(
        Order.objects
        .filter(eligible, status='preparing', created_at__date=today)
        .only(*_board_fields)
        .order_by('created_at')[:20]
    )
    ready_orders = list(
        Order.objects
        .filter(eligible, status='ready', created_at__date=today)
        .only(*_board_fields)
        .order_by('created_at')[:20]
    )
    # Replace the name in memory only (never saved): the server-rendered board
    # must not expose a full name either. The template still reads the same
    # attribute, so its markup is unchanged.
    for order in preparing_orders + ready_orders:
        order.customer_name = _queue_display_name(order.customer_name)
    return render(request, 'orders/queue_board.html', {
        'preparing_orders': preparing_orders,
        'ready_orders': ready_orders,
    })


def api_track_order(request, tracking_token):
    """AJAX polling endpoint for order tracker. No login required.

    Looks up the order by its cryptographically random tracking_token so
    enumeration of order numbers cannot expose other customers' data.
    Returns only the fields the tracker UI needs — no payment amounts,
    cashier info, or internal flags are included.
    """
    try:
        order = Order.objects.only(
            'order_number', 'queue_number', 'customer_name',
            'order_type', 'status', 'table_number',
            # created_at is required by get_queue_position() — must be in
            # only() to avoid a deferred-field lazy-load on every poll.
            'created_at', 'queued_at', 'ready_at',
        ).get(tracking_token=tracking_token)
    except Order.DoesNotExist:
        return _poll_json({'error': 'Order not found'}, status=404)

    queue_position = order.get_queue_position()

    if order.status == 'awaiting_payment':
        estimated_minutes = max(1, (queue_position - 1) * 3)
    elif order.status == 'preparing':
        estimated_minutes = 3
    else:
        estimated_minutes = None

    return _poll_json({
        'order_number':       order.order_number,
        'queue_number':       order.queue_number,
        'customer_name':      order.customer_name,
        'order_type':         order.order_type,
        'order_type_display': order.get_order_type_display(),
        'status':             order.status,
        'status_display':     order.get_status_display(),
        'status_emoji':       order.status_emoji,
        'queue_position':     queue_position,
        'estimated_minutes':  estimated_minutes,
        'table_number':       order.table_number or '',
        'created_at':         order.created_at.isoformat(),
        'queued_at':          order.queued_at.isoformat() if order.queued_at else None,
        'ready_at':           order.ready_at.isoformat() if order.ready_at else None,
        'is_final':           order.status in ['completed', 'cancelled'],
    })


def api_queue_board(request):
    """AJAX polling endpoint for queue board. No login required.

    Customer names are reduced to the board's short display label before they
    are serialized, so the public response never contains a full name. The
    response is marked no-store: a cached board snapshot could keep showing
    orders that have already left the queue.
    """
    from .services import kitchen_eligible_order_q
    today = timezone.localdate()
    eligible = kitchen_eligible_order_q()

    preparing = list(
        Order.objects.filter(eligible, status='preparing', created_at__date=today)
        .order_by('created_at')
        .values('order_number', 'queue_number', 'customer_name', 'order_type', 'created_at')[:20]
    )
    ready = list(
        Order.objects.filter(eligible, status='ready', created_at__date=today)
        .order_by('created_at')
        .values('order_number', 'queue_number', 'customer_name', 'order_type', 'ready_at')[:20]
    )
    queued_count = Order.objects.filter(
        eligible, status__in=['awaiting_payment', 'preparing'],
        created_at__date=today,
    ).distinct().count()

    # Serialize datetime fields and replace the name with its display label.
    for item in preparing:
        item['created_at'] = item['created_at'].isoformat() if item['created_at'] else None
        item['customer_name'] = _queue_display_name(item['customer_name'])
    for item in ready:
        item['ready_at'] = item['ready_at'].isoformat() if item['ready_at'] else None
        item['customer_name'] = _queue_display_name(item['customer_name'])

    return _poll_json({
        'preparing':     preparing,
        'ready':         ready,
        'waiting_count': queued_count,
        'last_updated':  timezone.now().isoformat(),
    })


@login_required
@cashier_or_admin_required
def quick_status_advance(request, pk):
    """One-click status advance for cashier order list. POST only."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    # Use a row-level lock so two concurrent taps/clicks on the same order
    # cannot both read the same next_status and each advance it once (which
    # would skip a step). The lock serialises the two requests: the first
    # writes the new status, the second re-reads the already-advanced order
    # and either advances it to the correct next step (if one exists) or
    # returns 'Already final state'. Both outcomes are correct; neither
    # applies the same transition twice.
    #
    # Phase 6B: wrap in try/except so coordinator ValueError exceptions
    # (e.g. InconsistentInventoryStateError from consumption) are caught
    # outside the transaction, after rollback, and returned as JSON errors.
    try:
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
            next_status = order.next_status

            if not next_status:
                return JsonResponse({'success': False, 'error': 'Already final state'})

            # Confirm the computed next step is still a valid transition given the
            # locked status (belt-and-suspenders: next_status already encodes the
            # forward-only flow, but validate_status_transition() is the single
            # authoritative check for the whole module).  Pass the full order so
            # the payment-gate rule is also enforced here.
            try:
                validate_status_transition(order.status, next_status, order=order)
            except ValueError as e:
                return JsonResponse({'success': False, 'error': str(e)})

            # Capture the current status before advancing so the audit entry
            # records the accurate before/after transition.
            prev_status = order.status

            now = timezone.now()
            if next_status == 'ready':
                order.ready_at = now
            if next_status == 'completed':
                order.completed_at = now
                # Preserve the COD collector for delivery cash orders.
                if not (
                    order.order_type == 'delivery'
                    and order.payment_method == 'cash'
                ):
                    order.cashier = request.user

            # Phase 6B: coordinator now consumes ingredients on preparing → ready
            # and asserts settlement on ready → completed.
            on_status_changed(order.pk, next_status, actor=request.user)

            order.status = next_status
            order.save()

            # ── Audit log ────────────────────────────────────────────────────
            # Placed inside the transaction so the audit entry rolls back if the
            # save fails. quick_status_advance only moves forward (never cancels),
            # so order.status_changed is always the correct action here.
            log_action(
                request.user, 'order.status_changed', order,
                detail=f'{prev_status} → {next_status}',
            )
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    return JsonResponse({
        'success':          True,
        'new_status':       next_status,
        'new_status_display': order.get_status_display(),
        'order_number':     order.order_number,
    })


# ── Mobile badge: awaiting-payment count ──────────────────────────────────────

@require_GET
@poll_staff_required
def api_awaiting_payment_count(request):
    """Return the awaiting-payment orders as a count plus their primary keys.

    Used exclusively by the staff notification badge.  The response is minimal
    by design — primary keys only, no order numbers, customer information,
    payment details, or tracking tokens.

    The ids make the badge reconcilable: the client replaces its membership
    set with this snapshot and replays the local events it saw while the
    request was in flight, instead of trusting an increment/decrement counter.
    One query returns both values, so ``count`` can never disagree with
    ``ids`` (two queries could straddle a commit).
    """
    ids = list(
        Order.objects.filter(status='awaiting_payment')
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    # Same no-store policy as the other polling responses (_poll_json): a
    # cached badge count would show a stale number after the badge moved.
    return _poll_json({'count': len(ids), 'ids': ids})


# ── Customer digital receipts ──────────────────────────────────────────────────

def customer_receipt(request, tracking_token):
    """Customer-facing digital receipt page.  No login required.

    Accessible only when order.is_paid is True — enforced server-side,
    not just by hiding buttons in the UI.

    The GCash screenshot (gcash_proof) is never sent to the template or
    exposed in the response.

    Access is gated by the cryptographically random tracking_token — the same
    mechanism used by order_tracker and all other customer-facing views.

    The URL carries that bearer token, so the response is marked no-store and
    must never be cached by a browser, proxy, or CDN.
    """
    try:
        order = get_object_or_404(
            Order.objects.only(
                'order_number', 'customer_name', 'customer_phone', 'order_type',
                'delivery_address', 'barangay', 'landmark', 'table_number',
                'status', 'is_paid', 'payment_method', 'amount_paid',
                'change_amount', 'subtotal', 'discount', 'packaging_fee',
                'delivery_fee', 'total', 'created_at', 'gcash_status',
                'gcash_reference', 'gcash_verified_at', 'paid_at',
                'tracking_token',
            ),
            tracking_token=tracking_token,
        )
    except Http404:
        return _token_not_found(request)

    # Server-side payment gate — NOT just a hidden button.
    if not order.is_paid:
        return _no_store(render(
            request,
            'orders/customer_receipt_unavailable.html',
            {'order': order},
            status=403,
        ))

    items = order.items.only(
        'product_name', 'size', 'quantity', 'unit_price', 'subtotal',
    )

    pdf_url = reverse('orders:customer_receipt_pdf', args=[tracking_token])

    return _no_store(render(request, 'orders/customer_receipt.html', {
        'order': order,
        'items': items,
        'pdf_url': pdf_url,
    }))


def customer_receipt_pdf(request, tracking_token):
    """Customer-facing receipt PDF download.  No login required.

    Generates a real PDF in memory using xhtml2pdf — does NOT rename an HTML
    file to .pdf.  Read-only: this view never modifies any order, payment,
    or inventory record.

    Same token validation and payment gate as customer_receipt.  The URL
    carries the bearer token, so every response path (success, 403, 500, 404)
    is marked no-store.
    """
    from io import BytesIO
    from django.template.loader import render_to_string
    from xhtml2pdf import pisa

    try:
        order = get_object_or_404(
            Order.objects.only(
                'order_number', 'customer_name', 'customer_phone', 'order_type',
                'delivery_address', 'barangay', 'landmark', 'table_number',
                'status', 'is_paid', 'payment_method', 'amount_paid',
                'change_amount', 'subtotal', 'discount', 'packaging_fee',
                'delivery_fee', 'total', 'created_at', 'gcash_status',
                'gcash_reference', 'gcash_verified_at', 'paid_at',
                'tracking_token',
            ),
            tracking_token=tracking_token,
        )
    except Http404:
        return _token_not_found(request)

    # Server-side payment gate — same as the HTML receipt view.
    if not order.is_paid:
        return _no_store(render(
            request,
            'orders/customer_receipt_unavailable.html',
            {'order': order},
            status=403,
        ))

    items = order.items.only(
        'product_name', 'size', 'quantity', 'unit_price', 'subtotal',
    )

    # Render the PDF-specific template to an HTML string.
    html_string = render_to_string('orders/customer_receipt_pdf.html', {
        'order': order,
        'items': items,
        'request': request,
    })

    # Convert the HTML string to a PDF byte stream in memory.
    # pisa.CreatePDF writes to the destination buffer and sets .err if
    # conversion fails.  Writing to disk is never needed.
    buffer = BytesIO()
    result = pisa.CreatePDF(html_string, dest=buffer)

    if result.err:
        # Never log tracking_token: it is the bearer credential for this
        # order's tracker/receipt. The PK and order number are safe ids.
        logger.error(
            'xhtml2pdf failed for order pk=%s number=%s: err=%s',
            order.pk, order.order_number, result.err,
        )
        from django.http import HttpResponse
        return _no_store(HttpResponse(
            'PDF could not be generated. Please try the HTML receipt instead.',
            status=500,
        ))

    pdf_bytes = buffer.getvalue()
    buffer.close()

    safe_order_number = order.order_number.replace('/', '-')
    filename = f'receipt-{safe_order_number}.pdf'

    from django.http import HttpResponse
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return _no_store(response)


# ── Phase 4: Customer delivery quotation approval ───────────────────────────

def _customer_quotation_redirect(request, tracking_token, level, message):
    getattr(messages, level)(request, message)
    return _no_store(redirect(
        'orders:customer_delivery_quotation', tracking_token=tracking_token,
    ))


@require_GET
def customer_delivery_quotation(request, tracking_token):
    """Customer page showing the current delivery quotation and history."""
    try:
        order = get_object_or_404(
            Order.objects.only(
                'order_number', 'customer_name', 'customer_phone', 'order_type',
                'status', 'delivery_address', 'barangay', 'landmark',
                'delivery_fee', 'quoted_delivery_fee', 'total', 'is_paid',
                'payment_method', 'gcash_status', 'delivery_confirmed_at',
                'tracking_token',
            ),
            tracking_token=tracking_token,
        )
    except Http404:
        return _token_not_found(request)

    quotations = list(order.quotations.select_related('zone').order_by('version'))
    approved_quotation = next(
        (q for q in reversed(quotations) if q.status == 'approved'), None,
    )
    active_quotation = next(
        (q for q in reversed(quotations)
         if q.status in ('quoted', 'approved')), None,
    )
    current_quotation = active_quotation or (quotations[-1] if quotations else None)
    can_respond = (
        order.order_type == 'delivery'
        and order.status not in ('completed', 'cancelled')
        and current_quotation is not None
        and current_quotation.status == 'quoted'
        and approved_quotation is None
    )
    return _no_store(render(request, 'orders/delivery_quotation_customer.html', {
        'order': order,
        'quotations': quotations,
        'current_quotation': current_quotation,
        'approved_quotation': approved_quotation,
        'can_respond': can_respond,
    }))


@require_POST
def customer_delivery_quotation_accept(request, tracking_token):
    try:
        initial = get_object_or_404(Order, tracking_token=tracking_token)
    except Http404:
        return _token_not_found(request)

    submitted_version = (request.POST.get('quotation_version') or '').strip()
    if not submitted_version:
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'Quotation version is missing. Please reload the page and try again.',
        )

    try:
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(), pk=initial.pk,
            )
            if order.order_type != 'delivery':
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'Quotations apply only to delivery orders.',
                )
            if order.status in ('completed', 'cancelled'):
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This order is no longer eligible for quotation acceptance.',
                )

            approved = (
                order.quotations.select_for_update()
                .filter(status='approved').order_by('-version').first()
            )
            if approved is not None:
                if submitted_version == str(approved.version):
                    return _customer_quotation_redirect(
                        request, tracking_token, 'info',
                        'This quotation is already approved.',
                    )
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This quotation is no longer current. Please reload the page.',
                )

            current = (
                order.quotations.select_for_update()
                .filter(status='quoted').order_by('-version').first()
            )
            if current is None:
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'No quotation is currently awaiting your acceptance.',
                )
            if submitted_version != str(current.version):
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This quotation is out of date. Please reload the page.',
                )

            total_error, _final_total = delivery_quotation_total_error(
                order, current.quoted_fee,
            )
            if total_error:
                return _customer_quotation_redirect(
                    request, tracking_token, 'error', total_error,
                )

            now = timezone.now()
            updated = DeliveryQuotation.objects.filter(
                pk=current.pk, order_id=order.pk, status='quoted',
            ).update(status='approved', approved_at=now)
            if updated != 1:
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This quotation could not be approved because its state '
                    'changed. Please reload the page.',
                )

            current.status = DeliveryQuotation.STATUS_APPROVED
            current.approved_at = now
            order.delivery_fee = current.quoted_fee
            order.calculate_total()

            log_action(
                request.user if request.user.is_authenticated else None,
                'delivery_quotation.approve', current,
                detail=(
                    f'order_id={order.pk}; order_number={order.order_number}; '
                    f'quotation_id={current.pk}; version={current.version}; '
                    f'quoted_fee={current.quoted_fee}'
                ),
                strict=True,
            )
    except IntegrityError:
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'This quotation could not be approved because of a conflicting '
            'change. Please reload the page and try again.',
        )
    except OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'The database was busy. Nothing was saved. Please try again.',
        )

    messages.success(request, 'Delivery quotation approved.')
    return _no_store(redirect(
        'orders:customer_delivery_quotation', tracking_token=tracking_token,
    ))


@require_POST
def customer_delivery_quotation_reject(request, tracking_token):
    try:
        initial = get_object_or_404(Order, tracking_token=tracking_token)
    except Http404:
        return _token_not_found(request)

    submitted_version = (request.POST.get('quotation_version') or '').strip()
    if not submitted_version:
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'Quotation version is missing. Please reload the page and try again.',
        )

    try:
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(), pk=initial.pk,
            )
            if order.order_type != 'delivery':
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'Quotations apply only to delivery orders.',
                )
            if order.status in ('completed', 'cancelled'):
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This order is no longer eligible for quotation rejection.',
                )

            current = (
                order.quotations.select_for_update()
                .filter(status='quoted').order_by('-version').first()
            )
            if current is None:
                latest = order.quotations.order_by('-version').first()
                if (
                    latest is not None
                    and latest.status == DeliveryQuotation.STATUS_REJECTED
                    and submitted_version == str(latest.version)
                ):
                    return _customer_quotation_redirect(
                        request, tracking_token, 'info',
                        'This quotation is already rejected.',
                    )
                if (
                    latest is not None
                    and latest.status == DeliveryQuotation.STATUS_APPROVED
                    and submitted_version == str(latest.version)
                ):
                    return _customer_quotation_redirect(
                        request, tracking_token, 'error',
                        'An approved quotation cannot be rejected.',
                    )
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'No quotation is currently awaiting your decision.',
                )
            if submitted_version != str(current.version):
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This quotation is out of date. Please reload the page.',
                )

            now = timezone.now()
            updated = DeliveryQuotation.objects.filter(
                pk=current.pk, order_id=order.pk, status='quoted',
            ).update(status='rejected', rejected_at=now)
            if updated != 1:
                return _customer_quotation_redirect(
                    request, tracking_token, 'error',
                    'This quotation could not be rejected because its state '
                    'changed. Please reload the page.',
                )

            current.status = DeliveryQuotation.STATUS_REJECTED
            current.rejected_at = now
            log_action(
                request.user if request.user.is_authenticated else None,
                'delivery_quotation.reject', current,
                detail=(
                    f'order_id={order.pk}; order_number={order.order_number}; '
                    f'quotation_id={current.pk}; version={current.version}; '
                    f'quoted_fee={current.quoted_fee}'
                ),
                strict=True,
            )
    except IntegrityError:
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'This quotation could not be rejected because of a conflicting '
            'change. Please reload the page and try again.',
        )
    except OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        return _customer_quotation_redirect(
            request, tracking_token, 'error',
            'The database was busy. Nothing was saved. Please try again.',
        )

    messages.success(request, 'Delivery quotation rejected.')
    return _no_store(redirect(
        'orders:customer_delivery_quotation', tracking_token=tracking_token,
    ))


# ── Phase 4: Staff delivery confirmation and COD collection ─────────────────

@login_required
@cashier_or_admin_required
@require_POST
def delivery_order_confirm(request, pk):
    """Staff confirms an eligible delivery order for kitchen preparation."""
    try:
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(), pk=pk,
            )
            if order.order_type != 'delivery':
                messages.error(
                    request, 'Only delivery orders can be confirmed for delivery.',
                )
                return redirect('orders:order_detail', pk=pk)
            if order.delivery_confirmed_at is not None:
                messages.info(request, 'This delivery order is already confirmed.')
                return redirect('orders:order_detail', pk=pk)

            error = delivery_confirmation_error(order)
            if error:
                messages.error(request, error)
                return redirect('orders:order_detail', pk=pk)

            now = timezone.now()
            order.delivery_confirmed_at = now
            order.delivery_confirmed_by = request.user
            try:
                validate_status_transition(
                    order.status, 'preparing', order=order,
                )
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('orders:order_detail', pk=pk)

            # Persist confirmation fields before on_status_changed(), which
            # re-reads the order under its own lock and validates the central
            # delivery rules again.
            order.save(update_fields=[
                'delivery_confirmed_at', 'delivery_confirmed_by',
            ])
            on_status_changed(order.pk, 'preparing', actor=request.user)
            order.status = 'preparing'
            order.cashier = request.user
            order.queued_at = now
            order.save()
            log_action(
                request.user, 'delivery_order.confirm', order,
                detail=(
                    f'order_number={order.order_number}; '
                    f'payment_method={order.payment_method}; '
                    f'delivery_fee={order.delivery_fee}; '
                    f'total={order.total}'
                ),
                strict=True,
            )
    except IntegrityError:
        messages.error(
            request,
            'Delivery confirmation could not be saved because of a '
            'conflicting database change. Please reload and try again.',
        )
        return redirect('orders:order_detail', pk=pk)
    except OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        messages.error(
            request,
            'The database was busy while confirming the delivery. '
            'Nothing was saved. Please try again.',
        )
        return redirect('orders:order_detail', pk=pk)

    messages.success(request, 'Delivery order confirmed and sent to the kitchen.')
    return redirect('orders:order_detail', pk=pk)


@login_required
@cashier_or_admin_required
@require_POST
def delivery_cod_collect(request, pk):
    """Record COD cash collection separately from order completion."""
    try:
        record_cod_collection(
            pk,
            request.POST.get('amount_paid'),
            request.user,
        )
    except Order.DoesNotExist:
        raise Http404('No Order matches the given query.')
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('orders:order_detail', pk=pk)
    except IntegrityError:
        messages.error(
            request,
            'COD collection could not be saved because of a conflicting '
            'database change. Please reload and try again.',
        )
        return redirect('orders:order_detail', pk=pk)
    except OperationalError as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        messages.error(
            request,
            'The database was busy while recording COD collection. '
            'Nothing was saved. Please try again.',
        )
        return redirect('orders:order_detail', pk=pk)

    messages.success(request, 'COD collection recorded.')
    return redirect('orders:order_detail', pk=pk)


# ── Phase 3: Staff delivery quotation management ─────────────────────────────

@login_required
@cashier_or_admin_required
@require_POST
def delivery_quotation_submit(request, pk):
    """Create version 1 or revise by appending a new quotation version."""
    try:
        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(of=('self',)).select_related(
                    'delivery_zone', 'cod_collection',
                ),
                pk=pk,
            )
            if order.order_type != 'delivery':
                messages.error(
                    request, 'Delivery quotations apply only to delivery orders.',
                )
                return redirect('orders:order_detail', pk=order.pk)
            if order.status in ('completed', 'cancelled'):
                messages.error(
                    request,
                    'Completed or cancelled orders cannot receive new quotations.',
                )
                return redirect('orders:order_detail', pk=order.pk)
            if order.quotations.filter(status='approved').exists():
                messages.error(
                    request,
                    'An approved quotation cannot be revised or replaced.',
                )
                return redirect('orders:order_detail', pk=order.pk)

            # Lock and recheck the latest quotation while holding the order
            # lock so the next version is serialized and cannot race.
            latest = (
                DeliveryQuotation.objects.select_for_update()
                .filter(order=order)
                .order_by('-version')
                .first()
            )
            is_revision = latest is not None
            next_version = latest.version + 1 if latest else 1

            form = DeliveryQuotationForm(
                request.POST, order=order, is_revision=is_revision,
            )
            if not form.is_valid():
                return render(
                    request, 'orders/order_detail.html',
                    _delivery_quotation_context(order, quotation_form=form),
                )

            quoted_fee = form.cleaned_data['quoted_fee']
            reason = form.cleaned_data['adjustment_reason']
            total_error, _final_total = delivery_quotation_total_error(
                order, quoted_fee,
            )
            if total_error:
                form.add_error('quoted_fee', total_error)
                return render(
                    request, 'orders/order_detail.html',
                    _delivery_quotation_context(order, quotation_form=form),
                )
            zone = order.delivery_zone
            area_snapshot = order.delivery_zone_area or order.barangay or ''

            # Supersede the previous current quoted quotation before creating
            # the new quoted row.  A rejected quotation remains rejected in
            # history and staff may issue a new quotation after rejection.
            superseded_latest = None
            if latest is not None and latest.status == DeliveryQuotation.STATUS_QUOTED:
                latest.status = DeliveryQuotation.STATUS_SUPERSEDED
                latest.superseded_at = timezone.now()
                latest.save(update_fields=['status', 'superseded_at'])
                superseded_latest = latest

            quotation = DeliveryQuotation.objects.create(
                order=order,
                version=next_version,
                status=DeliveryQuotation.STATUS_QUOTED,
                quoted_fee=quoted_fee,
                zone=zone,
                zone_name_snapshot=zone.name if zone else '',
                zone_area_snapshot=area_snapshot,
                zone_default_fee_snapshot=(
                    zone.default_fee if zone is not None else None
                ),
                adjustment_reason=reason,
                created_by=request.user,
            )

            if superseded_latest is not None:
                superseded_latest.superseded_by = quotation
                superseded_latest.save(update_fields=['superseded_by'])

            # Mirror only the quoted fee.  Order.delivery_fee stays zero and
            # the order total calculation is untouched in Phase 3.
            order.quoted_delivery_fee = quoted_fee
            order.save(update_fields=['quoted_delivery_fee'])

            action = (
                'delivery_quotation.revise' if is_revision
                else 'delivery_quotation.create'
            )
            log_action(
                request.user, action, quotation,
                detail=(
                    f'order_id={order.pk}; order_number={order.order_number}; '
                    f'quotation_id={quotation.pk}; version={next_version}; '
                    f'quoted_fee={quoted_fee}; '
                    f'zone={zone.name if zone else "none"}; '
                    f'reason={reason}'
                ),
                strict=True,
            )
    except IntegrityError:
        messages.error(
            request,
            'Quotation could not be saved because of a conflicting database '
            'change. Please reload the page and try again.',
        )
        return redirect('orders:order_detail', pk=pk)
    except OperationalError as exc:
        # SQLite does not provide effective select_for_update() locking.
        # Concurrent writers can fail with a lock/busy error instead of an
        # IntegrityError.  Handle only those lock errors; re-raise all other
        # OperationalErrors so real database faults are not hidden.
        if not _is_sqlite_lock_error(exc):
            raise
        messages.error(
            request,
            'The database was busy while saving the quotation. '
            'Nothing was saved. Please try again.',
        )
        return redirect('orders:order_detail', pk=pk)

    messages.success(
        request,
        f'Delivery quotation version {next_version} saved.',
    )
    return redirect('orders:order_detail', pk=order.pk)


# ── Phase 2: Delivery Zone management ───────────────────────────────────────

@login_required
@cashier_or_admin_required
def delivery_zone_list(request):
    zones = DeliveryZone.objects.prefetch_related('areas').order_by('name')
    return render(request, 'orders/delivery_zone_list.html', {
        'zones': zones,
        'can_manage_zones': request.user.is_admin_user,
    })


@login_required
@admin_required
def delivery_zone_create(request):
    form = DeliveryZoneForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                zone = form.save(commit=False)
                zone.created_by = request.user
                zone.updated_by = request.user
                zone.save()
                form._sync_areas(zone)
        except ValidationError as exc:
            form.add_error(None, ' '.join(exc.messages))
        else:
            log_action(
                request.user, 'delivery_zone.create', zone,
                detail=f'default_fee={zone.default_fee}',
            )
            messages.success(request, 'Delivery zone created.')
            return redirect('orders:delivery_zone_list')
    return render(request, 'orders/delivery_zone_form.html', {
        'form': form,
        'title': 'Add Delivery Zone',
        'zone': None,
    })


@login_required
@admin_required
def delivery_zone_edit(request, pk):
    zone = get_object_or_404(DeliveryZone, pk=pk)
    form = DeliveryZoneForm(request.POST or None, instance=zone)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                zone = form.save(commit=False)
                zone.updated_by = request.user
                zone.save()
                form._sync_areas(zone)
        except ValidationError as exc:
            form.add_error(None, ' '.join(exc.messages))
        else:
            log_action(
                request.user, 'delivery_zone.update', zone,
                detail=f'default_fee={zone.default_fee}',
            )
            messages.success(request, 'Delivery zone updated.')
            return redirect('orders:delivery_zone_list')
    return render(request, 'orders/delivery_zone_form.html', {
        'form': form,
        'title': 'Edit Delivery Zone',
        'zone': zone,
    })


@login_required
@admin_required
@require_POST
def delivery_zone_toggle_active(request, pk):
    with transaction.atomic():
        # Lock the zone row so two concurrent toggles cannot both read the
        # same state and write the same new state.
        zone = get_object_or_404(
            DeliveryZone.objects.select_for_update(), pk=pk,
        )
        zone.is_active = not zone.is_active
        zone.updated_by = request.user
        zone.save(update_fields=['is_active', 'updated_by', 'updated_at'])
        action = (
            'delivery_zone.activate' if zone.is_active
            else 'delivery_zone.deactivate'
        )
        log_action(request.user, action, zone)
    state = 'activated' if zone.is_active else 'deactivated'
    messages.success(request, f'Delivery zone "{zone.name}" {state}.')
    return redirect('orders:delivery_zone_list')
