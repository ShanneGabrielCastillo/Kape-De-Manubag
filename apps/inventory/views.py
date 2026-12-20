from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q
from django.http import JsonResponse
from django.core.paginator import Paginator
from .models import (
    IngredientMovementLog,
    InventoryItem,
    InventoryLog,
    UnitConversion,
    StockPurchase,
    StockPurchaseItem,
)
from .forms import (
    IngredientItemForm,
    IngredientEditForm,
    AdjustmentForm,
    WastageForm,
    PackagingItemForm,
    PackagingEditForm,
    PurchaseHeaderForm,
    PurchaseLineForm,
    PurchaseUnitForm,
)
from .services import (
    record_adjustment,
    record_wastage,
    InventoryServiceError,
    StaleExpectedQuantityError,
    ReservedConflictError,
    ExceedsAvailableError,
    FractionalPcsError,
    PurchaseLineError,
    record_purchase,
)
from apps.menu.models import Product
from apps.accounts.decorators import admin_required, cashier_or_admin_required
from apps.audit.services import log_action


@login_required
@cashier_or_admin_required
def inventory_list(request):
    # Phase 7B-3A: the legacy finished-product stock management page is
    # RETIRED — all active products are ingredient-tracked and their
    # sellable units come from recipes, not Product.stock_quantity.
    # The URL is retained as a safe compatibility redirect (staff
    # bookmarks / the dashboard low-stock card link may still point here):
    # a redirect shows no stock controls and cannot mutate anything.
    return redirect('inventory:ingredient_list')


@login_required
@cashier_or_admin_required
def restock_product(request, pk):
    # Phase 7B-3A: finished-product (legacy) restocking is RETIRED. The URL
    # is retained because external consumers (bookmarks, staff tooling)
    # cannot be ruled out, but every branch is NON-MUTATING:
    #   POST  -> 410 Gone with an explicit JSON error (never a fake success)
    #   GET   -> redirect to the ingredient inventory screen
    # This deliberately does NOT redirect the POST into another
    # stock-changing endpoint, and does not touch Product.stock_quantity,
    # InventoryLog, or the audit log.
    product = get_object_or_404(Product, pk=pk)
    if request.method == 'POST':
        return JsonResponse(
            {'success': False,
             'error': 'Finished-product stock restocking has been retired. '
                      'Manage ingredient and packaging stock from the '
                      'Ingredients and Packaging inventory pages.'},
            status=410,
        )
    return redirect('inventory:ingredient_list')


@login_required
@cashier_or_admin_required
def movement_log(request):
    """Stock Movements — current ingredient/packaging movement history.

    Phase 1.1: this is now the destination of the sidebar's Stock Movements
    link. Ingredient and packaging movements share one append-only model
    (IngredientMovementLog); each row renders the item's item_type so the two
    are distinguishable. The legacy finished-product InventoryLog history is
    NOT merged in here — it stays available read-only at inventory:legacy_log.

    Read-only: no query in this view mutates stock, movements or the audit log.
    """
    movements = (
        IngredientMovementLog.objects
        .select_related('inventory_item', 'performed_by', 'purchase_item')
        .order_by('-created_at', '-id')
    )

    q = request.GET.get('q', '').strip()
    if q:
        movements = movements.filter(
            Q(item_name__icontains=q) |
            Q(note__icontains=q) |
            Q(reason_code__icontains=q) |
            Q(order_number__icontains=q)
        )

    valid_types = [v for v, _ in IngredientMovementLog.MOVEMENT_TYPE_CHOICES]
    type_filter = request.GET.get('type', '').strip()
    if type_filter not in valid_types:
        type_filter = ''
    if type_filter:
        movements = movements.filter(movement_type=type_filter)

    valid_kinds = [v for v, _ in InventoryItem.ITEM_TYPE_CHOICES]
    kind_filter = request.GET.get('kind', '').strip()
    if kind_filter not in valid_kinds:
        kind_filter = ''
    if kind_filter:
        movements = movements.filter(inventory_item__item_type=kind_filter)

    paginator = Paginator(movements, 20)
    movements_page = paginator.get_page(request.GET.get('page', 1))
    return render(request, 'inventory/movement_log.html', {
        'movements': movements_page,
        'q': q,
        'type_filter': type_filter,
        'kind_filter': kind_filter,
        'type_choices': IngredientMovementLog.MOVEMENT_TYPE_CHOICES,
        'kind_choices': InventoryItem.ITEM_TYPE_CHOICES,
    })


@login_required
@cashier_or_admin_required
def legacy_inventory_log(request):
    """Legacy finished-product stock history (InventoryLog), read-only.

    Phase 1.1: retained so historical finished-product records stay
    inspectable at inventory:legacy_log. Never shows ingredient/packaging
    movements, and never mutates the legacy records.
    """
    logs = InventoryLog.objects.select_related('product', 'performed_by').order_by('-created_at')
    q = request.GET.get('q', '').strip()
    if q:
        logs = logs.filter(
            Q(product__name__icontains=q) |
            Q(reason__icontains=q) |
            Q(notes__icontains=q)
        )

    VALID_ACTIONS = [v for v, _ in InventoryLog.ACTION_CHOICES]
    action_filter = request.GET.get('action', '').strip()
    if action_filter not in VALID_ACTIONS:
        action_filter = ''
    if action_filter:
        logs = logs.filter(action=action_filter)

    VALID_SOURCES = [v for v, _ in InventoryLog.SOURCE_CHOICES]
    source_filter = request.GET.get('source', '').strip()
    if source_filter not in VALID_SOURCES:
        source_filter = ''
    if source_filter:
        logs = logs.filter(source=source_filter)

    paginator = Paginator(logs, 10)
    page = request.GET.get('page', 1)
    logs_page = paginator.get_page(page)
    return render(request, 'inventory/log.html', {
        'logs': logs_page,
        'q': q,
        'action_filter': action_filter,
        'source_filter': source_filter,
        'action_choices': InventoryLog.ACTION_CHOICES,
        'source_choices': InventoryLog.SOURCE_CHOICES,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2B-A — Ingredient Inventory Listing and Creation
# ═══════════════════════════════════════════════════════════════════════════════


@login_required
@cashier_or_admin_required
def ingredient_list(request):
    """
    List InventoryItem records whose item_type is 'ingredient'.

    Packaging items have their own page (packaging_list) and are excluded
    here at the queryset level, so they can never appear on this page.

    Summary cards reflect the ingredient catalog before any filter is applied.
    Supports text search (name icontains) and status filter.
    """
    base_qs = InventoryItem.objects.filter(
        item_type=InventoryItem.ITEM_TYPE_INGREDIENT
    ).order_by('name')

    # Summary counts computed on the full ingredient queryset before filtering.
    counts = base_qs.aggregate(
        total=Count('id'),
        inactive=Count('id', filter=Q(is_active=False)),
    )

    # Low-stock: available_quantity <= low_stock_threshold and is_active.
    # available_quantity is derived (on_hand - reserved), computed in Python
    # because it is not a stored column.  For the count card we compute it
    # via annotation.
    annotated = base_qs.filter(is_active=True).annotate(
        available=ExpressionWrapper(
            F('on_hand_quantity') - F('reserved_quantity'),
            output_field=DecimalField(max_digits=14, decimal_places=3),
        )
    )
    low_stock_count = annotated.filter(
        available__lte=F('low_stock_threshold')
    ).count()

    items = base_qs

    # ── Text search ───────────────────────────────────────────────────────────
    q = request.GET.get('q', '').strip()
    if q:
        items = items.filter(name__icontains=q)

    # ── Active/inactive filter ────────────────────────────────────────────────
    VALID_STATUS = ('active', 'inactive')
    status_filter = request.GET.get('status', '').strip()
    if status_filter not in VALID_STATUS:
        status_filter = ''
    if status_filter == 'active':
        items = items.filter(is_active=True)
    elif status_filter == 'inactive':
        items = items.filter(is_active=False)

    return render(request, 'inventory/ingredient_list.html', {
        'items': items,
        'total_count': counts['total'],
        'inactive_count': counts['inactive'],
        'low_stock_count': low_stock_count,
        'q': q,
        'status_filter': status_filter,
    })


@login_required
@cashier_or_admin_required
def ingredient_create(request):
    """
    Create a new ingredient InventoryItem.

    The item_type is forced to 'ingredient' server-side — the form does not
    expose it, and a submitted item_type of anything else is rejected. This
    prevents creating a packaging material through this endpoint.

    GET:  renders an empty IngredientItemForm.
    POST: validates, saves, audits, and redirects to ingredient_list.

    Uses the model's built-in full_clean() validation so all DB constraints
    (case-insensitive name uniqueness, non-negative quantities, valid type/unit)
    surface as user-friendly form errors rather than 500 errors.
    """
    if request.method == 'POST':
        form = IngredientItemForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    item = form.save()
                    log_action(
                        request.user,
                        'inventory.ingredient_create',
                        item,
                        detail=(
                            f'{item.get_item_type_display()} "{item.name}" '
                            f'({item.on_hand_quantity} {item.base_unit} on hand)'
                        ),
                    )
            except IntegrityError:
                # Catches DB-level constraint violations (e.g. a duplicate
                # name that slipped past model validation on a race condition).
                messages.error(
                    request,
                    'Could not save the item due to a database conflict. '
                    'The name may already exist. Please check and try again.',
                )
                return render(request, 'inventory/ingredient_form.html', {
                    'form': form,
                    'title': 'Add Ingredient',
                })
            messages.success(
                request,
                f'"{item.name}" has been added to the ingredient inventory.',
            )
            return redirect('inventory:ingredient_list')
    else:
        form = IngredientItemForm()

    return render(request, 'inventory/ingredient_form.html', {
        'form': form,
        'title': 'Add Ingredient',
    })


@login_required
@cashier_or_admin_required
def ingredient_edit(request, pk):
    """Edit an ingredient's Active/Inactive status."""
    item = get_object_or_404(
        InventoryItem, pk=pk, item_type=InventoryItem.ITEM_TYPE_INGREDIENT,
    )
    if request.method == 'POST':
        form = IngredientEditForm(request.POST, instance=item)
        if form.is_valid():
            with transaction.atomic():
                item = form.save(commit=False)
                item.save(update_fields=['is_active', 'updated_at'])
                log_action(
                    request.user,
                    'inventory.ingredient_edit',
                    item,
                    detail=(
                        f'Ingredient "{item.name}" set '
                        f'{"active" if item.is_active else "inactive"}'
                    ),
                )
            messages.success(request, f'"{item.name}" has been updated.')
            return redirect('inventory:ingredient_list')
    else:
        form = IngredientEditForm(instance=item)

    return render(request, 'inventory/ingredient_edit_form.html', {
        'form': form,
        'item': item,
        'title': f'Edit Ingredient: {item.name}',
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2B-B — Ingredient Stock Adjustment and Wastage Recording
# ═══════════════════════════════════════════════════════════════════════════════


@login_required
@cashier_or_admin_required
def ingredient_adjust(request, pk):
    """
    Adjust the physical on-hand quantity of an InventoryItem.

    Uses record_adjustment() from services.py, which:
      - Accepts the desired *new absolute* on-hand quantity (not a delta).
      - Requires the value the staff member last read (expected_on_hand) as
        an optimistic-concurrency guard.
      - Raises StaleExpectedQuantityError if someone else changed stock since
        the page was loaded — the user must reload and try again.
      - Raises ReservedConflictError if the new quantity would fall below the
        currently reserved quantity.
      - Raises InventoryServiceError for a no-op or negative target.

    The form carries a hidden `expected_on_hand` field pre-filled at GET time.
    POST reads it back and passes it to the service.
    """
    item = get_object_or_404(InventoryItem, pk=pk,
                            item_type=InventoryItem.ITEM_TYPE_INGREDIENT)

    if request.method == 'POST':
        form = AdjustmentForm(request.POST, item=item)
        if form.is_valid():
            new_on_hand     = form.cleaned_data['new_on_hand']
            expected        = form.cleaned_data['expected_on_hand']
            reason_code     = form.cleaned_data['reason_code']
            note            = form.cleaned_data['note']
            try:
                with transaction.atomic():
                    movement = record_adjustment(
                        inventory_item_id=item.pk,
                        new_on_hand=new_on_hand,
                        expected_on_hand=expected,
                        reason_code=reason_code,
                        note=note,
                        performed_by=request.user,
                    )
                    log_action(
                        request.user,
                        'inventory.ingredient_adjust',
                        item,
                        detail=(
                            f'"{item.name}": {movement.on_hand_before} → '
                            f'{movement.on_hand_after} {item.base_unit} '
                            f'(reason: {reason_code or note or "—"})'
                        ),
                    )
            except StaleExpectedQuantityError as exc:
                messages.warning(request, str(exc))
                return redirect('inventory:ingredient_adjust', pk=pk)
            except (ReservedConflictError, InventoryServiceError) as exc:
                messages.error(request, str(exc))
                return render(request, 'inventory/ingredient_adjust.html', {
                    'item': item,
                    'form': form,
                })
            messages.success(
                request,
                f'Stock for "{item.name}" adjusted to '
                f'{movement.on_hand_after} {item.base_unit}.',
            )
            return redirect('inventory:ingredient_list')
    else:
        form = AdjustmentForm(item=item)

    return render(request, 'inventory/ingredient_adjust.html', {
        'item': item,
        'form': form,
    })


@login_required
@cashier_or_admin_required
def ingredient_record_wastage(request, pk):
    """
    Record a wastage / spoilage event for an InventoryItem.

    Uses record_wastage() from services.py, which:
      - Accepts a positive quantity to write off from available (non-reserved)
        stock.
      - Raises ExceedsAvailableError if the quantity exceeds (on_hand - reserved).
      - Raises InventoryServiceError for zero or negative quantities.

    Wastage only reduces on_hand; reserved_quantity is never touched here.
    Waste of reserved stock must go through order cancellation.
    """
    item = get_object_or_404(InventoryItem, pk=pk,
                            item_type=InventoryItem.ITEM_TYPE_INGREDIENT)

    if request.method == 'POST':
        form = WastageForm(request.POST, item=item)
        if form.is_valid():
            quantity    = form.cleaned_data['quantity']
            reason_code = form.cleaned_data['reason_code']
            note        = form.cleaned_data['note']
            try:
                with transaction.atomic():
                    movement = record_wastage(
                        inventory_item_id=item.pk,
                        quantity=quantity,
                        reason_code=reason_code,
                        note=note,
                        performed_by=request.user,
                    )
                    log_action(
                        request.user,
                        'inventory.ingredient_wastage',
                        item,
                        detail=(
                            f'"{item.name}": −{quantity} {item.base_unit} wasted '
                            f'(reason: {reason_code or note or "—"})'
                        ),
                    )
            except (ExceedsAvailableError, InventoryServiceError) as exc:
                messages.error(request, str(exc))
                return render(request, 'inventory/ingredient_wastage.html', {
                    'item': item,
                    'form': form,
                })
            messages.success(
                request,
                f'{quantity} {item.base_unit} of "{item.name}" recorded as wastage.',
            )
            return redirect('inventory:ingredient_list')
    else:
        form = WastageForm(item=item)

    return render(request, 'inventory/ingredient_wastage.html', {
        'item': item,
        'form': form,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2B-C — Packaging Inventory Management
# ═══════════════════════════════════════════════════════════════════════════════


@login_required
@cashier_or_admin_required
def packaging_list(request):
    """
    List all InventoryItem records whose item_type is 'packaging'.

    Mirrors ingredient_list but is filtered to packaging items only.
    Summary cards, search, and status filters follow the same pattern.
    """
    base_qs = InventoryItem.objects.filter(
        item_type=InventoryItem.ITEM_TYPE_PACKAGING
    ).order_by('name')

    counts = base_qs.aggregate(
        total=Count('id'),
        inactive=Count('id', filter=Q(is_active=False)),
    )

    annotated = base_qs.filter(is_active=True).annotate(
        available=ExpressionWrapper(
            F('on_hand_quantity') - F('reserved_quantity'),
            output_field=DecimalField(max_digits=14, decimal_places=3),
        )
    )
    low_stock_count = annotated.filter(
        available__lte=F('low_stock_threshold')
    ).count()

    items = base_qs

    q = request.GET.get('q', '').strip()
    if q:
        items = items.filter(name__icontains=q)

    VALID_STATUS = ('active', 'inactive')
    status_filter = request.GET.get('status', '').strip()
    if status_filter not in VALID_STATUS:
        status_filter = ''
    if status_filter == 'active':
        items = items.filter(is_active=True)
    elif status_filter == 'inactive':
        items = items.filter(is_active=False)

    return render(request, 'inventory/packaging_list.html', {
        'items': items,
        'total_count': counts['total'],
        'inactive_count': counts['inactive'],
        'low_stock_count': low_stock_count,
        'q': q,
        'status_filter': status_filter,
    })


@login_required
@cashier_or_admin_required
def packaging_create(request):
    """
    Create a new packaging InventoryItem.

    The item_type is forced to 'packaging' server-side regardless of
    any submitted value — the form does not expose item_type at all.
    This prevents creating an ingredient through this endpoint.
    """
    if request.method == 'POST':
        form = PackagingItemForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    item = InventoryItem.objects.create(
                        name=form.cleaned_data['name'],
                        item_type=InventoryItem.ITEM_TYPE_PACKAGING,   # forced, not from form
                        base_unit=form.cleaned_data['base_unit'],
                        on_hand_quantity=form.cleaned_data['on_hand_quantity'],
                        low_stock_threshold=form.cleaned_data['low_stock_threshold'],
                        description=form.cleaned_data.get('description', ''),
                        is_active=True,
                        # reserved_quantity defaults to 0 — never set through this form
                    )
                    log_action(
                        request.user,
                        'inventory.packaging_create',
                        item,
                        detail=(
                            f'Packaging "{item.name}" '
                            f'({item.on_hand_quantity} {item.base_unit} on hand)'
                        ),
                    )
            except IntegrityError:
                messages.error(
                    request,
                    'Could not save the item due to a database conflict. '
                    'The name may already exist. Please check and try again.',
                )
                return render(request, 'inventory/packaging_form.html', {
                    'form': form,
                    'title': 'Add Packaging Item',
                })
            messages.success(
                request,
                f'"{item.name}" has been added to the packaging inventory.',
            )
            return redirect('inventory:packaging_list')
    else:
        form = PackagingItemForm()

    return render(request, 'inventory/packaging_form.html', {
        'form': form,
        'title': 'Add Packaging Item',
    })


@login_required
@cashier_or_admin_required
def packaging_edit(request, pk):
    """Edit a packaging item's Active/Inactive status."""
    item = get_object_or_404(
        InventoryItem, pk=pk, item_type=InventoryItem.ITEM_TYPE_PACKAGING,
    )
    if request.method == 'POST':
        form = PackagingEditForm(request.POST, item=item)
        if form.is_valid():
            with transaction.atomic():
                item.is_active = form.cleaned_data['is_active']
                item.save(update_fields=['is_active', 'updated_at'])
                log_action(
                    request.user,
                    'inventory.packaging_edit',
                    item,
                    detail=(
                        f'Packaging "{item.name}" set '
                        f'{"active" if item.is_active else "inactive"}'
                    ),
                )
            messages.success(request, f'"{item.name}" has been updated.')
            return redirect('inventory:packaging_list')
    else:
        form = PackagingEditForm(item=item)

    return render(request, 'inventory/packaging_edit_form.html', {
        'form': form,
        'item': item,
        'title': f'Edit Packaging Item: {item.name}',
    })


@login_required
@cashier_or_admin_required
def packaging_adjust(request, pk):
    """
    Adjust the physical on-hand quantity of a packaging InventoryItem.

    Identical logic to ingredient_adjust, scoped to packaging items.
    Uses record_adjustment() — the only permitted stock-adjustment path.
    """
    item = get_object_or_404(InventoryItem, pk=pk, item_type=InventoryItem.ITEM_TYPE_PACKAGING)

    if request.method == 'POST':
        form = AdjustmentForm(request.POST, item=item)
        if form.is_valid():
            new_on_hand = form.cleaned_data['new_on_hand']
            expected    = form.cleaned_data['expected_on_hand']
            reason_code = form.cleaned_data['reason_code']
            note        = form.cleaned_data['note']
            try:
                with transaction.atomic():
                    movement = record_adjustment(
                        inventory_item_id=item.pk,
                        new_on_hand=new_on_hand,
                        expected_on_hand=expected,
                        reason_code=reason_code,
                        note=note,
                        performed_by=request.user,
                    )
                    log_action(
                        request.user,
                        'inventory.packaging_adjust',
                        item,
                        detail=(
                            f'"{item.name}": {movement.on_hand_before} → '
                            f'{movement.on_hand_after} {item.base_unit} '
                            f'(reason: {reason_code or note or "—"})'
                        ),
                    )
            except StaleExpectedQuantityError as exc:
                messages.warning(request, str(exc))
                return redirect('inventory:packaging_adjust', pk=pk)
            except (ReservedConflictError, InventoryServiceError) as exc:
                messages.error(request, str(exc))
                return render(request, 'inventory/packaging_adjust.html', {
                    'item': item,
                    'form': form,
                })
            messages.success(
                request,
                f'Stock for "{item.name}" adjusted to '
                f'{movement.on_hand_after} {item.base_unit}.',
            )
            return redirect('inventory:packaging_list')
    else:
        form = AdjustmentForm(item=item)

    return render(request, 'inventory/packaging_adjust.html', {
        'item': item,
        'form': form,
    })


@login_required
@cashier_or_admin_required
def packaging_record_wastage(request, pk):
    """
    Record a wastage event for a packaging InventoryItem.

    Identical logic to ingredient_record_wastage, scoped to packaging items.
    Uses record_wastage() — the only permitted wastage path.
    """
    item = get_object_or_404(InventoryItem, pk=pk, item_type=InventoryItem.ITEM_TYPE_PACKAGING)

    if request.method == 'POST':
        form = WastageForm(request.POST, item=item)
        if form.is_valid():
            quantity    = form.cleaned_data['quantity']
            reason_code = form.cleaned_data['reason_code']
            note        = form.cleaned_data['note']
            try:
                with transaction.atomic():
                    movement = record_wastage(
                        inventory_item_id=item.pk,
                        quantity=quantity,
                        reason_code=reason_code,
                        note=note,
                        performed_by=request.user,
                    )
                    log_action(
                        request.user,
                        'inventory.packaging_wastage',
                        item,
                        detail=(
                            f'"{item.name}": −{quantity} {item.base_unit} wasted '
                            f'(reason: {reason_code or note or "—"})'
                        ),
                    )
            except (ExceedsAvailableError, InventoryServiceError) as exc:
                messages.error(request, str(exc))
                return render(request, 'inventory/packaging_wastage.html', {
                    'item': item,
                    'form': form,
                })
            messages.success(
                request,
                f'{quantity} {item.base_unit} of "{item.name}" recorded as wastage.',
            )
            return redirect('inventory:packaging_list')
    else:
        form = WastageForm(item=item)

    return render(request, 'inventory/packaging_wastage.html', {
        'item': item,
        'form': form,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 3-3 — Purchase Management UI
# ═══════════════════════════════════════════════════════════════════════════════


@login_required
@cashier_or_admin_required
def purchase_create(request):
    """
    Record a new stock purchase with one or more purchase lines.

    GET:  Renders the purchase form with empty header and no lines.
          Generates a fresh UUID idempotency key embedded in the header form.

    POST: Validates header + line data.  For each line, looks up the
          UnitConversion server-side (never trusts a client-submitted factor).
          Calls record_purchase() with the resolved data.  On success, redirects
          to the purchase detail page.

    Idempotency key design:
    - The UUID is a field on PurchaseHeaderForm (hidden), generated on GET and
      preserved across POST re-renders via the form's own POST data.
    - It is validated as a real UUID4 by the form's clean_idempotency_key().
    - A network retry that re-POSTs the same form body will carry the same key;
      record_purchase() handles that safely.
    - A browser refresh of a successful redirect lands on the detail page (302),
      so there is no automatic re-submission.
    - A deliberate manual reload and re-submit on the create page would re-POST
      the same key. record_purchase() idempotency ensures this is safe: the
      service returns the already-committed purchase unchanged.
    - Disabling the submit button is a convenience, not a security boundary.
      The service is the authoritative safeguard.

    Form data preservation on validation failure:
    - Header form fields (date, notes) are preserved via bound form data.
    - Line data is passed back through 'line_initial' so the JS can
      reinstate item, unit, and quantity selections.
    - Errors are displayed per-line using messages.
    """
    import uuid
    import json

    if request.method == 'POST':
        header_form = PurchaseHeaderForm(request.POST)

        # Parse line data from POST.  Lines are submitted as:
        #   lines[0][inventory_item_id], lines[0][purchase_unit_id],
        #   lines[0][purchase_quantity], lines[0][note], …
        line_forms = []
        idx = 0
        while f'lines[{idx}][inventory_item_id]' in request.POST:
            prefix_data = {
                'inventory_item_id': request.POST.get(f'lines[{idx}][inventory_item_id]', ''),
                'purchase_unit_id':  request.POST.get(f'lines[{idx}][purchase_unit_id]', ''),
                'purchase_quantity': request.POST.get(f'lines[{idx}][purchase_quantity]', ''),
                'note':              request.POST.get(f'lines[{idx}][note]', ''),
            }
            line_forms.append(PurchaseLineForm(prefix_data))
            idx += 1

        # Idempotency key comes from the validated header form.
        # We peek at the raw POST value before full validation so we can
        # return it on re-render even if other header fields failed.
        raw_key = request.POST.get('idempotency_key', '').strip()
        try:
            uuid.UUID(raw_key, version=4)
            idempotency_key = raw_key
        except (ValueError, AttributeError):
            # Invalid key in POST — generate a new one for the re-render.
            idempotency_key = str(uuid.uuid4())

        if not line_forms:
            messages.error(request, 'Add at least one purchase line before saving.')
            header_form.is_valid()  # populate cleaned_data even on error
            return _render_purchase_create(request, header_form, [], idempotency_key)

        header_valid = header_form.is_valid()
        lines_valid  = all(lf.is_valid() for lf in line_forms)

        # Resolve conversions server-side for each valid line.
        resolved_lines     = []
        conversion_errors  = []
        if lines_valid:
            for i, lf in enumerate(line_forms):
                try:
                    uc = lf.resolve_conversion()
                    resolved_lines.append({
                        'inventory_item_id': lf.cleaned_data['inventory_item_id'],
                        'purchase_unit':     uc.purchase_unit,
                        'purchase_quantity': lf.cleaned_data['purchase_quantity'],
                        'conversion_factor': uc.conversion_factor,
                        # Pass the PK so record_purchase() can re-lock and
                        # re-validate the conversion inside its write transaction,
                        # catching races where an admin deletes or deactivates
                        # the conversion after the view resolved it.
                        'unit_conversion_id': uc.pk,
                        'note':              lf.cleaned_data.get('note', ''),
                    })
                except Exception as exc:
                    conversion_errors.append(f'Line {i + 1}: {exc}')

        if not header_valid or not lines_valid or conversion_errors:
            for err in conversion_errors:
                messages.error(request, err)
            return _render_purchase_create(
                request, header_form, line_forms, idempotency_key,
            )

        # Validate item activity and existence explicitly before calling the
        # service — gives a friendly per-line message.
        item_errors = []
        for i, rl in enumerate(resolved_lines):
            try:
                item = InventoryItem.objects.get(pk=rl['inventory_item_id'])
                if not item.is_active:
                    item_errors.append(
                        f'Line {i + 1}: "{item.name}" is inactive and cannot receive stock.'
                    )
            except InventoryItem.DoesNotExist:
                item_errors.append(f'Line {i + 1}: inventory item not found.')

        if item_errors:
            for err in item_errors:
                messages.error(request, err)
            return _render_purchase_create(
                request, header_form, line_forms, idempotency_key,
            )

        # Call the service — this is the only place stock is mutated.
        try:
            purchase = record_purchase(
                purchase_date=header_form.cleaned_data['purchase_date'],
                lines=resolved_lines,
                idempotency_key=idempotency_key,
                notes=header_form.cleaned_data.get('notes', ''),
                performed_by=request.user,
            )
            log_action(
                request.user,
                'inventory.purchase_create',
                purchase,
                detail=(
                    f'{len(resolved_lines)} line(s) on '
                    f'{header_form.cleaned_data["purchase_date"]}'
                ),
            )
        except (FractionalPcsError, PurchaseLineError, InventoryServiceError) as exc:
            messages.error(request, str(exc))
            return _render_purchase_create(
                request, header_form, line_forms, idempotency_key,
            )

        messages.success(
            request,
            f'Purchase #{purchase.pk} recorded — '
            f'{len(resolved_lines)} line(s) added to stock.',
        )
        return redirect('inventory:purchase_detail', pk=purchase.pk)

    # GET — generate a fresh idempotency key.
    import uuid
    idempotency_key = str(uuid.uuid4())
    initial_data    = {'idempotency_key': idempotency_key}
    header_form     = PurchaseHeaderForm(initial=initial_data)
    return _render_purchase_create(request, header_form, [], idempotency_key)


def _render_purchase_create(request, header_form, line_forms, idempotency_key):
    """Shared render helper for the purchase creation page."""

    # Build the items+conversions data for the JS to populate dropdowns.
    items = (
        InventoryItem.objects
        .filter(is_active=True)
        .prefetch_related('unit_conversions')
        .order_by('item_type', 'name')
    )
    items_data = []
    for item in items:
        conversions = [
            {
                'id':              uc.pk,
                'purchase_unit':   uc.purchase_unit,
                'factor':          str(uc.conversion_factor),
                'base_unit':       item.base_unit,
                'base_unit_label': item.get_base_unit_display(),
            }
            for uc in item.unit_conversions.filter(is_active=True)
        ]
        if conversions:
            items_data.append({
                'id':              item.pk,
                'name':            item.name,
                'base_unit':       item.base_unit,
                'base_unit_label': item.get_base_unit_display(),
                'conversions':     conversions,
            })

    # Build initial data for the line forms so JS can pre-populate values on
    # a validation-failure re-render.  We only expose the subset of fields
    # the JS needs: item id, unit conversion id, quantity, and note.  The
    # conversion_factor is NOT included here; it is always re-resolved from
    # the DB on submission.
    line_initial = []
    for lf in line_forms:
        line_initial.append({
            'inventory_item_id': lf.data.get('inventory_item_id', ''),
            'purchase_unit_id':  lf.data.get('purchase_unit_id', ''),
            'purchase_quantity': lf.data.get('purchase_quantity', ''),
            'note':              lf.data.get('note', ''),
            'errors':            [str(e) for e in lf.non_field_errors()] +
                                 [f'{f}: {e}'
                                  for f, errs in lf.errors.items()
                                  if f != '__all__'
                                  for e in errs],
        })

    # Pass these as Python objects: the template embeds them with Django's
    # ``json_script`` filter, which produces HTML-safe JSON.  Never embed
    # user- or DB-controlled text into a <script> block with ``|safe``.
    return render(request, 'inventory/purchase_create.html', {
        'header_form':       header_form,
        'idempotency_key':   idempotency_key,
        'items_data':        items_data,
        'line_initial':      line_initial,
        # Empty-state explanation: when no item is purchase-eligible the
        # Item dropdown would otherwise render silently empty. The payload
        # is the same eligibility source the JS builds options from, so
        # this flag can never disagree with what the user sees.
        'has_eligible_items': bool(items_data),
        'can_manage_purchase_units': getattr(
            request.user, 'is_admin_user', False),
    })


@login_required
@cashier_or_admin_required
def purchase_list(request):
    """
    Purchase history: paginated list of all StockPurchase records, most recent
    first.  Annotates each purchase with its line count.
    """
    purchases = (
        StockPurchase.objects
        .select_related('performed_by')
        .annotate(line_count=Count('items'))
        .order_by('-purchase_date', '-created_at')
    )

    paginator = Paginator(purchases, 20)
    page_num  = request.GET.get('page', 1)
    page_obj  = paginator.get_page(page_num)

    return render(request, 'inventory/purchase_list.html', {
        'page_obj': page_obj,
    })


@login_required
@cashier_or_admin_required
def purchase_detail(request, pk):
    """
    Purchase detail: shows the header and all StockPurchaseItem snapshots.
    Snapshots are historical; they do not change when UnitConversion settings
    change later.
    """
    purchase = get_object_or_404(
        StockPurchase.objects.select_related('performed_by'),
        pk=pk,
    )
    items = (
        purchase.items
        .select_related('inventory_item')
        .order_by('inventory_item__name')
    )
    return render(request, 'inventory/purchase_detail.html', {
        'purchase': purchase,
        'items':    items,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 4B-5 — Recipe and Packaging Configuration Management
# ═══════════════════════════════════════════════════════════════════════════════

from .models import (
    Recipe, RecipeItem,
    PackagingProfile, PackagingProfileItem, ProductPackagingRule,
)
from .forms import (
    RecipeForm, RecipeApprovalForm, RecipeItemForm, RecipeItemFormSet,
    conflicting_recipe, duplicate_recipe_message,
    PackagingProfileForm, PackagingProfileItemForm,
    PackagingProfileItemFormSet,
    ProductPackagingRuleForm,
)
from .recipe_sizes import recipe_size_error

from .services import (
    approve_recipe, retire_recipe, archive_recipe,
    create_recipe_revision, next_recipe_revision,
    delete_draft_recipe, update_recipe_item,
    approve_packaging_profile, retire_packaging_profile,
    create_packaging_profile_revision, save_packaging_rule,
    RecipeConfigError, PackagingConfigError,
    is_owner, auto_approval_note,
)


# ── Recipe list ───────────────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_list(request):
    """List all Recipes, ordered by product / size / revision.

    Retired revisions are excluded from the default listing — they are
    accessible via the Previous Revisions section on each Recipe Detail page.
    A user who explicitly selects the Retired filter still sees them.
    """
    recipes = (
        Recipe.objects
        .select_related('product', 'approved_by')
        .order_by('product__name', 'size', '-revision')
    )
    q = request.GET.get('q', '').strip()
    if q:
        recipes = recipes.filter(product__name__icontains=q)
    status_filter = request.GET.get('status', '').strip()
    if status_filter in ('draft', 'pending', 'approved', 'retired'):
        recipes = recipes.filter(status=status_filter)
    else:
        # Hide retired revisions by default; they remain accessible through the
        # Recipe Detail → Previous Revisions section.
        recipes = recipes.exclude(status=Recipe.STATUS_RETIRED)
        status_filter = ''
    return render(request, 'inventory/recipe_list.html', {
        'recipes':       recipes,
        'q':             q,
        'status_filter': status_filter,
    })


# ── Recipe ingredient editor helpers ─────────────────────────────────────────

def _ingredient_unit_map():
    """Map ingredient pk → unit label ("g", "ml", "pcs") for the row units.

    The quantity of a recipe line is always in the ingredient's base unit, so
    the editor shows that unit next to the quantity instead of a free choice.
    """
    from apps.inventory.models import InventoryItem

    unit_labels = dict(InventoryItem.BASE_UNIT_CHOICES)
    return {
        str(pk): unit_labels.get(unit, unit)
        for pk, unit in InventoryItem.objects
        .filter(item_type=InventoryItem.ITEM_TYPE_INGREDIENT)
        .values_list('pk', 'base_unit')
    }


def _recipe_form_context(form, formset, title, **extra):
    """Template context for the recipe create/edit forms."""
    context = {
        'form': form,
        'formset': formset,
        'title': title,
        'unit_map': _ingredient_unit_map(),
    }
    context.update(extra)
    return context


def _posted_recipe_rows(formset):
    """Return [(InventoryItem, quantity)] from a validated ingredient formset."""
    rows = []
    for item_form in formset.forms:
        cleaned = getattr(item_form, 'cleaned_data', None) or {}
        if cleaned.get('DELETE'):
            continue
        inv_item = cleaned.get('inventory_item')
        quantity = cleaned.get('quantity')
        if inv_item is None or quantity is None:
            continue
        rows.append((inv_item, quantity))
    return rows


def _posted_packaging_rows(formset):
    """Return [(InventoryItem, quantity)] from a validated packaging formset."""
    rows = []
    for item_form in formset.forms:
        cleaned = getattr(item_form, 'cleaned_data', None) or {}
        if cleaned.get('DELETE'):
            continue
        inv_item = cleaned.get('inventory_item')
        quantity = cleaned.get('quantity')
        if inv_item is None or quantity is None:
            continue
        rows.append((inv_item, quantity))
    return rows


# ── Recipe create ─────────────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_create(request):
    """Create a Recipe header, with its ingredient lines when they are posted.

    Approval policy:
      • the Owner's own save is approved in the same transaction;
      • a Cashier's save is stored as "Needs Approval" (status ``pending``)
        and stays unusable until the Owner approves it;
      • a header without ingredient lines cannot be approved yet (approval
        needs at least one line), so it is kept as a draft until the lines
        are added.

    The ingredient-lines formset is optional: a request without the formset
    management fields still creates the header only, as before.
    """
    if request.method == 'POST':
        form = RecipeForm(request.POST)
        formset = (
            RecipeItemFormSet(request.POST)
            if 'items-TOTAL_FORMS' in request.POST else None
        )
        if form.is_valid() and (formset is None or formset.is_valid()):
            try:
                with transaction.atomic():
                    # Number and duplicate-check under the Product lock.  The
                    # browser never supplies the revision number, and two
                    # concurrent saves cannot choose the same next number.
                    from apps.menu.models import Product

                    product = form.cleaned_data['product']
                    size = form.cleaned_data['size']
                    Product.objects.select_for_update().get(pk=product.pk)
                    duplicate = conflicting_recipe(product, size)
                    if duplicate is not None:
                        raise RecipeConfigError(
                            duplicate_recipe_message(duplicate)
                        )
                    recipe = form.save(commit=False)
                    recipe.status = Recipe.STATUS_DRAFT
                    recipe.save()
                    if formset is not None:
                        formset.instance = recipe
                        formset.save()
                    log_action(request.user, 'inventory.recipe_create', recipe,
                               detail=str(recipe))

                    if recipe.items.exists() and is_owner(request.user):
                        # Owner: approve at once (no previous revision to
                        # retire for a brand-new recipe).
                        recipe = approve_recipe(
                            recipe.pk, request.user,
                            '',
                        )
                        log_action(
                            request.user, 'inventory.recipe_approve', recipe,
                            detail='Auto-approved when the Owner saved it.',
                        )
                        success = (
                            f'Recipe approved for {recipe.product.name} '
                            f'(rev {recipe.revision}).'
                        )
                    elif recipe.items.exists():
                        recipe.status = Recipe.STATUS_PENDING
                        recipe.save(update_fields=['status', 'updated_at'])
                        success = (
                            f'Recipe saved for {recipe.product.name}. It needs '
                            'the Owner\'s approval before it can be used.'
                        )
                    else:
                        success = (
                            f'Draft recipe created for {recipe.product.name}. '
                            'Add at least one ingredient line before it can be '
                            'approved.'
                        )
            except RecipeConfigError as exc:
                form.add_error(None, str(exc))
                return render(request, 'inventory/recipe_form.html',
                              _recipe_form_context(form, formset, 'Add Recipe'))
            except IntegrityError:
                messages.error(
                    request,
                    'Could not save recipe — another recipe was created at the '
                    'same time. Please review and try again.',
                )
                return render(request, 'inventory/recipe_form.html',
                              _recipe_form_context(form, formset, 'Add Recipe'))
            messages.success(request, success)
            return redirect('inventory:recipe_detail', pk=recipe.pk)
    else:
        form = RecipeForm()
        formset = RecipeItemFormSet()
    return render(request, 'inventory/recipe_form.html',
                  _recipe_form_context(form, formset, 'Add Recipe'))


# ── Recipe detail ─────────────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_detail(request, pk):
    """View a Recipe and its items. Dispatch add-item POST from here."""
    recipe = get_object_or_404(Recipe.objects.select_related('product', 'approved_by'), pk=pk)
    items  = RecipeItem.objects.filter(recipe=recipe).select_related('inventory_item').order_by('id')

    # Sibling revisions for the same (product, size), excluding the current
    # recipe.  Split into pending and retired so the template can present them
    # in separate sections without an extra DB query.
    siblings = (
        Recipe.objects
        .filter(product=recipe.product, size=recipe.size)
        .exclude(pk=recipe.pk)
        .select_related('approved_by')
        .order_by('-revision')
    )
    pending_revisions = [r for r in siblings if r.status in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING)]
    retired_revisions = [r for r in siblings if r.status == Recipe.STATUS_RETIRED]

    # Add-item form (shown / processed while the recipe is not yet approved).
    item_form = None
    if recipe.status in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
        if request.method == 'POST' and 'add_item' in request.POST:
            item_form = RecipeItemForm(request.POST, recipe=recipe)
            if item_form.is_valid():
                try:
                    with transaction.atomic():
                        ri = item_form.save(commit=False)
                        ri.recipe = recipe
                        ri.save()
                        log_action(request.user, 'inventory.recipe_item_add', recipe,
                                   detail=f'{ri.inventory_item.name} × {ri.quantity}')
                    messages.success(request, f'Added {ri.inventory_item.name} to recipe.')
                    return redirect('inventory:recipe_detail', pk=pk)
                except IntegrityError:
                    messages.error(request, 'Could not add ingredient — a conflict occurred.')
        else:
            item_form = RecipeItemForm(recipe=recipe)

    return render(request, 'inventory/recipe_detail.html', {
        'recipe':             recipe,
        'items':              items,
        'item_form':          item_form,
        'unit_map':           _ingredient_unit_map(),
        'pending_revisions':  pending_revisions,
        'retired_revisions':  retired_revisions,
    })

# ── Recipe item delete ────────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_item_delete(request, pk, item_pk):
    """Remove a RecipeItem from a draft Recipe."""
    recipe = get_object_or_404(Recipe, pk=pk)
    if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
        messages.error(request, 'Cannot change items on an approved or retired recipe.')
        return redirect('inventory:recipe_detail', pk=pk)
    ri = get_object_or_404(RecipeItem, pk=item_pk, recipe=recipe)
    if request.method == 'POST':
        with transaction.atomic():
            name = ri.inventory_item.name
            ri.delete()
            log_action(request.user, 'inventory.recipe_item_delete', recipe, detail=name)
        messages.success(request, f'Removed {name} from recipe.')
    return redirect('inventory:recipe_detail', pk=pk)


# ── Recipe approve ────────────────────────────────────────────────────────────

@login_required
@admin_required
def recipe_approve(request, pk):
    """Approve a pending Recipe immediately (Owner only, POST only).

    No confirmation page or approval note is required. The approving Owner
    and timestamp are recorded automatically. The service repeats the Owner
    check so a crafted POST cannot bypass the permission.
    """
    recipe = get_object_or_404(Recipe, pk=pk)
    if request.method == 'POST':
        try:
            recipe = approve_recipe(
                recipe_id=pk,
                approved_by=request.user,
                approval_note='',
            )
            log_action(request.user, 'inventory.recipe_approve', recipe, detail=str(recipe))
            messages.success(request, f'Recipe approved (rev {recipe.revision}).')
        except RecipeConfigError as exc:
            messages.error(request, str(exc))
        return redirect('inventory:recipe_detail', pk=pk)
    # GET requests are not expected but redirect gracefully rather than 405.
    return redirect('inventory:recipe_detail', pk=pk)


# ── Recipe retire ─────────────────────────────────────────────────────────────

@login_required
@admin_required
def recipe_retire(request, pk):
    """Retire an approved Recipe (Owner only; POST confirmation)."""
    recipe = get_object_or_404(Recipe, pk=pk)
    if request.method == 'POST':
        try:
            recipe = retire_recipe(recipe_id=pk, user=request.user)
            log_action(request.user, 'inventory.recipe_retire', recipe, detail=str(recipe))
            messages.success(request, f'Recipe retired (rev {recipe.revision}).')
        except RecipeConfigError as exc:
            messages.error(request, str(exc))
        return redirect('inventory:recipe_detail', pk=pk)
    return render(request, 'inventory/recipe_retire_confirm.html', {'recipe': recipe})


# ── Recipe new revision ───────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_revision_create(request, pk):
    """Create an editable revision copied from an approved Recipe.

    GET shows the revision form with a copy of the approved header (product and
    size, read-only) and all of its ingredient lines.  No database row is
    created by opening the form: a revision only exists after the form is
    submitted.

    POST saves the revision and all its ingredient rows in one transaction.
    Owner: the new revision is approved at once and the previous approved
    revision is retired in the same transaction.
    Cashier: the new revision waits for the Owner ("Needs Approval"); the
    currently approved revision stays active.
    If saving or approval fails, the transaction rolls back and the previous
    approved revision stays approved.

    A request without ingredient-formset fields keeps the old behaviour: the
    revision copies every source line unchanged.
    """
    recipe = get_object_or_404(
        Recipe.objects.select_related('product__category'), pk=pk,
    )
    if recipe.status != Recipe.STATUS_APPROVED:
        messages.error(request, 'Only approved recipes can be revised.')
        return redirect('inventory:recipe_detail', pk=pk)

    # A revision keeps the source product and size, so the size must still be
    # one the product sells and prices. Beverages only; food is unaffected.
    size_error = recipe_size_error(recipe.product, recipe.size)
    if size_error:
        messages.error(request, f'This recipe cannot be revised. {size_error}')
        return redirect('inventory:recipe_detail', pk=pk)

    owner = is_owner(request.user)
    source_rows = list(
        RecipeItem.objects.filter(recipe=recipe)
        .select_related('inventory_item')
        .order_by('inventory_item__name')
    )
    context = {
        'recipe': recipe,
        'is_owner': owner,
        'title': f'New Revision of {recipe.product.name}',
        'unit_map': _ingredient_unit_map(),
        # The exact configuration decides the sequence.  Retired rows count,
        # so this is always one past every revision ever recorded for it.
        'next_revision': next_recipe_revision(
            recipe.product_id, recipe.size,
        ),
        'submit_label': (
            'Save and Approve Revision' if owner else 'Submit for Approval'
        ),
    }

    if request.method == 'POST':
        if 'items-TOTAL_FORMS' in request.POST:
            formset = RecipeItemFormSet(request.POST)
            rows = _posted_recipe_rows(formset) if formset.is_valid() else []
            if not formset.is_valid():
                # Bound formset: the entered rows and their errors are shown.
                context['formset'] = formset
                return render(
                    request, 'inventory/recipe_revision_form.html', context,
                )
            if not rows:
                context['formset'] = formset
                context['row_error'] = (
                    'Add at least one ingredient row before you save the '
                    'revision. A revision cannot be approved without '
                    'ingredients.'
                )
                return render(
                    request, 'inventory/recipe_revision_form.html', context,
                )
        else:
            # Compatibility: no rows posted, so the copy is used unchanged.
            formset = None
            rows = None

        previous_revision = recipe.revision
        try:
            with transaction.atomic():
                # Duplicate-submission guard: a revision that is already
                # waiting must be finished instead of creating another one.
                if Recipe.objects.filter(
                    product_id=recipe.product_id,
                    size=recipe.size,
                    status__in=(Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING),
                ).exclude(pk=recipe.pk).exists():
                    raise RecipeConfigError(
                        'A revision of this recipe is already open. Open it and '
                        'save your changes there instead of creating another '
                        'revision.'
                    )

                draft = create_recipe_revision(
                    pk, user=request.user,
                    status=None if owner else Recipe.STATUS_PENDING,
                    items=rows,
                )
                log_action(
                    request.user, 'inventory.recipe_revision_create', draft,
                    detail=f'Copied from rev {previous_revision} of recipe {recipe.pk}',
                )
                if owner:
                    draft = approve_recipe(
                        draft.pk, request.user, '',
                    )
                    log_action(
                        request.user, 'inventory.recipe_approve', draft,
                        detail=(
                            f'Auto-approved revision {draft.revision} when the '
                            'Owner created it.'
                        ),
                    )
                    success = (
                        f'Revision {draft.revision} approved; revision '
                        f'{previous_revision} retired.'
                    )
                else:
                    success = (
                        f'Revision {draft.revision} created. It needs the '
                        f'Owner\'s approval; revision {previous_revision} stays '
                        'active until then.'
                    )
        except (RecipeConfigError, IntegrityError) as exc:
            messages.error(request, str(exc))
            if formset is None:
                # No rows were posted: show the copied lines again.
                context['formset'] = RecipeItemFormSet(initial=[
                    {'inventory_item': ri.inventory_item_id,
                     'quantity': ri.quantity}
                    for ri in source_rows
                ])
                context['formset'].extra = len(source_rows) + 1
            else:
                context['formset'] = formset
            return render(
                request, 'inventory/recipe_revision_form.html', context,
            )
        messages.success(request, success)
        return redirect('inventory:recipe_detail', pk=draft.pk)

    formset = RecipeItemFormSet(initial=[
        {'inventory_item': ri.inventory_item_id, 'quantity': ri.quantity}
        for ri in source_rows
    ])
    # One empty row under the copied lines, ready for a new ingredient.  A
    # model formset counts its unbound rows from `extra`, not from `initial`.
    formset.extra = len(source_rows) + 1
    context['formset'] = formset
    return render(request, 'inventory/recipe_revision_form.html', context)


# ── Recipe delete (draft only) ────────────────────────────────────────────────

@login_required
@admin_required
def recipe_delete(request, pk):
    """Delete a draft Recipe after confirmation. Admin only."""
    recipe = get_object_or_404(Recipe.objects.select_related('product'), pk=pk)
    if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
        messages.error(
            request,
            'Only draft recipes or recipes that need approval can be deleted.',
        )
        return redirect('inventory:recipe_detail', pk=pk)

    if request.method == 'POST':
        try:
            info = delete_draft_recipe(pk)
        except RecipeConfigError as exc:
            messages.error(request, str(exc))
            return redirect('inventory:recipe_detail', pk=pk)
        # The row no longer exists; log against the captured snapshot.
        log_action(
            request.user, 'inventory.recipe_delete',
            object_type='recipe', object_id=str(info['pk']),
            object_repr=info['repr'],
            detail=(
                f'Deleted draft: {info["product_name"]} / {info["size_display"]} / '
                f'rev {info["revision"]}'
            ),
        )
        messages.success(
            request,
            f'Draft recipe deleted ({info["product_name"]}, rev {info["revision"]}).',
        )
        return redirect('inventory:recipe_list')

    return render(request, 'inventory/recipe_delete_confirm.html', {
        'recipe':     recipe,
        'item_count': recipe.items.count(),
    })


# ── Recipe archive ────────────────────────────────────────────────────────────

@login_required
@admin_required
def recipe_archive(request, pk):
    """Archive an approved Recipe (POST confirmation). Admin only."""
    recipe = get_object_or_404(Recipe.objects.select_related('product'), pk=pk)
    if recipe.status != Recipe.STATUS_APPROVED:
        messages.error(request, 'Only approved recipes can be archived.')
        return redirect('inventory:recipe_detail', pk=pk)

    if request.method == 'POST':
        try:
            recipe = archive_recipe(recipe_id=pk)
            log_action(request.user, 'inventory.recipe_archive', recipe, detail=str(recipe))
            messages.success(request, f'Recipe archived (rev {recipe.revision}).')
        except RecipeConfigError as exc:
            messages.error(request, str(exc))
        return redirect('inventory:recipe_detail', pk=pk)

    return render(request, 'inventory/recipe_archive_confirm.html', {'recipe': recipe})


# ── Recipe item edit ──────────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_item_edit(request, pk, item_pk):
    """Edit one ingredient line on a draft Recipe."""
    recipe = get_object_or_404(Recipe, pk=pk)
    if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
        messages.error(
            request,
            'Ingredient lines can only be edited on a draft recipe or a recipe '
            'that needs approval.',
        )
        return redirect('inventory:recipe_detail', pk=pk)

    ri = get_object_or_404(
        RecipeItem.objects.select_related('inventory_item'),
        pk=item_pk, recipe=recipe,
    )

    if request.method == 'POST':
        form = RecipeItemForm(request.POST, instance=ri, recipe=recipe)
        if form.is_valid():
            try:
                ri = update_recipe_item(
                    recipe_id=pk,
                    item_id=item_pk,
                    inventory_item=form.cleaned_data['inventory_item'],
                    quantity=form.cleaned_data['quantity'],
                )
            except RecipeConfigError as exc:
                messages.error(request, str(exc))
                return render(request, 'inventory/recipe_item_form.html', {
                    'recipe': recipe, 'item': ri, 'form': form,
                })
            log_action(
                request.user, 'inventory.recipe_item_edit', recipe,
                detail=f'{ri.inventory_item.name} × {ri.quantity}',
            )
            messages.success(request, f'Updated {ri.inventory_item.name} line.')
            return redirect('inventory:recipe_detail', pk=pk)
    else:
        form = RecipeItemForm(instance=ri, recipe=recipe)

    return render(request, 'inventory/recipe_item_form.html', {
        'recipe': recipe,
        'item':   ri,
        'form':   form,
    })


# ── Packaging profile list ────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_list(request):
    """List all PackagingProfiles.

    Retired revisions are excluded from the default listing, matching the
    Recipes page. A user who explicitly selects the Retired status filter
    still sees them.
    """
    profiles = (
        PackagingProfile.objects
        .select_related('approved_by')
        .order_by('name', '-revision')
    )
    q = request.GET.get('q', '').strip()
    if q:
        profiles = profiles.filter(name__icontains=q)
    status_filter = request.GET.get('status', '').strip()
    if status_filter in ('pending', 'approved', 'retired'):
        profiles = profiles.filter(status=status_filter)
    else:
        # Hide retired revisions by default; they remain accessible through
        # the status filter, matching the Recipes page.
        profiles = profiles.exclude(status=PackagingProfile.STATUS_RETIRED)
        status_filter = ''
    return render(request, 'inventory/packaging_profile_list.html', {
        'profiles':      profiles,
        'q':             q,
        'status_filter': status_filter,
    })


# ── Packaging profile create ──────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_create(request):
    """Create a PackagingProfile together with its components.

    The page saves the profile header and all packaging component rows in
    one transaction, so a profile is never left half-created.

    Approval policy: the Owner's save is approved in the same transaction; a
    Cashier's save is stored as "Needs Approval" (status ``pending``) and no
    product packaging rule can use it until the Owner approves it.
    """
    profile = PackagingProfile()
    if request.method == 'POST':
        form = PackagingProfileForm(request.POST)
        formset = PackagingProfileItemFormSet(request.POST, instance=profile)
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    # Number under the lock on every profile row sharing this
                    # name (ascending pk). The browser never supplies the
                    # revision, and concurrent saves serialise here; the DB
                    # unique constraint is the final backstop.
                    name = form.cleaned_data['name'].strip()
                    locked = list(
                        PackagingProfile.objects
                        .select_for_update()
                        .filter(name__iexact=name)
                        .order_by('pk')
                    )
                    profile = form.save(commit=False)
                    profile.revision = max(
                        (row.revision for row in locked), default=0,
                    ) + 1
                    profile.status = PackagingProfile.STATUS_PENDING
                    profile.save()
                    formset.instance = profile
                    components = formset.save()
                    log_action(request.user, 'inventory.packaging_profile_create',
                               profile, detail=str(profile))
                    for ppi in components:
                        log_action(request.user, 'inventory.packaging_profile_item_add',
                                   profile, detail=f'{ppi.inventory_item.name} × {ppi.quantity}')

                    if is_owner(request.user):
                        profile = approve_packaging_profile(
                            profile.pk, request.user,
                            auto_approval_note(request.user),
                        )
                        log_action(
                            request.user, 'inventory.packaging_profile_approve',
                            profile,
                            detail='Auto-approved when the Owner saved it.',
                        )
                        success = (
                            f'Packaging profile "{profile.name}" approved with '
                            f'{len(components)} packaging item(s).'
                        )
                    else:
                        success = (
                            f'Packaging profile "{profile.name}" saved with '
                            f'{len(components)} packaging item(s). It needs the '
                            'Owner\'s approval before it can be used.'
                        )
            except PackagingConfigError as exc:
                form.add_error(None, str(exc))
                return render(request, 'inventory/packaging_profile_form.html', {
                    'form': form, 'formset': formset, 'profile': None,
                    'title': 'Add Packaging Profile',
                })
            except IntegrityError:
                messages.error(request, 'Could not save profile — a conflict occurred.')
                return render(request, 'inventory/packaging_profile_form.html', {
                    'form': form, 'formset': formset, 'profile': None,
                    'title': 'Add Packaging Profile',
                })
            messages.success(request, success)
            return redirect('inventory:packaging_profile_detail', pk=profile.pk)
    else:
        form = PackagingProfileForm()
        formset = PackagingProfileItemFormSet(instance=profile)
    return render(request, 'inventory/packaging_profile_form.html', {
        'form': form, 'formset': formset, 'profile': None,
        'title': 'Add Packaging Profile',
    })


# ── Packaging profile detail ──────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_detail(request, pk):
    """View a PackagingProfile and manage its items."""
    profile = get_object_or_404(
        PackagingProfile.objects.select_related('approved_by'), pk=pk
    )
    items = PackagingProfileItem.objects.filter(profile=profile).select_related('inventory_item').order_by('id')

    # Sibling revisions for the same profile name (case-insensitive), excluding
    # the current profile. Split into pending and retired so the template can
    # present previous revisions without an extra DB query, matching Recipes.
    siblings = (
        PackagingProfile.objects
        .filter(name__iexact=profile.name)
        .exclude(pk=profile.pk)
        .select_related('approved_by')
        .order_by('-revision')
    )
    pending_revisions = [
        p for p in siblings if p.status == PackagingProfile.STATUS_PENDING
    ]
    retired_revisions = [
        p for p in siblings if p.status == PackagingProfile.STATUS_RETIRED
    ]

    item_form = None
    if profile.status == PackagingProfile.STATUS_PENDING:
        if request.method == 'POST' and 'add_item' in request.POST:
            item_form = PackagingProfileItemForm(request.POST, profile=profile)
            if item_form.is_valid():
                try:
                    with transaction.atomic():
                        ppi = item_form.save(commit=False)
                        ppi.profile = profile
                        ppi.save()
                        log_action(request.user, 'inventory.packaging_profile_item_add',
                                   profile, detail=f'{ppi.inventory_item.name} × {ppi.quantity}')
                    messages.success(request, f'Added {ppi.inventory_item.name} to profile.')
                    return redirect('inventory:packaging_profile_detail', pk=pk)
                except IntegrityError:
                    messages.error(request, 'Could not add item — a conflict occurred.')
        else:
            item_form = PackagingProfileItemForm(profile=profile)

    return render(request, 'inventory/packaging_profile_detail.html', {
        'profile':            profile,
        'items':              items,
        'item_form':          item_form,
        'pending_revisions':  pending_revisions,
        'retired_revisions':  retired_revisions,
    })


# ── Packaging profile edit ────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_edit(request, pk):
    """Edit a PackagingProfile header and its component rows.

    Existing rows keep their primary key, so changing a quantity updates the
    row and never creates a duplicate. Rows marked DELETE are removed in the
    same transaction.
    """
    profile = get_object_or_404(PackagingProfile, pk=pk)
    if profile.status != PackagingProfile.STATUS_PENDING:
        messages.error(
            request,
            'Only packaging profiles that need approval can be edited.',
        )
        return redirect('inventory:packaging_profile_detail', pk=pk)
    original_name = profile.name
    if request.method == 'POST':
        form = PackagingProfileForm(request.POST, instance=profile)
        formset = PackagingProfileItemFormSet(
            request.POST, instance=profile, form_kwargs={'profile': profile},
        )
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    new_name = form.cleaned_data['name'].strip()
                    if new_name.casefold() != original_name.strip().casefold():
                        # Name changed: recalculate the revision under the lock
                        # on every profile row sharing the new name.
                        list(
                            PackagingProfile.objects
                            .select_for_update()
                            .filter(name__iexact=new_name)
                            .exclude(pk=profile.pk)
                            .order_by('pk')
                        )
                    form.save()
                    components = formset.save()
                    removed = [obj.inventory_item.name for obj in formset.deleted_objects]
                    log_action(request.user, 'inventory.packaging_profile_edit',
                               profile, detail=str(profile))
                    for ppi in components:
                        log_action(request.user, 'inventory.packaging_profile_item_edit',
                                   profile, detail=f'{ppi.inventory_item.name} × {ppi.quantity}')
                    for name in removed:
                        log_action(request.user, 'inventory.packaging_profile_item_delete',
                                   profile, detail=name)
            except IntegrityError:
                messages.error(request, 'Could not save profile — revision conflict.')
                return render(request, 'inventory/packaging_profile_form.html', {
                    'form': form, 'formset': formset, 'profile': profile,
                    'title': 'Edit Packaging Profile',
                })
            messages.success(request, 'Packaging profile updated.')
            return redirect('inventory:packaging_profile_detail', pk=pk)
    else:
        form = PackagingProfileForm(instance=profile)
        formset = PackagingProfileItemFormSet(
            instance=profile, form_kwargs={'profile': profile},
        )
    return render(request, 'inventory/packaging_profile_form.html', {
        'form': form, 'formset': formset, 'profile': profile,
        'title': 'Edit Packaging Profile',
    })


# ── Packaging profile new revision ────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_revision_create(request, pk):
    """Create an editable revision copied from an approved PackagingProfile.

    GET shows the revision form with the profile name and all packaging item
    lines copied from the approved profile. No database row is created by
    opening the form: a revision only exists after the form is submitted.

    POST saves the revision and its packaging lines in one transaction.
    Owner: the new revision is approved at once and the previously approved
    revision is retired in the same transaction.
    Cashier: the new revision waits for the Owner ("Needs Approval"); the
    currently approved revision stays active.
    If the approval fails, the transaction rolls back and the previous
    approved revision stays approved.

    A request without formset management fields keeps the old behaviour: the
    revision copies every source line unchanged.
    """
    profile = get_object_or_404(PackagingProfile, pk=pk)
    if profile.status != PackagingProfile.STATUS_APPROVED:
        messages.error(request, 'Only approved packaging profiles can be revised.')
        return redirect('inventory:packaging_profile_detail', pk=pk)

    owner = is_owner(request.user)
    source_rows = list(
        PackagingProfileItem.objects
        .filter(profile=profile)
        .select_related('inventory_item')
        .order_by('id')
    )
    # An unsaved header is the parent of the inline formset; no profile row
    # exists until the form is submitted.
    draft_header = PackagingProfile(name=profile.name)
    context = {
        'profile': profile,
        'is_owner': owner,
        'title': f'New Revision of {profile.name}',
        'submit_label': (
            'Save and Approve Revision' if owner else 'Submit for Approval'
        ),
    }

    if request.method == 'POST':
        if 'items-TOTAL_FORMS' in request.POST:
            formset = PackagingProfileItemFormSet(
                request.POST, instance=draft_header,
                form_kwargs={'profile': draft_header},
            )
            rows = _posted_packaging_rows(formset) if formset.is_valid() else []
            if not formset.is_valid():
                context['formset'] = formset
                return render(
                    request, 'inventory/packaging_profile_revision_form.html',
                    context,
                )
            if not rows:
                context['formset'] = formset
                context['row_error'] = (
                    'Add at least one packaging item row before you save the '
                    'revision. A revision cannot be approved without packaging '
                    'items.'
                )
                return render(
                    request, 'inventory/packaging_profile_revision_form.html',
                    context,
                )
        else:
            # Compatibility: no rows posted, so the copy is used unchanged.
            formset = None
            rows = None

        previous_revision = profile.revision
        try:
            with transaction.atomic():
                draft = create_packaging_profile_revision(
                    pk, user=request.user,
                    status=(None if owner
                            else PackagingProfile.STATUS_PENDING),
                    items=rows,
                )
                log_action(
                    request.user, 'inventory.packaging_profile_revision_create',
                    draft,
                    detail=f'Copied from rev {previous_revision} of profile {profile.pk}',
                )
                if owner:
                    draft = approve_packaging_profile(
                        draft.pk, request.user, auto_approval_note(request.user),
                    )
                    log_action(
                        request.user, 'inventory.packaging_profile_approve',
                        draft,
                        detail=(
                            f'Auto-approved revision {draft.revision} when the '
                            'Owner created it.'
                        ),
                    )
                    success = (
                        f'Revision {draft.revision} approved; revision '
                        f'{previous_revision} retired.'
                    )
                else:
                    success = (
                        f'Revision {draft.revision} created. It needs the '
                        f'Owner\'s approval; revision {previous_revision} stays '
                        'active until then.'
                    )
        except PackagingConfigError as exc:
            messages.error(request, str(exc))
            if formset is None:
                formset = PackagingProfileItemFormSet(
                    instance=draft_header,
                    initial=[
                        {'inventory_item': ppi.inventory_item_id,
                         'quantity': ppi.quantity}
                        for ppi in source_rows
                    ],
                    form_kwargs={'profile': draft_header},
                )
                formset.extra = len(source_rows) + 1
            context['formset'] = formset
            return render(
                request, 'inventory/packaging_profile_revision_form.html',
                context,
            )
        messages.success(request, success)
        return redirect('inventory:packaging_profile_detail', pk=draft.pk)

    formset = PackagingProfileItemFormSet(
        instance=draft_header,
        initial=[
            {'inventory_item': ppi.inventory_item_id, 'quantity': ppi.quantity}
            for ppi in source_rows
        ],
        form_kwargs={'profile': draft_header},
    )
    # One empty row under the copied lines, ready for a new packaging item.
    formset.extra = len(source_rows) + 1
    context['formset'] = formset
    return render(
        request, 'inventory/packaging_profile_revision_form.html', context,
    )


# ── Packaging profile item delete ─────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_profile_item_delete(request, pk, item_pk):
    """Remove a PackagingProfileItem from an editable PackagingProfile."""
    profile = get_object_or_404(PackagingProfile, pk=pk)
    if profile.status != PackagingProfile.STATUS_PENDING:
        messages.error(
            request,
            'Cannot change items on an approved or retired packaging profile.',
        )
        return redirect('inventory:packaging_profile_detail', pk=pk)
    ppi = get_object_or_404(PackagingProfileItem, pk=item_pk, profile=profile)
    if request.method == 'POST':
        with transaction.atomic():
            name = ppi.inventory_item.name
            ppi.delete()
            log_action(request.user, 'inventory.packaging_profile_item_delete',
                       profile, detail=name)
        messages.success(request, f'Removed {name} from profile.')
    return redirect('inventory:packaging_profile_detail', pk=pk)


# ── Packaging profile approve ─────────────────────────────────────────────────

@login_required
@admin_required
def packaging_profile_approve(request, pk):
    """Approve a pending PackagingProfile immediately (Owner only).

    POST only. No confirmation page or approval note is required. The
    approving Owner and timestamp are recorded automatically. The service
    repeats the Owner check so a crafted POST cannot bypass the permission.
    """
    profile = get_object_or_404(PackagingProfile, pk=pk)
    if request.method == 'POST':
        try:
            profile = approve_packaging_profile(
                profile_id=pk,
                approved_by=request.user,
                approval_note='',
            )
            log_action(request.user, 'inventory.packaging_profile_approve',
                       profile, detail=str(profile))
            messages.success(request, f'Packaging profile "{profile.name}" approved.')
        except PackagingConfigError as exc:
            messages.error(request, str(exc))
        return redirect('inventory:packaging_profile_detail', pk=pk)
    # GET requests are not expected but redirect gracefully rather than 405.
    return redirect('inventory:packaging_profile_detail', pk=pk)


# ── Packaging profile retire ──────────────────────────────────────────────────

@login_required
@admin_required
def packaging_profile_retire(request, pk):
    """Retire an approved PackagingProfile (Owner only)."""
    profile = get_object_or_404(PackagingProfile, pk=pk)
    if request.method == 'POST':
        try:
            profile = retire_packaging_profile(profile_id=pk, user=request.user)
            log_action(request.user, 'inventory.packaging_profile_retire',
                       profile, detail=str(profile))
            messages.success(request, f'Packaging profile "{profile.name}" retired.')
        except PackagingConfigError as exc:
            messages.error(request, str(exc))
        return redirect('inventory:packaging_profile_detail', pk=pk)
    return render(request, 'inventory/packaging_profile_retire_confirm.html',
                  {'profile': profile})


# ── Product packaging rules list (per product) ────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_rule_list(request):
    """List active packaging rules and the proposals waiting for review."""
    from apps.inventory.models import PackagingRuleSubmission
    from apps.menu.models import Product as _Product
    rules = (
        ProductPackagingRule.objects
        .select_related('product', 'profile', 'confirmed_by', 'updated_by')
        .order_by('product__name', 'size', 'order_type')
    )
    submissions = (
        PackagingRuleSubmission.objects
        .select_related('product', 'profile', 'target_rule',
                        'submitted_by', 'reviewed_by')
        .order_by('-submitted_at', '-pk')
    )
    if not request.user.is_admin_user:
        # Cashiers only see their own proposals, so they cannot act on or
        # learn details of another user's proposal.  Owner/Admin still sees
        # every proposal exactly as before.
        submissions = submissions.filter(submitted_by=request.user)
    products = _Product.objects.filter(is_active=True).order_by('name')
    product_filter = request.GET.get('product', '').strip()
    if product_filter:
        try:
            product_id = int(product_filter)
            rules = rules.filter(product_id=product_id)
            submissions = submissions.filter(product_id=product_id)
        except (ValueError, TypeError):
            product_filter = ''

    # Proposals filter: pending (default), reviewed, or all history.
    proposal_filter = request.GET.get('proposals', 'pending').strip()
    if proposal_filter == 'reviewed':
        submissions = submissions.exclude(
            status=PackagingRuleSubmission.STATUS_PENDING)
    elif proposal_filter == 'all':
        pass
    else:
        proposal_filter = 'pending'
        submissions = submissions.filter(
            status=PackagingRuleSubmission.STATUS_PENDING)

    return render(request, 'inventory/packaging_rule_list.html', {
        'rules':            rules,
        'submissions':      submissions,
        'products':         products,
        'product_filter':   product_filter,
        'proposal_filter':  proposal_filter,
    })


# ── Product packaging rule create ─────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_rule_create(request):
    """Create a new packaging rule.

    The Owner's save creates the active rule at once.  A Cashier's save is
    stored as a pending proposal and changes no active rule.
    """
    from apps.inventory.services import (
        is_owner as _is_owner,
        submit_packaging_rule,
    )
    from apps.menu.models import Product as _Product
    if request.method == 'POST':
        form = ProductPackagingRuleForm(request.POST)
        if form.is_valid():
            common = dict(
                product_id=form.cleaned_data['product_id'],
                size=form.cleaned_data['size'],
                order_type=form.cleaned_data['order_type'],
                profile_id=form.cleaned_data.get('profile_id') or None,
                no_packaging=form.cleaned_data.get('no_packaging', False),
            )
            try:
                if _is_owner(request.user):
                    rule = save_packaging_rule(
                        confirmed_by=request.user, **common,
                    )
                    log_action(request.user, 'inventory.packaging_rule_create',
                               rule, detail=str(rule))
                    messages.success(request, 'Packaging rule saved.')
                else:
                    submission = submit_packaging_rule(
                        submitted_by=request.user, **common,
                    )
                    log_action(
                        request.user, 'inventory.packaging_rule_submit',
                        submission, detail=str(submission),
                    )
                    messages.success(
                        request,
                        'Packaging rule submitted. It is waiting for the '
                        'Owner/Admin approval and is not active yet.',
                    )
                return redirect('inventory:packaging_rule_list')
            except (PackagingConfigError, IntegrityError) as exc:
                messages.error(request, str(exc))
    else:
        # Pre-populate product_id from GET parameter.
        product_id = request.GET.get('product', '')
        initial = {}
        if product_id:
            try:
                initial['product_id'] = int(product_id)
            except (ValueError, TypeError):
                pass
        form = ProductPackagingRuleForm(initial=initial)
    products = _Product.objects.filter(is_active=True).order_by('name')
    return render(request, 'inventory/packaging_rule_form.html', {
        'form':     form,
        'title':    'Add Packaging Rule',
        'products': products,
        'is_owner': _is_owner(request.user),
    })


# ── Product packaging rule edit ───────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def packaging_rule_edit(request, pk):
    """Edit an existing packaging rule.

    The Owner's save updates the active rule at once.  A Cashier's save is
    stored as a pending proposal; the active rule keeps working unchanged
    until the Owner approves the proposal.
    """
    from apps.inventory.models import PackagingRuleSubmission
    from apps.inventory.services import (
        is_owner as _is_owner,
        submit_packaging_rule,
    )
    from apps.menu.models import Product as _Product
    rule = get_object_or_404(ProductPackagingRule.objects.select_related('product', 'profile'), pk=pk)
    if request.method == 'POST':
        form = ProductPackagingRuleForm(request.POST, rule=rule)
        if form.is_valid():
            # Ensure the submitted product_id matches the rule's product.
            if form.cleaned_data['product_id'] != rule.product_id:
                messages.error(request, 'Product cannot be changed when editing a rule.')
                return redirect('inventory:packaging_rule_edit', pk=pk)
            common = dict(
                product_id=rule.product_id,
                size=form.cleaned_data['size'],
                order_type=form.cleaned_data['order_type'],
                profile_id=form.cleaned_data.get('profile_id') or None,
                no_packaging=form.cleaned_data.get('no_packaging', False),
            )
            try:
                if _is_owner(request.user):
                    rule = save_packaging_rule(
                        confirmed_by=request.user,
                        existing_rule_id=pk,
                        **common,
                    )
                    log_action(request.user, 'inventory.packaging_rule_edit',
                               rule, detail=str(rule))
                    messages.success(request, 'Packaging rule updated.')
                else:
                    submission = submit_packaging_rule(
                        submitted_by=request.user,
                        existing_rule_id=pk,
                        **common,
                    )
                    log_action(
                        request.user, 'inventory.packaging_rule_submit',
                        submission, detail=str(submission),
                    )
                    messages.success(
                        request,
                        'Proposed changes submitted. The current packaging '
                        'rule stays active until the Owner/Admin approves.',
                    )
                return redirect('inventory:packaging_rule_list')
            except (PackagingConfigError, IntegrityError) as exc:
                messages.error(request, str(exc))
    else:
        form = ProductPackagingRuleForm(initial={
            'product_id':   rule.product_id,
            'size':         rule.size,
            'order_type':   rule.order_type,
            'no_packaging': rule.no_packaging,
            'profile_id':   rule.profile_id or '',
        }, rule=rule)
    products = _Product.objects.filter(is_active=True).order_by('name')
    return render(request, 'inventory/packaging_rule_form.html', {
        'form':      form,
        'rule':      rule,
        'title':     'Edit Packaging Rule',
        'products':  products,
        'is_owner':  _is_owner(request.user),
        'pending_proposals': (
            PackagingRuleSubmission.objects.filter(
                target_rule=rule,
                status=PackagingRuleSubmission.STATUS_PENDING,
            ).select_related('profile', 'submitted_by')
        ),
    })


# ── Packaging rule proposals: Cashier edit (own pending proposals only) ──────

@login_required
def packaging_rule_submission_edit(request, pk):
    """Edit a Cashier's own pending proposal without approving it.

    Only the Cashier who submitted the pending proposal may use this page.
    Product, size and order type stay read-only through the shared
    ProductPackagingRuleForm.  The save keeps the proposal pending and never
    touches ProductPackagingRule.
    """
    from django.http import HttpResponseForbidden

    from apps.inventory.models import PackagingRuleSubmission
    from apps.inventory.services import edit_packaging_rule_submission
    from apps.menu.models import Product as _Product

    if not getattr(request.user, 'is_cashier', False):
        return HttpResponseForbidden(
            'Only the Cashier who submitted this proposal can edit it.'
        )

    submission = get_object_or_404(
        PackagingRuleSubmission.objects.select_related(
            'product', 'profile', 'target_rule', 'submitted_by',
        ),
        pk=pk,
        submitted_by=request.user,
        status=PackagingRuleSubmission.STATUS_PENDING,
    )

    if request.method == 'POST':
        form = ProductPackagingRuleForm(
            request.POST, rule=submission.target_rule, submission=submission,
        )
        if form.is_valid():
            try:
                edit_packaging_rule_submission(
                    submission_id=pk,
                    edited_by=request.user,
                    profile_id=form.cleaned_data.get('profile_id') or None,
                    no_packaging=form.cleaned_data.get('no_packaging', False),
                )
                messages.success(
                    request,
                    'Proposal changes saved. It is still waiting for '
                    'Owner/Admin review.',
                )
                return redirect('inventory:packaging_rule_list')
            except PackagingConfigError as exc:
                form.add_error(None, str(exc))
    else:
        form = ProductPackagingRuleForm(initial={
            'no_packaging': submission.no_packaging,
            'profile_id':   submission.profile_id or '',
        }, rule=submission.target_rule, submission=submission)

    products = _Product.objects.filter(is_active=True).order_by('name')
    return render(request, 'inventory/packaging_rule_submission_edit.html', {
        'form':       form,
        'submission': submission,
        'products':   products,
    })


# ── Packaging rule proposals: review / edit & approve (Owner only) ──────────

@login_required
@admin_required
def packaging_rule_submission_edit_approve(request, pk):
    """Review a pending proposal and approve it in one step (Owner only).

    GET shows the form filled with the Cashier's proposed values.  POST applies
    the corrected configuration and approves the submission in one atomic
    transaction.  A GET never approves anything.
    """
    from apps.inventory.models import PackagingRuleSubmission
    from apps.inventory.services import approve_packaging_rule_submission
    from apps.menu.models import Product as _Product

    submission = get_object_or_404(
        PackagingRuleSubmission.objects.select_related(
            'product', 'profile', 'target_rule',
        ),
        pk=pk,
    )
    if submission.status != PackagingRuleSubmission.STATUS_PENDING:
        messages.error(
            request,
            'Only a "Needs Approval" proposal can be edited and approved.',
        )
        return redirect('inventory:packaging_rule_list')

    if request.method == 'POST':
        form = ProductPackagingRuleForm(
            request.POST, rule=submission.target_rule, submission=submission,
        )
        if form.is_valid():
            product_id = form.cleaned_data['product_id']
            if (submission.target_rule_id is not None
                    and product_id != submission.target_rule.product_id):
                form.add_error(
                    None,
                    'The product of an existing packaging rule cannot be changed.',
                )
            else:
                try:
                    approve_packaging_rule_submission(
                        submission_id=pk,
                        approved_by=request.user,
                        final={
                            'product_id':   product_id,
                            'size':         form.cleaned_data['size'],
                            'order_type':   form.cleaned_data['order_type'],
                            'profile_id':   form.cleaned_data.get('profile_id') or None,
                            'no_packaging': form.cleaned_data.get('no_packaging', False),
                        },
                    )
                    messages.success(
                        request,
                        'Packaging rule proposal edited and approved.',
                    )
                    return redirect('inventory:packaging_rule_list')
                except PackagingConfigError as exc:
                    form.add_error(None, str(exc))
    else:
        form = ProductPackagingRuleForm(initial={
            'product_id':   submission.product_id,
            'size':         submission.size,
            'order_type':   submission.order_type,
            'no_packaging': submission.no_packaging,
            'profile_id':   submission.profile_id or '',
        }, rule=submission.target_rule, submission=submission)
    products = _Product.objects.filter(is_active=True).order_by('name')
    return render(request, 'inventory/packaging_rule_edit_approve.html', {
        'form':       form,
        'submission': submission,
        'products':   products,
    })


# ── Configuration completeness check ─────────────────────────────────────────

@login_required
@cashier_or_admin_required
def recipe_config_status(request, product_pk):
    """
    Show the configuration completeness matrix for an ingredient-tracked product.

    For each (size, order_type) combination that the product currently has
    recipes or rules for, calls resolve_plan() and displays the result.

    This is read-only and does not call any write service.
    """
    from apps.menu.models import Product as _Product
    from .services import resolve_plan, RecipeIncompleteError

    product = get_object_or_404(
        _Product.objects.filter(inventory_tracking_mode='ingredient'),
        pk=product_pk,
    )

    # Collect all sizes and order_types referenced by any Recipe or Rule for
    # this product — the union of what has been configured so far.
    sizes_from_recipes = list(
        Recipe.objects.filter(product=product)
        .values_list('size', flat=True).distinct()
    )
    sizes_from_rules = list(
        ProductPackagingRule.objects.filter(product=product)
        .values_list('size', flat=True).distinct()
    )
    all_sizes = sorted(set(sizes_from_recipes + sizes_from_rules)) or ['none']
    order_types = ['dine_in', 'takeout']

    matrix = []
    for size in all_sizes:
        row = {'size': size, 'cells': []}
        for ot in order_types:
            try:
                plan = resolve_plan(product.pk, size, ot)
                row['cells'].append({
                    'order_type': ot,
                    'ok': True,
                    'reason': '',
                    'recipe': plan.recipe,
                    'packaging_rule': plan.packaging_rule,
                })
            except RecipeIncompleteError as exc:
                row['cells'].append({
                    'order_type': ot,
                    'ok': False,
                    'reason': str(exc),
                    'recipe': None,
                    'packaging_rule': None,
                })
        matrix.append(row)

    return render(request, 'inventory/recipe_config_status.html', {
        'product': product,
        'matrix':  matrix,
        'order_types': order_types,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Purchase unit (UnitConversion) management UI
# ═══════════════════════════════════════════════════════════════════════════════
#
# Purchase units are the configuration rows that make an inventory item
# purchasable: an item appears in the Record Purchase Item dropdown only when
# it is active AND has at least one active UnitConversion, and each submitted
# purchase line is validated against the same row server-side (the conversion
# factor is never accepted from the client). Until this section existed there
# was no interface at all for creating these rows, which is why the dropdown
# was empty even with a fully populated inventory.
#
# Permissions: configuration is admin-only (@admin_required). Cashiers keep
# their existing read/use access to purchases but cannot change purchase
# units, matching the admin-only treatment of other system configuration.


@login_required
@admin_required
def purchase_unit_list(request):
    """All configured purchase units, plus items still missing one.

    Two tables:
    - every UnitConversion with its item, type, base unit, factor and status;
    - active inventory items with NO active purchase unit, so the gaps that
      keep items out of the purchase dropdown are visible at a glance.
    """
    conversions = (
        UnitConversion.objects
        .select_related('inventory_item')
        .order_by('inventory_item__item_type',
                  'inventory_item__name', 'purchase_unit')
    )
    missing_items = (
        InventoryItem.objects
        .filter(is_active=True)
        .annotate(active_units=Count(
            'unit_conversions', filter=Q(unit_conversions__is_active=True)))
        .filter(active_units=0)
        .order_by('item_type', 'name')
    )
    conversions_total = conversions.count()
    conversions_active = UnitConversion.objects.filter(is_active=True).count()
    return render(request, 'inventory/purchase_unit_list.html', {
        'conversions': conversions,
        'missing_items': missing_items,
        'conversions_total': conversions_total,
        'conversions_active': conversions_active,
        'missing_count': missing_items.count(),
    })


@login_required
@admin_required
def purchase_unit_create(request):
    """Configure a purchase unit for an active inventory item.

    GET accepts ``?item=<pk>`` to preselect the inventory item (the "items
    missing a purchase unit" table links here with it). POST validates via
    PurchaseUnitForm — positivity, case-insensitive uniqueness per item and
    the active-item restriction are all enforced there, with the model's DB
    constraint as the final race-condition backstop.
    """
    initial = {}
    preselect = request.GET.get('item') if request.method == 'GET' else None
    if preselect:
        try:
            item = InventoryItem.objects.get(pk=int(preselect), is_active=True)
            initial['inventory_item'] = item
        except (ValueError, InventoryItem.DoesNotExist):
            pass

    if request.method == 'POST':
        form = PurchaseUnitForm(request.POST, include_active=False)
        if form.is_valid():
            try:
                with transaction.atomic():
                    conversion = form.save()
                    log_action(
                        request.user,
                        'inventory.purchase_unit_create',
                        conversion.inventory_item,
                        detail=(
                            f'purchase unit "{conversion.purchase_unit}" '
                            f'(1 {conversion.purchase_unit} = '
                            f'{conversion.conversion_factor} '
                            f'{conversion.inventory_item.base_unit})'
                        ),
                    )
            except IntegrityError:
                messages.error(
                    request,
                    'Could not save the purchase unit due to a database '
                    'conflict — this unit may already be configured for the '
                    'item. Please check and try again.',
                )
                return render(request, 'inventory/purchase_unit_form.html', {
                    'form': form,
                    'title': 'Add Purchase Unit',
                })
            messages.success(
                request,
                f'Purchase unit "{conversion.purchase_unit}" configured for '
                f'"{conversion.inventory_item.name}".',
            )
            return redirect('inventory:purchase_unit_list')
    else:
        form = PurchaseUnitForm(initial=initial, include_active=False)

    return render(request, 'inventory/purchase_unit_form.html', {
        'form': form,
        'title': 'Add Purchase Unit',
    })


@login_required
@admin_required
def purchase_unit_edit(request, pk):
    """Edit an existing purchase-unit conversion.

    The inventory item itself is immutable here (the form renders it
    disabled): a factor is only meaningful for the item and base unit it was
    defined against, and re-pointing it would silently change purchase
    receiving for a different item. Unit name, factor, status and notes stay
    editable; historical purchases keep their own snapshots regardless.
    """
    conversion = get_object_or_404(
        UnitConversion.objects.select_related('inventory_item'), pk=pk)

    if request.method == 'POST':
        form = PurchaseUnitForm(request.POST, instance=conversion)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Acquire the row lock before saving so a concurrent
                    # purchase that holds this conversion's lock waits until
                    # the edit commits (or vice versa).  Lock order:
                    # UnitConversion only — no InventoryItem lock is taken
                    # here — so this cannot deadlock with the purchase
                    # service's item-then-conversion acquisition order.
                    UnitConversion.objects.select_for_update().filter(
                        pk=pk).get()
                    conversion = form.save()
                    log_action(
                        request.user,
                        'inventory.purchase_unit_update',
                        conversion.inventory_item,
                        detail=(
                            f'purchase unit "{conversion.purchase_unit}" → '
                            f'1 {conversion.purchase_unit} = '
                            f'{conversion.conversion_factor} '
                            f'{conversion.inventory_item.base_unit}'
                        ),
                    )
            except IntegrityError:
                messages.error(
                    request,
                    'Could not save the purchase unit due to a database '
                    'conflict — this unit may already be configured for the '
                    'item. Please check and try again.',
                )
                return render(request, 'inventory/purchase_unit_form.html', {
                    'form': form,
                    'title': 'Edit Purchase Unit',
                    'conversion': conversion,
                })
            messages.success(
                request,
                f'Purchase unit "{conversion.purchase_unit}" updated for '
                f'"{conversion.inventory_item.name}".',
            )
            return redirect('inventory:purchase_unit_list')
    else:
        form = PurchaseUnitForm(instance=conversion)

    return render(request, 'inventory/purchase_unit_form.html', {
        'form': form,
        'title': 'Edit Purchase Unit',
        'conversion': conversion,
    })


@login_required
@admin_required
@transaction.atomic
def purchase_unit_toggle_active(request, pk):
    """Activate or deactivate a purchase unit (soft path).

    Deactivating only removes the unit from future Record Purchase screens;
    every historical purchase keeps its own snapshotted unit name and factor,
    so no history is rewritten.

    Lock order: UnitConversion only (no InventoryItem lock), consistent with
    purchase_unit_edit.  Serialises with record_purchase's level-3b lock.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False}, status=405)
    # select_for_update serialises with record_purchase so a deactivation
    # that commits before a concurrent purchase causes the purchase to see
    # is_active=False and reject the line.
    conversion = get_object_or_404(
        UnitConversion.objects.select_for_update(), pk=pk)
    conversion.is_active = not conversion.is_active
    conversion.save(update_fields=['is_active'])
    action = ('inventory.purchase_unit_reactivate'
              if conversion.is_active
              else 'inventory.purchase_unit_deactivate')
    log_action(request.user, action, conversion.inventory_item,
               detail=f'purchase unit "{conversion.purchase_unit}"')
    return JsonResponse({
        'success': True,
        'is_active': conversion.is_active,
        'status': ('active' if conversion.is_active else 'inactive'),
    })


@login_required
@admin_required
@transaction.atomic
def purchase_unit_delete(request, pk):
    """Hard-delete a purchase unit, but never at history's expense.

    StockPurchaseItem rows snapshot their unit name and factor and carry NO
    foreign key to UnitConversion, so deleting an unreferenced conversion is
    referentially safe. When any historical purchase line for the same item
    used this unit's name, deletion is refused and the admin is told to
    deactivate instead — keeping the configured record explorable alongside
    its history.

    Lock order: UnitConversion only (no InventoryItem lock), consistent with
    the other management views.  Serialises with record_purchase's level-3b
    lock so a concurrent purchase cannot use a conversion that is being deleted.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False}, status=405)
    # select_for_update serialises with record_purchase's UnitConversion lock
    # so a deletion that commits first causes any in-progress purchase that
    # references this conversion to fail on the missing-pk check.
    conversion = get_object_or_404(
        UnitConversion.objects.select_for_update().select_related(
            'inventory_item'),
        pk=pk)
    item = conversion.inventory_item
    historically_used = StockPurchaseItem.objects.filter(
        inventory_item=item,
        purchase_unit__iexact=conversion.purchase_unit,
    ).exists()
    if historically_used:
        return JsonResponse({
            'success': False,
            'error': 'Purchase unit is referenced by purchase history',
            'message': (
                f'"{conversion.purchase_unit}" for "{item.name}" appears in '
                'recorded purchase history. Deactivate it instead — '
                'existing purchases keep their own snapshot of the unit and '
                'factor either way.'
            ),
        }, status=409)
    log_action(request.user, 'inventory.purchase_unit_delete', item,
               detail=f'purchase unit "{conversion.purchase_unit}"')
    conversion.delete()
    return JsonResponse({'success': True})
