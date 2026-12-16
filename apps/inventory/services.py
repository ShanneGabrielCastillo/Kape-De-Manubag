"""
apps/inventory/services.py
==========================
Phase 2A — Ingredient Inventory Services

Provides:
  lock_inventory_items(item_ids)   — ordered-lock helper (Rev 3 §H.1)
  record_adjustment(...)           — manual stock adjustment service
  record_wastage(...)              — wastage / spoilage service

All services are purely functional: they accept parameters, work inside a
caller-provided transaction.atomic() block, and raise domain exceptions on
invalid input. They never open their own outermost transaction.

Business logic lives here, not in views or models. Views catch the domain
exceptions defined at the bottom of this module and translate them into
user-facing messages.

No view, URL, form, or template code belongs in this file.
"""

from decimal import Decimal

from django.db import IntegrityError, transaction

from apps.inventory.models import IngredientMovementLog, InventoryItem


# ── Domain exceptions ─────────────────────────────────────────────────────────

class InventoryServiceError(ValueError):
    """
    Base class for all inventory service errors.

    Subclasses ValueError so existing view-level `except ValueError` handlers
    catch them without modification — matching the pattern already established
    in checkout_view and create_pos_order.
    """


class InsufficientStockError(InventoryServiceError):
    """
    Raised when one or more requested quantities exceed available stock.

    Supports two calling conventions:

    **Single-item form (existing callers — unchanged):**
        raise InsufficientStockError(item=inv_item, requested=qty, available=avail)

    **Multi-item form (Rev3 §H.2 placement coordinator):**
        raise InsufficientStockError(shortages=[
            ('ingredient', inv_pk, name, required, available),
            ('legacy', product_pk, name, required, available),
        ])

    Both forms subclass ValueError so the existing view-level
    ``except ValueError`` handlers catch them without any view changes.
    """

    def __init__(self, item=None, requested=None, available=None, shortages=None):
        if item is not None:
            # ── Single-item form — existing callers unchanged ─────────────────
            self.item      = item
            self.requested = requested
            self.available = available
            self.shortages = None
            msg = (
                f'Insufficient stock for "{item.name}": '
                f'requested {requested} {item.base_unit}, '
                f'available {available} {item.base_unit}.'
            )
        else:
            # ── Multi-item form — placement coordinator (Rev3 §H.2 step 5) ───
            self.item      = None
            self.requested = None
            self.available = None
            self.shortages = shortages or []
            # Legacy shortages use the classic "Available: N, Requested: N"
            # format so that existing error-message tests remain valid.
            # Ingredient shortages use the structured "(required N, available N)"
            # format for clarity.
            parts = []
            for kind, pk, name, req, avail in self.shortages:
                if kind == 'legacy':
                    parts.append(
                        f'Insufficient stock for \'{name}\'. '
                        f'Available: {avail}, Requested: {req}'
                    )
                else:
                    parts.append(
                        f'{name} (required {req}, available {avail})'
                    )
            msg = '; '.join(parts) if parts else 'Insufficient stock'
        super().__init__(msg)


class StaleExpectedQuantityError(InventoryServiceError):
    """
    Raised by record_adjustment when expected_on_hand doesn't match the
    current on_hand_quantity.

    This is an optimistic-concurrency guard: if someone else changed the
    stock between the time the adjustment form was loaded and the time it
    was submitted, we refuse the save rather than silently overwriting the
    intermediate change.
    """
    def __init__(self, item, expected, actual):
        self.item     = item
        self.expected = expected
        self.actual   = actual
        super().__init__(
            f'Stock for "{item.name}" has changed since you loaded the page. '
            f'Expected {expected} {item.base_unit}, '
            f'current value is {actual} {item.base_unit}. '
            'Please reload the page and try again.'
        )


class ReservedConflictError(InventoryServiceError):
    """
    Raised when a downward adjustment would set on_hand below reserved_quantity.

    This would make available_quantity negative, violating the core invariant.
    Staff must cancel the open orders that hold the reservations before
    adjusting stock below the reserved level.
    """
    def __init__(self, item, new_on_hand, reserved):
        self.item        = item
        self.new_on_hand = new_on_hand
        self.reserved    = reserved
        super().__init__(
            f'Cannot adjust "{item.name}" to {new_on_hand} {item.base_unit}: '
            f'{reserved} {item.base_unit} is currently reserved by open orders. '
            'Cancel or complete those orders first.'
        )


class ExceedsAvailableError(InventoryServiceError):
    """
    Raised when a wastage quantity exceeds available (non-reserved) stock.

    Waste of reserved stock must go through the order cancellation path, not
    through the wastage screen.
    """
    def __init__(self, item, requested, available):
        self.item      = item
        self.requested = requested
        self.available = available
        super().__init__(
            f'Cannot record wastage of {requested} {item.base_unit} '
            f'for "{item.name}": only {available} {item.base_unit} is available '
            '(not reserved). Waste of reserved stock must be handled through '
            'order cancellation.'
        )


# ── Ordered-lock helper ───────────────────────────────────────────────────────

def lock_inventory_items(item_ids):
    """
    Lock and return InventoryItem rows in ascending primary-key order.

    Rev 3 §H.1 Global lock hierarchy, level 3:
      Always acquire InventoryItem locks with one ordered SELECT ... FOR UPDATE
      statement, never one lock at a time in arbitrary order.

    Acquiring locks in a consistent ascending-pk order prevents deadlocks
    when two concurrent operations need overlapping items:
      - Transaction A needs items {1, 3} and Transaction B needs items {3, 1}.
      - With arbitrary ordering they can deadlock.
      - With ascending pk order, both acquire in the same sequence so one
        simply waits for the other.

    The caller MUST be inside a transaction.atomic() block. On SQLite,
    select_for_update() is accepted but does not produce real row locks;
    the DB-level CHECK constraints and the conditional UPDATE backstop in
    the write helpers maintain correctness there anyway.

    Parameters
    ----------
    item_ids : iterable of int
        Primary keys of the InventoryItem rows to lock. Duplicates are
        deduplicated; order does not matter (the query enforces ascending pk).

    Returns
    -------
    dict[int, InventoryItem]
        Mapping of pk → locked InventoryItem instance, ordered by pk.
        Raises InventoryItem.DoesNotExist (wrapped as InventoryServiceError)
        if any requested pk is not found.
    """
    unique_ids = sorted(set(int(pk) for pk in item_ids))
    if not unique_ids:
        return {}

    rows = (
        InventoryItem.objects
        .select_for_update()
        .filter(pk__in=unique_ids)
        .order_by('pk')
    )
    locked = {item.pk: item for item in rows}

    missing = [pk for pk in unique_ids if pk not in locked]
    if missing:
        raise InventoryServiceError(
            f'InventoryItem pk(s) not found: {missing}. '
            'The item may have been deleted.'
        )

    return locked


# ── Manual adjustment service ─────────────────────────────────────────────────

def record_adjustment(
    *,
    inventory_item_id,
    new_on_hand,
    expected_on_hand,
    reason_code='',
    note='',
    performed_by=None,
    idempotency_key=None,
):
    """
    Set on_hand_quantity to new_on_hand, recording the change in the movement
    log.

    Rev 3 §H.5 adjust_stock pseudocode.

    Validation (in order):
      1. new_on_hand must be >= 0.
      2. new_on_hand must be != current on_hand (a no-op is rejected; callers
         should check before calling).
      3. expected_on_hand must match the current on_hand_quantity (optimistic
         concurrency guard — someone else may have moved stock since the form
         was loaded).
      4. new_on_hand must be >= current reserved_quantity (cannot create a
         situation where available_quantity would be negative).

    All validation happens after acquiring the row lock so the checks see
    the current committed state.

    Parameters
    ----------
    inventory_item_id : int
        PK of the InventoryItem to adjust.
    new_on_hand : Decimal or str
        The desired new on_hand_quantity value.
    expected_on_hand : Decimal or str
        The value the caller last read for on_hand_quantity. If this differs
        from the current DB value, the adjustment is rejected.
    reason_code : str, optional
        Short machine-readable reason (e.g. 'stock_count_correction').
    note : str, optional
        Human-readable staff note.
    performed_by : CustomUser, optional
        Staff member performing the adjustment.
    idempotency_key : str, optional
        If provided and a movement with this key already exists, the existing
        movement is returned without creating a duplicate.

    Returns
    -------
    IngredientMovementLog
        The newly created (or existing idempotent) movement row.

    Raises
    ------
    InventoryServiceError
        new_on_hand < 0 or is equal to current on_hand (no-op).
    StaleExpectedQuantityError
        expected_on_hand != current on_hand_quantity.
    ReservedConflictError
        new_on_hand < current reserved_quantity.
    """
    new_on_hand      = Decimal(str(new_on_hand))
    expected_on_hand = Decimal(str(expected_on_hand))

    if new_on_hand < Decimal('0'):
        raise InventoryServiceError('New on-hand quantity cannot be negative.')

    # Acquire the row lock inside the caller's transaction.
    locked = lock_inventory_items([inventory_item_id])
    item   = locked[inventory_item_id]

    # Optimistic concurrency: reject if someone else changed stock since load.
    if item.on_hand_quantity != expected_on_hand:
        raise StaleExpectedQuantityError(item, expected_on_hand, item.on_hand_quantity)

    on_hand_delta = new_on_hand - item.on_hand_quantity
    if on_hand_delta == Decimal('0'):
        raise InventoryServiceError(
            f'No change: "{item.name}" already has '
            f'{item.on_hand_quantity} {item.base_unit} on hand.'
        )

    # Guard: cannot set on-hand below what is currently reserved.
    if new_on_hand < item.reserved_quantity:
        raise ReservedConflictError(item, new_on_hand, item.reserved_quantity)

    on_hand_before  = item.on_hand_quantity
    reserved_before = item.reserved_quantity

    # Apply the change with a conditional UPDATE as a backstop.
    # On PostgreSQL the SELECT FOR UPDATE above already serialises access;
    # the WHERE clause here is an additional safety net.
    updated = InventoryItem.objects.filter(
        pk=item.pk,
        on_hand_quantity=on_hand_before,   # backstop: reject stale writes
    ).update(on_hand_quantity=new_on_hand)

    if not updated:
        raise InventoryServiceError(
            f'Stock for "{item.name}" was modified by a concurrent request. '
            'Please reload the page and try again.'
        )

    # Refresh the in-memory instance to reflect the DB change.
    item.refresh_from_db(fields=['on_hand_quantity'])

    movement = IngredientMovementLog.record(
        inventory_item=item,
        movement_type=IngredientMovementLog.MOVEMENT_ADJUSTMENT,
        on_hand_delta=on_hand_delta,
        reserved_delta=Decimal('0'),
        on_hand_before=on_hand_before,
        reserved_before=reserved_before,
        reason_code=reason_code,
        note=note,
        idempotency_key=idempotency_key,
        performed_by=performed_by,
    )

    return movement


# ── Wastage service ───────────────────────────────────────────────────────────

def record_wastage(
    *,
    inventory_item_id,
    quantity,
    reason_code='',
    note='',
    performed_by=None,
    idempotency_key=None,
):
    """
    Record a wastage / spoilage event, reducing on_hand_quantity.

    Rev 3 §H.5 record_wastage pseudocode.

    Wastage reduces on_hand only (not reserved). Only available stock
    (on_hand − reserved) may be wasted through this service. Waste of
    reserved stock is handled through the order cancellation path.

    Parameters
    ----------
    inventory_item_id : int
        PK of the InventoryItem to mark as wasted.
    quantity : Decimal or str
        Quantity to write off, in the item's base unit. Must be > 0.
    reason_code : str, optional
        Short machine-readable reason (e.g. 'expired', 'spilled', 'damaged').
    note : str, optional
        Human-readable staff note.
    performed_by : CustomUser, optional
        Staff member recording the wastage.
    idempotency_key : str, optional
        Duplicate-submission guard (see record_adjustment).

    Returns
    -------
    IngredientMovementLog
        The newly created (or existing idempotent) movement row.

    Raises
    ------
    InventoryServiceError
        quantity <= 0.
    ExceedsAvailableError
        quantity > available stock (on_hand − reserved).
    """
    quantity = Decimal(str(quantity))

    if quantity <= Decimal('0'):
        raise InventoryServiceError(
            'Wastage quantity must be greater than zero.'
        )

    # Acquire the row lock inside the caller's transaction.
    locked = lock_inventory_items([inventory_item_id])
    item   = locked[inventory_item_id]

    available = item.on_hand_quantity - item.reserved_quantity
    if quantity > available:
        raise ExceedsAvailableError(item, quantity, available)

    on_hand_before  = item.on_hand_quantity
    reserved_before = item.reserved_quantity
    new_on_hand     = on_hand_before - quantity

    # Conditional UPDATE backstop (same pattern as record_adjustment).
    updated = InventoryItem.objects.filter(
        pk=item.pk,
        on_hand_quantity=on_hand_before,
    ).update(on_hand_quantity=new_on_hand)

    if not updated:
        raise InventoryServiceError(
            f'Stock for "{item.name}" was modified by a concurrent request. '
            'Please reload the page and try again.'
        )

    item.refresh_from_db(fields=['on_hand_quantity'])

    movement = IngredientMovementLog.record(
        inventory_item=item,
        movement_type=IngredientMovementLog.MOVEMENT_WASTAGE,
        on_hand_delta=-quantity,
        reserved_delta=Decimal('0'),
        on_hand_before=on_hand_before,
        reserved_before=reserved_before,
        reason_code=reason_code,
        note=note,
        idempotency_key=idempotency_key,
        performed_by=performed_by,
    )

    return movement


# ── Purchase service ──────────────────────────────────────────────────────────

# Phase 3-2 imports — placed here (not at module top) to keep the import
# section minimal for the existing services and avoid circular-import risk
# from the new Phase 3-1 models during early startup.
from decimal import ROUND_HALF_UP


class FractionalPcsError(InventoryServiceError):
    """
    Raised when a purchase of a 'pcs' item yields a fractional base_quantity.

    Rev 3 §D.2: 'pcs items accept whole numbers only'. A purchase of 2.5
    boxes × 3 pcs/box = 7.500 pcs is fine (whole), but 2.5 boxes × 3.1
    pcs/box = 7.750 pcs is not.
    """
    def __init__(self, item, base_quantity):
        self.item         = item
        self.base_quantity = base_quantity
        super().__init__(
            f'Purchase of "{item.name}" would add {base_quantity} pcs, '
            'which is not a whole number. '
            'Adjust the purchase quantity or conversion factor.'
        )


class PurchaseLineError(InventoryServiceError):
    """
    Raised for a validation failure on a specific purchase line (e.g. inactive
    item, non-positive base_quantity after rounding).

    Carries `line_index` (0-based) so the caller can point to the offending
    line in the UI.
    """
    def __init__(self, message, line_index=None):
        self.line_index = line_index
        super().__init__(message)


def _compute_base_quantity(purchase_quantity, conversion_factor):
    """
    Apply the single rounding rule from Rev 3 §D.7.

        base_quantity = quantize(purchase_quantity × conversion_factor,
                                 0.001, ROUND_HALF_UP)

    Both inputs are converted to Decimal via str() to avoid any float
    representation error before the multiplication.  The ROUND_HALF_UP
    mode ensures 0.0005 rounds to 0.001 (not 0.000 as ROUND_HALF_EVEN
    would give in some cases).

    This is the ONLY place rounding occurs in the whole inventory design.
    """
    qty    = Decimal(str(purchase_quantity))
    factor = Decimal(str(conversion_factor))
    return (qty * factor).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)


def _lock_unit_conversions(uc_ids):
    """Lock UnitConversion rows in ascending PK order.

    Lock ordering (Rev 3 §H.1 extension for purchase-unit concurrency):
      Level 3a — InventoryItem rows, ascending pk (existing, unchanged).
      Level 3b — UnitConversion rows, ascending pk (new).

    UnitConversion is a child of InventoryItem (FK), so acquiring
    InventoryItem locks first, then UnitConversion locks, is consistent
    with the parent-before-child rule and cannot create a cycle.

    The management views (edit, deactivate, delete) acquire UnitConversion
    locks but NOT InventoryItem locks, so they always wait on an in-progress
    purchase rather than the other way around — no deadlock is possible.

    On SQLite, select_for_update() is a no-op but the conditional-UPDATE
    backstop in the write path maintains correctness.
    """
    from apps.inventory.models import UnitConversion as _UC

    unique_ids = sorted(set(int(pk) for pk in uc_ids))
    if not unique_ids:
        return {}

    rows = (
        _UC.objects
        .select_for_update()
        .filter(pk__in=unique_ids)
        .order_by('pk')
    )
    locked = {uc.pk: uc for uc in rows}

    missing = [pk for pk in unique_ids if pk not in locked]
    if missing:
        raise PurchaseLineError(
            f'UnitConversion pk(s) not found: {missing}. '
            'The purchase unit may have been deleted since you loaded the form. '
            'Please reload the Record Purchase page and try again.',
        )
    return locked


def record_purchase(
    *,
    purchase_date,
    lines,
    idempotency_key,
    notes='',
    performed_by=None,
):
    """
    Record a stock-purchase event: create the purchase header, purchase lines,
    update on-hand stock, and write movement logs.

    Rev 3 §D.7, §H.1, §H.5.

    This service opens its own ``transaction.atomic()`` block because a purchase
    is a top-level write operation (unlike adjustment/wastage, which are called
    from views that supply their own outer atomic context).  The entire purchase —
    header, all lines, all stock updates, all movement rows — commits or rolls
    back as one unit.

    Idempotency
    -----------
    If ``idempotency_key`` already exists in ``StockPurchase``, the existing
    record is returned immediately without touching inventory or writing
    movement logs.  This allows the purchase form to safely retry after a
    network timeout.

    If the key is submitted with *different* line data, the already-committed
    purchase is returned unchanged (the new payload is silently ignored).
    Rev 3 §D.12 records this as the correct safe behavior: the first committed
    write wins; retries must be payload-identical in practice.  The caller
    should surface the returned purchase to the user for confirmation.

    Parameters
    ----------
    purchase_date : datetime.date
        The date the stock was received.
    lines : list[dict]
        Each element must contain:
          ``inventory_item_id``  : int   — PK of the InventoryItem
          ``purchase_unit``      : str   — purchase unit name (snapshot)
          ``purchase_quantity``  : Decimal or str — quantity in purchase_unit
          ``conversion_factor``  : Decimal or str — factor from UnitConversion
        Required for concurrency-safe operation:
          ``unit_conversion_id`` : int   — PK of the UnitConversion row.
              When present, the service re-fetches and re-validates the
              UnitConversion inside the write transaction (existence, ownership,
              is_active) and uses its authoritative purchase_unit and
              conversion_factor rather than trusting the view-layer values.
              Legacy callers that omit this key continue to work using the
              view-resolved values, but do not receive the race-condition
              protection.
        Optional per-line keys:
          ``note``              : str   — staff note on this line
          ``reason_code``       : str   — machine-readable code
    idempotency_key : str
        Unique key for this purchase document.  Duplicate keys return the
        existing document.
    notes : str, optional
        Header-level notes (supplier name, invoice number, etc.).
    performed_by : CustomUser, optional
        Staff member recording the purchase.

    Returns
    -------
    StockPurchase
        The newly created (or pre-existing idempotent) purchase record.

    Raises
    ------
    PurchaseLineError
        A line references an inactive item or conversion, yields a non-positive
        base_quantity, contains an invalid purchase_quantity / conversion_factor,
        or names a UnitConversion that no longer exists, is deactivated, or
        belongs to a different inventory item.
    FractionalPcsError
        A 'pcs' item yields a fractional base_quantity after rounding.
    InventoryServiceError
        Any other validation failure (e.g. empty lines list).
    """
    from apps.inventory.models import StockPurchase, StockPurchaseItem

    if not lines:
        raise InventoryServiceError('A purchase must have at least one line.')

    # ── Idempotency check (outside the write transaction) ────────────────────
    # Using get_or_create here would be a read-modify-write race; instead we
    # attempt a plain fetch first.  If the key already exists we return early
    # before acquiring any locks.  If it doesn't exist yet, we proceed into
    # the atomic block where the unique constraint is the final guard.
    existing = StockPurchase.objects.filter(
        idempotency_key=idempotency_key
    ).first()
    if existing is not None:
        return existing

    # ── Pre-compute base_quantity for every line ──────────────────────────────
    # Done before the transaction so validation errors surface cheaply.
    prepared_lines = []
    for idx, line in enumerate(lines):
        try:
            purchase_qty = Decimal(str(line['purchase_quantity']))
            factor       = Decimal(str(line['conversion_factor']))
        except Exception as exc:
            raise PurchaseLineError(
                f'Line {idx}: invalid purchase_quantity or conversion_factor — {exc}',
                line_index=idx,
            ) from exc

        if purchase_qty <= Decimal('0'):
            raise PurchaseLineError(
                f'Line {idx}: purchase_quantity must be greater than zero '
                f'(got {purchase_qty}).',
                line_index=idx,
            )
        if factor <= Decimal('0'):
            raise PurchaseLineError(
                f'Line {idx}: conversion_factor must be greater than zero '
                f'(got {factor}).',
                line_index=idx,
            )

        base_qty = _compute_base_quantity(purchase_qty, factor)

        if base_qty <= Decimal('0'):
            raise PurchaseLineError(
                f'Line {idx}: computed base_quantity is {base_qty}, '
                'which is not positive. Check purchase_quantity and factor.',
                line_index=idx,
            )

        prepared_lines.append({
            'inventory_item_id': int(line['inventory_item_id']),
            'purchase_unit':     str(line['purchase_unit']),
            'purchase_quantity': purchase_qty,
            'conversion_factor': factor,
            'base_quantity':     base_qty,
            'note':              line.get('note', ''),
            'reason_code':       line.get('reason_code', ''),
            # Pass through the UnitConversion PK when the caller (view) supplies
            # it; None for legacy service-only callers that omit it.
            'unit_conversion_id': (
                int(line['unit_conversion_id'])
                if line.get('unit_conversion_id') is not None
                else None
            ),
        })

    # ── Atomic write block ────────────────────────────────────────────────────
    with transaction.atomic():

        # Re-check idempotency inside the transaction.  A concurrent request
        # with the same key may have committed between our outer check and
        # here.  The unique constraint on idempotency_key would also raise an
        # IntegrityError if we tried to create a duplicate, but catching that
        # inside an active atomic block would leave the transaction in a broken
        # savepoint state.  Re-reading is the clean approach.
        existing = StockPurchase.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing is not None:
            return existing

        # ── Lock all affected InventoryItem rows in ascending PK order ────────
        # Rev 3 §H.1 level 3: one ordered SELECT ... FOR UPDATE.
        # Manual purchase operations take only level 3 locks (no Order or
        # Product locks), so they never invert the hierarchy.
        item_ids = [pl['inventory_item_id'] for pl in prepared_lines]
        locked   = lock_inventory_items(item_ids)

        # ── Lock and re-validate UnitConversion rows (level 3b) ──────────────
        # Lock conversions in ascending pk order AFTER InventoryItem locks so
        # the acquisition order is consistent: InventoryItem (parent) always
        # before UnitConversion (child).  This matches what purchase_unit_edit,
        # _toggle_active, and _delete do — they lock UnitConversion alone but
        # never InventoryItem — so purchases always wait on management writes,
        # never the reverse, eliminating any deadlock opportunity.
        #
        # ``unit_conversion_id`` is set by the view when it resolved the
        # conversion from the form submission.  Legacy callers that omit it
        # (e.g. direct service tests) fall back to the view-layer factor and
        # unit name, which is acceptable for those isolated test scenarios but
        # does not carry the race-condition guarantee.
        uc_ids = [
            pl['unit_conversion_id']
            for pl in prepared_lines
            if pl.get('unit_conversion_id') is not None
        ]
        locked_ucs = _lock_unit_conversions(uc_ids) if uc_ids else {}

        # For every line that supplied a unit_conversion_id, replace the
        # view-resolved purchase_unit and conversion_factor with the
        # authoritative values read under lock, and validate that the
        # conversion still exists, belongs to the stated item, and is active.
        for idx, pl in enumerate(prepared_lines):
            uc_id = pl.get('unit_conversion_id')
            if uc_id is None:
                continue
            uc = locked_ucs.get(uc_id)
            # _lock_unit_conversions raises if the pk is missing, but guard
            # defensively in case a caller passes a mixture.
            if uc is None:
                raise PurchaseLineError(
                    f'Line {idx}: purchase unit (id={uc_id}) was not found. '
                    'It may have been deleted since you loaded the form. '
                    'Please reload the Record Purchase page and try again.',
                    line_index=idx,
                )
            if uc.inventory_item_id != pl['inventory_item_id']:
                raise PurchaseLineError(
                    f'Line {idx}: purchase unit "{uc.purchase_unit}" does not '
                    f'belong to the submitted inventory item. '
                    'The form submission may have been tampered with.',
                    line_index=idx,
                )
            if not uc.is_active:
                raise PurchaseLineError(
                    f'Line {idx}: purchase unit "{uc.purchase_unit}" for '
                    f'"{locked[pl["inventory_item_id"]].name}" has been '
                    'deactivated since you loaded the form. '
                    'Please reload the Record Purchase page and try again.',
                    line_index=idx,
                )
            # Overwrite view-layer values with the authoritative locked row.
            # This is the key step: even if the admin edited the factor
            # between resolve_conversion() and now, the purchase uses the
            # value that was current when this transaction committed.
            pl['purchase_unit']     = uc.purchase_unit
            pl['conversion_factor'] = uc.conversion_factor
            # Re-compute base_quantity with the authoritative factor so the
            # StockPurchaseItem snapshot and stock increment are always
            # consistent with the locked configuration.
            new_base_qty = _compute_base_quantity(
                pl['purchase_quantity'], pl['conversion_factor'])
            if new_base_qty <= Decimal('0'):
                raise PurchaseLineError(
                    f'Line {idx}: authoritative base_quantity is '
                    f'{new_base_qty}, which is not positive.',
                    line_index=idx,
                )
            item = locked[pl['inventory_item_id']]
            if item.base_unit == InventoryItem.BASE_UNIT_PCS:
                if new_base_qty % Decimal('1') != Decimal('0'):
                    raise FractionalPcsError(item, new_base_qty)
            pl['base_quantity'] = new_base_qty

        # ── Validate items under lock ─────────────────────────────────────────
        for idx, pl in enumerate(prepared_lines):
            item = locked[pl['inventory_item_id']]
            if not item.is_active:
                raise PurchaseLineError(
                    f'Line {idx}: inventory item "{item.name}" is inactive '
                    'and cannot receive stock.',
                    line_index=idx,
                )
            # pcs items must receive whole-number quantities (Rev 3 §D.2).
            if item.base_unit == InventoryItem.BASE_UNIT_PCS:
                if pl['base_quantity'] % Decimal('1') != Decimal('0'):
                    raise FractionalPcsError(item, pl['base_quantity'])

        # ── Create the purchase header with savepoint-based idempotency guard ───
        #
        # The outer and inner re-reads above handle the common sequential case
        # (a user clicking Submit twice with a gap between clicks).
        #
        # For true concurrent requests arriving with the *same unused key*:
        #   1. Both pass the outer read — the key does not exist yet.
        #   2. Both enter this transaction.
        #   3. Both pass the inner re-read under READ COMMITTED (neither has
        #      committed yet, so neither sees the other's uncommitted row).
        #   4. One of them calls objects.create() first and commits.
        #   5. The second one's create() raises IntegrityError on the unique
        #      constraint.
        #
        # If the IntegrityError escapes the transaction, Django marks the
        # whole transaction as needing rollback and the caller gets an
        # unhandled exception — leaving no partial state but giving no useful
        # result either.
        #
        # The safe pattern on PostgreSQL is a SAVEPOINT: we try the create
        # inside a nested atomic block (savepoint).  If it raises IntegrityError
        # the savepoint is rolled back (only the failed create is undone; the
        # outer transaction stays alive) and we re-read to obtain the
        # committed row that won the race.
        #
        # On SQLite the savepoint is accepted and the rollback works
        # identically (SQLite serialises all writes so the race cannot occur,
        # but the code path is still exercised and safe).
        try:
            with transaction.atomic(savepoint=True):
                purchase = StockPurchase.objects.create(
                    purchase_date=purchase_date,
                    notes=notes,
                    performed_by=performed_by,
                    idempotency_key=idempotency_key,
                )
        except IntegrityError:
            # Another transaction committed the same key while we were inside
            # this one.  Fetch the winner and return it immediately — no stock
            # changes, no lines, no movement logs.
            committed = StockPurchase.objects.filter(
                idempotency_key=idempotency_key
            ).first()
            if committed is None:
                # Should be unreachable: the constraint fired so the row must
                # exist.  Raise so the caller can investigate.
                raise InventoryServiceError(
                    f'Concurrent purchase with key "{idempotency_key}" '
                    'raised IntegrityError but the committed row was not found.'
                )
            return committed

        # ── Process each line in ascending item PK order ──────────────────────
        # Rev 3 §H.5: "FOR line IN lines ascending by item id"
        sorted_lines = sorted(prepared_lines, key=lambda pl: pl['inventory_item_id'])

        for pl in sorted_lines:
            item         = locked[pl['inventory_item_id']]
            base_qty     = pl['base_quantity']
            on_hand_before  = item.on_hand_quantity
            reserved_before = item.reserved_quantity
            new_on_hand     = on_hand_before + base_qty

            # ── Create the purchase line (snapshot) ───────────────────────────
            purchase_item = StockPurchaseItem.objects.create(
                purchase=purchase,
                inventory_item=item,
                purchase_unit=pl['purchase_unit'],
                purchase_quantity=pl['purchase_quantity'],
                conversion_factor=pl['conversion_factor'],
                base_quantity=base_qty,
            )

            # ── Apply stock update: conditional UPDATE as backstop ────────────
            # On PostgreSQL, SELECT FOR UPDATE above serialises access.
            # The WHERE clause is an additional safety net (same as Phase 2A).
            # Stock must only increase on a purchase; never decrease.
            updated = InventoryItem.objects.filter(
                pk=item.pk,
                on_hand_quantity=on_hand_before,   # backstop: reject stale writes
            ).update(on_hand_quantity=new_on_hand)

            if not updated:
                raise InventoryServiceError(
                    f'Stock for "{item.name}" was modified by a concurrent '
                    'request. Please try the purchase again.'
                )

            # Refresh the in-memory instance so the next iteration (if this
            # item appears in multiple lines — disallowed by schema but
            # defensive) reads the updated value.
            item.refresh_from_db(fields=['on_hand_quantity'])

            # ── Write the movement log ────────────────────────────────────────
            IngredientMovementLog.record(
                inventory_item=item,
                movement_type=IngredientMovementLog.MOVEMENT_PURCHASE,
                on_hand_delta=base_qty,
                reserved_delta=Decimal('0'),
                on_hand_before=on_hand_before,
                reserved_before=reserved_before,
                reason_code=pl['reason_code'],
                note=pl['note'],
                purchase_item=purchase_item,
                performed_by=performed_by,
            )

    return purchase


# ══════════════════════════════════════════════════════════════════════════════
# Phase 4B-3 — resolve_plan() Service
# ══════════════════════════════════════════════════════════════════════════════
#
# Implements Rev 3 §I.2: the read-only resolver that converts a
# (product, size, order_type) request into a ResolvedPlan containing
# every ingredient and packaging component needed for one unit.
#
# This module is deliberately read-only.  resolve_plan() acquires no locks,
# writes nothing to the database, and changes no stock quantities.
# The caller (place_order_inventory, Phase 5B) holds the Product-row locks
# before calling here, consistent with Rev 3 §H.2 and §H.9.
# ══════════════════════════════════════════════════════════════════════════════

import dataclasses


# ── Configuration-error exception hierarchy ───────────────────────────────────
#
# Rev 3 has two names for configuration errors raised by resolve_plan:
#   §I.2 pseudocode uses the four specific names below.
#   §H.2 comment and §H.7 use "RecipeIncompleteError" as the umbrella.
#   §H.7: "InsufficientStockError, RecipeIncompleteError, and
#           DispositionRequired subclass ValueError"
#
# We reconcile this by making RecipeIncompleteError the shared base class
# for all four, while each specific class adds its own context attributes.
# The existing view-level `except ValueError` handlers catch all of them
# because InventoryServiceError already subclasses ValueError.

class RecipeIncompleteError(InventoryServiceError):
    """
    Base class for all configuration errors raised by resolve_plan().

    Rev 3 §H.7: subclasses ValueError (via InventoryServiceError) so the
    existing view-level except-ValueError handlers catch it without change.

    All four specific resolve_plan exceptions subclass this one so that
    place_order_inventory callers can either catch them all with one
    `except RecipeIncompleteError` or handle each specifically.
    """


class RecipeMissingError(RecipeIncompleteError):
    """
    No approved recipe exists for the requested (product, size, order_type).

    Rev 3 §I.2: "IF none: RAISE RecipeMissingError".

    Raised when:
    - No Recipe row at all for (product, size).
    - Only draft or retired recipes exist (neither counts as approved).
    """
    def __init__(self, product_id, size, order_type):
        self.product_id = product_id
        self.size       = size
        self.order_type = order_type
        super().__init__(
            f'No approved recipe for product_id={product_id}, '
            f'size={size!r}, order_type={order_type!r}. '
            'A draft or retired recipe exists but only approved recipes '
            'may be used for order placement.'
        )


class AmbiguousRecipeError(RecipeIncompleteError):
    """
    More than one approved recipe matches the request.

    Rev 3 §I.2: "IF many: RAISE AmbiguousRecipeError".

    This indicates a misconfigured state: two approved recipes exist for the
    same (product, size). The DB partial unique index
    recipe_one_approved_per_product_size prevents this; the check here is the
    backstop.
    """
    def __init__(self, product_id, size, order_type, matching_ids):
        self.product_id   = product_id
        self.size         = size
        self.order_type   = order_type
        self.matching_ids = matching_ids
        super().__init__(
            f'Ambiguous recipe configuration for product_id={product_id}, '
            f'size={size!r}, order_type={order_type!r}: '
            f'{len(matching_ids)} approved recipes found '
            f'(recipe ids: {matching_ids}). '
            'Retire all but one approved recipe for this combination.'
        )


class PackagingRuleMissingError(RecipeIncompleteError):
    """
    No ProductPackagingRule exists for the requested (product, size, order_type).

    Rev 3 §I.2: "IF rule IS NONE: RAISE PackagingRuleMissingError".
    Silence is never treated as 'no packaging' — an explicit rule is required.
    """
    def __init__(self, product_id, size, order_type):
        self.product_id = product_id
        self.size       = size
        self.order_type = order_type
        super().__init__(
            f'No packaging rule for product_id={product_id}, '
            f'size={size!r}, order_type={order_type!r}. '
            'Create a ProductPackagingRule with an approved profile or '
            'explicitly set no_packaging=True.'
        )


class InactiveItemError(RecipeIncompleteError):
    """
    A referenced InventoryItem is inactive, or its item_type does not match
    the expected type for its context.

    Rev 3 §I.2: "REQUIRE every referenced item is active, recipe items are
    ingredients, packaging items are packaging."
    Rev 3 §I.3: "Orders fail loudly with InactiveItemError."

    Raised in two situations:
    1. item.is_active is False.
    2. A RecipeItem references an item with item_type != 'ingredient'.
    3. A PackagingProfileItem references an item with item_type != 'packaging'.

    Also raised when the PackagingProfile referenced by a rule is not
    'approved' (a rule must point at an approved profile; a retired or
    profile that needs approval fails validation here).
    """
    def __init__(self, message, item=None):
        self.item = item
        super().__init__(message)


# ── ResolvedPlan data structures ──────────────────────────────────────────────

#: Constants for ResolvedPlanComponent.component_source.
#: These match the 'recipe' | 'packaging' vocabulary used in
#: OrderIngredientReservationItem.component_source (Rev 3 §D.10).
COMPONENT_SOURCE_RECIPE    = 'recipe'
COMPONENT_SOURCE_PACKAGING = 'packaging'


@dataclasses.dataclass(frozen=True)
class ResolvedPlanComponent:
    """
    One ingredient or packaging requirement from a resolved plan.

    Rev 3 §D.10 maps directly to OrderIngredientReservationItem fields:
      inventory_item       → inventory_item FK
      component_source     → component_source ('recipe' | 'packaging')
      source_recipe_id     → source_recipe FK (null for packaging)
      source_packaging_profile_id → source_packaging_profile FK (null for ingredients)
      source_revision      → source_revision snapshot
      quantity_per_unit    → quantity_per_unit snapshot (Decimal, base units)

    Frozen so callers cannot mutate snapshot data after resolution.
    """
    inventory_item:               object    # InventoryItem instance
    component_source:             str       # COMPONENT_SOURCE_RECIPE or COMPONENT_SOURCE_PACKAGING
    source_recipe_id:             int | None
    source_packaging_profile_id:  int | None
    source_revision:              int
    quantity_per_unit:            Decimal


@dataclasses.dataclass(frozen=True)
class ResolvedPlan:
    """
    The complete ingredient + packaging plan for one unit of a product at a
    given size and order type.

    Rev 3 §I.2: "RETURN plan(components = recipe items + packaging items,
    with ids, revisions, quantities)".

    Fields
    ------
    product_id : int
        PK of the Product this plan was resolved for.
    size : str
        The size dimension (from Recipe.SIZE_CHOICES vocabulary).
    order_type : str
        'dine_in' or 'takeout'.
    recipe : Recipe
        The one approved Recipe that was selected.
    packaging_rule : ProductPackagingRule
        The rule that determined whether packaging is needed.
    components : tuple[ResolvedPlanComponent, ...]
        All ingredient components (source='recipe') followed by all
        packaging components (source='packaging').
        Empty packaging section when packaging_rule.no_packaging is True.

    Usage by place_order_inventory (Phase 5B)
    -----------------------------------------
    For one order line of quantity Q:
        required[comp.inventory_item.pk] += comp.quantity_per_unit * Q
    """
    product_id:      int
    size:            str
    order_type:      str
    recipe:          object    # Recipe instance
    packaging_rule:  object    # ProductPackagingRule instance
    components:      tuple     # tuple[ResolvedPlanComponent, ...]


# ── resolve_plan() ────────────────────────────────────────────────────────────

def resolve_plan(product_id, size, order_type):
    """
    Resolve the complete ingredient and packaging plan for one unit of a
    product at a given size and order type.

    Rev 3 §I.2 FUNCTION resolve_plan(product, size, order_type).

    This function is read-only.  It acquires no locks, writes nothing to the
    database, and does not modify any stock quantity.  The caller is
    responsible for holding the Product-row lock before calling here
    (Rev 3 §H.9) so that the configuration read here cannot race with a
    configuration write.

    Resolution steps
    ----------------
    1. Find the approved Recipe row for (product, size).
       Exactly one must exist; zero → RecipeMissingError, two+ → AmbiguousRecipeError.
       The same recipe serves both dine-in and takeout; the order type only
       affects packaging.

    2. Find the ProductPackagingRule for (product, size, order_type).
       Missing → PackagingRuleMissingError.

    3. If rule.no_packaging is True, packaging components are empty.
       Otherwise, verify rule.profile.status == 'approved'.

    4. Validate every referenced InventoryItem:
       - must be active (is_active=True) → InactiveItemError if not
       - RecipeItem items must have item_type='ingredient' → InactiveItemError
       - PackagingProfileItem items must have item_type='packaging' → InactiveItemError

    5. Return a ResolvedPlan with all components.

    Parameters
    ----------
    product_id : int
        PK of the menu.Product to resolve.
    size : str
        One of the SIZE_CHOICES values: 'none', 'small', 'medium', 'large', 'hot'.
    order_type : str
        'dine_in', 'takeout', or 'delivery'. Delivery uses the takeout
        packaging rule as an explicit Phase 1 interim policy.

    Returns
    -------
    ResolvedPlan
        Frozen dataclass with recipe, packaging_rule, and components list.

    Raises
    ------
    RecipeMissingError
        No approved recipe for (product, size, order_type).
    AmbiguousRecipeError
        More than one approved recipe matches (product, size, order_type).
    PackagingRuleMissingError
        No ProductPackagingRule for (product, size, order_type).
    InactiveItemError
        A referenced InventoryItem is inactive, wrong item_type, or the
        referenced packaging profile is not 'approved'.
    """
    # Deferred imports — avoid circular import risk during startup and keep the
    # top of services.py clean, consistent with the Phase 3 import pattern.
    from apps.inventory.models import (
        Recipe,
        RecipeItem,
        PackagingProfile,
        PackagingProfileItem,
        ProductPackagingRule,
    )

    # ── Step 1: recipe resolution ─────────────────────────────────────────────
    # One approved recipe serves both order types; the order type is used only
    # for the packaging rule below.  prefetch_related loads the recipe's items
    # and their inventory_item in one trip so the validation loop (step 4) does
    # not issue N+1 queries.
    candidates = list(
        Recipe.objects
        .filter(
            product_id=product_id,
            size=size,
            status=Recipe.STATUS_APPROVED,
        )
        .prefetch_related('items__inventory_item')
        .order_by('id')
    )

    if len(candidates) == 0:
        raise RecipeMissingError(product_id, size, order_type)

    if len(candidates) > 1:
        raise AmbiguousRecipeError(
            product_id, size, order_type,
            matching_ids=[r.pk for r in candidates],
        )

    recipe = candidates[0]

    # ── Step 2: packaging rule lookup ─────────────────────────────────────────
    # Rev 3 §D.6: ProductPackagingRule has no 'all' order_type; the lookup is
    # always an exact match on (product, size, order_type).
    # ppr_unique_combination guarantees at most one row; .get() is safe but we
    # use filter/first to return None rather than DoesNotExist on a miss.
    # Phase 1 interim delivery policy: ProductPackagingRule has no delivery
    # choice yet, so delivery resolves packaging materials through the takeout
    # rule. This mapping is explicit and does not change the packaging fee
    # policy (delivery fee remains ₱0.00 pending business confirmation).
    rule_order_type = 'takeout' if order_type == 'delivery' else order_type
    try:
        rule = ProductPackagingRule.objects.get(
            product_id=product_id,
            size=size,
            order_type=rule_order_type,
        )
    except ProductPackagingRule.DoesNotExist:
        raise PackagingRuleMissingError(product_id, size, order_type)

    # ── Step 3: packaging profile validation ──────────────────────────────────
    # Rev 3 §I.2: "REQUIRE rule.profile.status = 'approved'"
    # (only checked when no_packaging is False — a profile must be set and live)
    packaging_items = []   # list[PackagingProfileItem]

    if not rule.no_packaging:
        # profile is guaranteed non-null by ppr_profile_xor_none constraint
        # when no_packaging is False, but we access .profile which is a FK —
        # prefetch_related is not used on the rule, so access it directly.
        profile = rule.profile
        if profile.status != PackagingProfile.STATUS_APPROVED:
            raise InactiveItemError(
                f'Packaging profile {profile.pk!r} ({profile.name!r}) '
                f'has status={profile.status!r} but must be "approved". '
                'Repoint the rule to an approved profile.',
                item=None,
            )
        packaging_items = list(
            PackagingProfileItem.objects
            .filter(profile=profile)
            .select_related('inventory_item')
            .order_by('id')
        )

    # ── Step 4: validate all referenced items ─────────────────────────────────
    # Rev 3 §I.2: "REQUIRE every referenced item is active, recipe items are
    # ingredients, packaging items are packaging."
    # We validate here (before building components) so any error fires before
    # the caller wastes time on downstream processing.

    recipe_items = list(recipe.items.select_related('inventory_item').order_by('id'))

    for ri in recipe_items:
        item = ri.inventory_item
        if not item.is_active:
            raise InactiveItemError(
                f'Ingredient "{item.name}" (id={item.pk}) referenced by '
                f'recipe {recipe.pk} is inactive. '
                'Reactivate the item or update the recipe.',
                item=item,
            )
        if item.item_type != 'ingredient':
            raise InactiveItemError(
                f'Item "{item.name}" (id={item.pk}) in recipe {recipe.pk} '
                f'has item_type={item.item_type!r} but must be "ingredient".',
                item=item,
            )

    for ppi in packaging_items:
        item = ppi.inventory_item
        if not item.is_active:
            raise InactiveItemError(
                f'Packaging item "{item.name}" (id={item.pk}) referenced by '
                f'profile {rule.profile_id} is inactive. '
                'Reactivate the item or update the packaging profile.',
                item=item,
            )
        if item.item_type != 'packaging':
            raise InactiveItemError(
                f'Item "{item.name}" (id={item.pk}) in packaging profile '
                f'{rule.profile_id} has item_type={item.item_type!r} '
                'but must be "packaging".',
                item=item,
            )

    # ── Step 5: build the resolved components list ────────────────────────────
    # Rev 3 §I.2: "RETURN plan(components = recipe items + packaging items,
    #                           with ids, revisions, quantities)"
    # Ingredient components come first, then packaging components.

    components = []

    for ri in recipe_items:
        components.append(
            ResolvedPlanComponent(
                inventory_item=ri.inventory_item,
                component_source=COMPONENT_SOURCE_RECIPE,
                source_recipe_id=recipe.pk,
                source_packaging_profile_id=None,
                source_revision=recipe.revision,
                quantity_per_unit=ri.quantity,
            )
        )

    for ppi in packaging_items:
        components.append(
            ResolvedPlanComponent(
                inventory_item=ppi.inventory_item,
                component_source=COMPONENT_SOURCE_PACKAGING,
                source_recipe_id=None,
                source_packaging_profile_id=rule.profile_id,
                source_revision=rule.profile.revision,
                quantity_per_unit=ppi.quantity,
            )
        )

    return ResolvedPlan(
        product_id=product_id,
        size=size,
        order_type=order_type,
        recipe=recipe,
        packaging_rule=rule,
        components=tuple(components),
    )


# ══════════════════════════════════════════════════════════════════════════════
# Phase 4B-4 — get_available_units() Service
# ══════════════════════════════════════════════════════════════════════════════
#
# Implements Rev 3 §C.2 and §E.3b: the read-only availability function that
# answers "how many units of this product can still be sold right now?"
#
# For legacy products: returns Product.stock_quantity (unchanged behaviour).
# For ingredient-tracked products: resolves the approved plan and returns the
# minimum of floor(available / quantity_per_unit) over all components.
#
# This function is read-only.  It acquires no locks, writes nothing to the
# database, and changes no stock quantities.  It is a pure informational
# check that call sites (cart, checkout, POS, dashboard — Phase 5B) use
# to gate or cap the quantity a customer may order.
# ══════════════════════════════════════════════════════════════════════════════

import math
import typing


# ── Return structure ──────────────────────────────────────────────────────────

class AvailabilityResult(typing.NamedTuple):
    """
    Return value of get_available_units().

    Rev 3 §E.3b: "If no complete approved plan exists it returns 0 with a
    reason, so the product is not sellable rather than silently under-deducted."

    Fields
    ------
    units : int
        How many product units can be sold right now (>= 0).
        0 means either genuinely out of stock or configuration is incomplete.
    configuration_complete : bool
        True  — units reflects actual stock availability.
        False — plan resolution failed; units is 0 because the configuration
                is broken, not necessarily because stock is exhausted.
                Rev 3 §E.3b: "show a configuration warning for ingredient
                products lacking an approved plan" (Phase 5B POS / dashboard).
    reason : str
        Human-readable explanation.  Empty string when everything is fine.
    """
    units:                  int
    configuration_complete: bool
    reason:                 str


# ── Availability function ─────────────────────────────────────────────────────

def get_available_units(product, size, order_type=None):
    """
    Return how many units of a product at a given size can be sold right now.

    Rev 3 §C.2 and §E.3b.

    This function is read-only.  It acquires no locks and writes nothing to
    the database.  The result is a best-effort estimate: it can be stale by
    the time an order is placed, and the authoritative check is always the
    reservation at placement (Rev 3 §E.3b).  A 1-unit stale over-estimate
    results in a clear InsufficientStockError at placement; it never silently
    under-deducts (Rev 3 §T9).

    Routing by tracking mode (Rev 3 §C.2)
    ──────────────────────────────────────
    Legacy product (inventory_tracking_mode='legacy'):
        Returns product.stock_quantity directly.  size and order_type are
        irrelevant: legacy stock is not split by size or order type.

    Ingredient-tracked product (inventory_tracking_mode='ingredient'):
        Calls resolve_plan() to obtain the complete approved plan, then
        returns min(floor(available / quantity_per_unit)) over all components.
        Both ingredient and packaging components count.

        If resolve_plan() raises RecipeIncompleteError (any subclass —
        RecipeMissingError, AmbiguousRecipeError, PackagingRuleMissingError,
        InactiveItemError), returns 0 with configuration_complete=False so
        the caller can show an admin warning instead of a stock-out message.

    Optional order_type (Rev 3 §E.3b)
    ────────────────────────────────────
    When order_type is None (cart stage, order type not yet known):
        "Use the most restrictive applicable order type."
        Both 'dine_in' and 'takeout' are applicable at the cart stage (the
        customer has not declared a preference yet).  Rev 3 §E.3b also states:
        "If no complete approved plan exists it returns 0 with a reason, so
        the product is not sellable rather than silently under-deducted."
        A broken plan for either order type means the product cannot safely
        be sold through that channel; a cart item could become that channel.
        Therefore both results are computed and the minimum is returned.  An
        incomplete result has units=0, so it is always the minimum when
        configuration is broken — the product is unsellable.
        configuration_complete=True only when BOTH order types have complete
        plans; if either is broken the result carries complete=False so the
        POS/dashboard can show the configuration warning.

    Parameters
    ----------
    product : menu.Product
        The product instance to check.
    size : str
        One of 'none', 'small', 'medium', 'large', 'hot'.
    order_type : str or None
        'dine_in', 'takeout', 'delivery', or None (most-restrictive check).

    Returns
    -------
    AvailabilityResult
        NamedTuple(units: int, configuration_complete: bool, reason: str).
    """
    # Deferred import — avoids circular import risk (same pattern as
    # resolve_plan); Product is from the menu app.
    from apps.menu.models import Product

    # ── Legacy product — return stock_quantity directly ───────────────────────
    # Rev 3 §C.2: "Returns stock_quantity" for legacy lines.
    if product.inventory_tracking_mode != Product.INVENTORY_TRACKING_INGREDIENT:
        return AvailabilityResult(
            units=int(product.stock_quantity),
            configuration_complete=True,
            reason='',
        )

    # ── Ingredient-tracked product ────────────────────────────────────────────
    # Rev 3 §C.2: "Returns the number of units the current approved plan can
    # still make."
    # Rev 3 §E.3b: "resolves the approved plan and returns the minimum over
    # its components of floor(available / quantity_per_unit)."

    if order_type is not None:
        # Single order_type: resolve directly.
        return _units_for_order_type(product.pk, size, order_type)

    # order_type is None — most restrictive of both order types.
    # Rev 3 §E.3b: "use the most restrictive applicable order type."
    # Both dine_in and takeout are applicable at the cart stage.
    # Rev 3 §E.3b also: "If no complete approved plan exists it returns 0 with
    # a reason, so the product is not sellable rather than silently
    # under-deducted." An incomplete plan for either order type means the
    # product is not safely sellable at the cart stage, so an incomplete
    # result (units=0, complete=False) is always the minimum and the
    # configuration_complete flag propagates to the caller.
    result_dine_in = _units_for_order_type(product.pk, size, 'dine_in')
    result_takeout = _units_for_order_type(product.pk, size, 'takeout')

    # Effective units: treat an incomplete result as 0 for the minimum
    # calculation (it already has units=0, so just compare directly).
    if result_dine_in.units <= result_takeout.units:
        most_restrictive = result_dine_in
    else:
        most_restrictive = result_takeout

    # configuration_complete is True only when BOTH plans are complete.
    both_complete = (
        result_dine_in.configuration_complete
        and result_takeout.configuration_complete
    )
    if both_complete:
        return most_restrictive

    # At least one plan is incomplete — return 0 with complete=False.
    # Use the incomplete result's reason when available; prefer whichever
    # is incomplete (both may be; pick dine_in arbitrarily).
    if not result_dine_in.configuration_complete:
        return AvailabilityResult(
            units=0,
            configuration_complete=False,
            reason=result_dine_in.reason,
        )
    return AvailabilityResult(
        units=0,
        configuration_complete=False,
        reason=result_takeout.reason,
    )


def _units_for_order_type(product_id, size, order_type):
    """
    Resolve the plan for (product_id, size, order_type) and compute available
    units.  Returns AvailabilityResult.  Never raises.

    Internal helper for get_available_units().
    """
    try:
        plan = resolve_plan(product_id, size, order_type)
    except RecipeIncompleteError as exc:
        # Rev 3 §E.3b: "If no complete approved plan exists it returns 0 with
        # a reason, so the product is not sellable rather than silently
        # under-deducted."
        return AvailabilityResult(
            units=0,
            configuration_complete=False,
            reason=str(exc),
        )

    # Rev 3 §E.3b: "minimum over its components of floor(available / qty)"
    if not plan.components:
        # Defensively: an approved recipe with zero items is blocked by the
        # approval service rule, but protect against edge cases.
        return AvailabilityResult(
            units=0,
            configuration_complete=False,
            reason=(
                f'No components in resolved plan for product_id={product_id}, '
                f'size={size!r}, order_type={order_type!r}.'
            ),
        )

    min_units = None
    for comp in plan.components:
        available = comp.inventory_item.available_quantity  # Decimal, always >= 0
        qty_per   = comp.quantity_per_unit                  # Decimal, always > 0

        # floor(available / qty_per_unit) — number of whole product units
        # this component can support.  Using math.floor on Decimal is safe
        # in Python (math.floor converts to int directly).
        component_units = math.floor(available / qty_per)

        if min_units is None or component_units < min_units:
            min_units = component_units

    # min_units is always an int (math.floor returns int for finite inputs).
    return AvailabilityResult(
        units=int(min_units),
        configuration_complete=True,
        reason='',
    )


# ══════════════════════════════════════════════════════════════════════════════
# Phase 4B-5 — Recipe and Packaging Configuration Services
# ══════════════════════════════════════════════════════════════════════════════
#
# Implements the configuration-writing services for Rev 3 §D.4, §D.5, §D.6
# and §H.9 (configuration concurrency protocol).
#
# All services follow the global lock order:
#   Order → Product (ascending) → PackagingProfile (ascending) → InventoryItem (ascending)
#
# Services here handle only the write side.  read_plan() remains read-only.
# ══════════════════════════════════════════════════════════════════════════════


# ── Configuration-writing domain exceptions ───────────────────────────────────

class RecipeConfigError(InventoryServiceError):
    """Raised by recipe configuration service operations."""


class PackagingConfigError(InventoryServiceError):
    """Raised by packaging configuration service operations."""


# ── Role-based approval policy ────────────────────────────────────────────────
#
# Only the Owner (role='admin' or a superuser) may approve or retire a recipe
# or packaging profile.  A Cashier may create and revise them, but every item a
# Cashier saves waits for the Owner's approval (status='pending', shown to
# users as "Needs Approval").  Kitchen Staff may only look.
#
# The checks live here, in the services, so they also cover crafted POSTs that
# call the approval URLs directly, not only the buttons in the templates.

def is_owner(user):
    """True when ``user`` is an Owner (administrator) account."""
    return bool(user is not None and getattr(user, 'is_admin_user', False))


def require_owner(user, error_class=RecipeConfigError,
                  action='approve or retire recipes'):
    """Raise ``error_class`` unless ``user`` is an Owner."""
    if not is_owner(user):
        raise error_class(
            f'Only the Owner can {action}. Your account cannot do this action.'
        )


def auto_approval_note(user):
    """Approval note recorded when the Owner's own save is auto-approved."""
    from django.utils import timezone

    username = getattr(user, 'username', None) or 'owner'
    stamp = timezone.localtime().strftime('%Y-%m-%d %H:%M')
    return f'Auto-approved on save by the Owner account "{username}" at {stamp}.'


# ── Recipe services ───────────────────────────────────────────────────────────

def approve_recipe(recipe_id, approved_by, approval_note):
    """
    Approve a draft Recipe, retiring the previous approved revision if one exists.

    Rev 3 §H.9 lock order: Product → referenced InventoryItems (ascending pk).

    Rev 3 §H.9 explicitly states that Recipe and RecipeItem rows are NOT locked
    by configuration writers.  The Product row is the configuration lock.
    Recipe rows are read without FOR UPDATE; the Product lock serialises all
    concurrent configuration writers for that product, and the partial unique
    index recipe_one_approved_per_product_size is the DB-level backstop.

    Validation (all performed after acquiring the Product lock):
      - Recipe must be a draft (ordinary read — not locked).
      - Recipe must have at least one RecipeItem.
      - All RecipeItems must reference active ingredients.
      - Retire the previous approved revision for the same (product, size) in
        the same transaction.

    Parameters
    ----------
    recipe_id : int
    approved_by : CustomUser
    approval_note : str   Recorded on the recipe row; generated automatically
                          when approving via the one-click workflow.

    Returns
    -------
    Recipe  The newly approved recipe.

    Raises
    ------
    RecipeConfigError
    """
    from apps.inventory.models import Recipe, RecipeItem
    from apps.menu.models import Product
    from django.utils import timezone

    # Accept a blank or missing note gracefully — the caller is responsible for
    # providing a meaningful value (auto_approval_note is used by the view).
    # An empty note is stored as an empty string; the field is blank=True.
    if approval_note is None:
        approval_note = ''

    # Only the Owner may approve.  Enforced here so a crafted request cannot
    # bypass the approval permission by opening the approval URL directly.
    require_owner(approved_by, RecipeConfigError, 'approve recipes')

    with transaction.atomic():
        # Read the Recipe WITHOUT select_for_update — Rev 3 §H.9: Recipe rows
        # are not locked.  The Product lock (acquired next) serialises writers.
        recipe = Recipe.objects.select_related('product').get(pk=recipe_id)

        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                f'Only draft or "Needs Approval" recipes can be approved. '
                f'This recipe has status="{recipe.status}".'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        # This is the configuration lock.  Every other configuration writer for
        # this product must also acquire it first, so no two writers can
        # interleave.  Placement already holds it before resolving the plan.
        product = Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ─────────────────────────────────────────────
        # The initial status check ran before the Product lock was acquired.
        # Under PostgreSQL READ COMMITTED, another transaction may have approved
        # or retired this recipe between that read and the moment we acquired
        # the lock.  Refresh the recipe status from the DB now that the lock
        # serialises all concurrent writers for this product.
        # No select_for_update() on the Recipe row — Rev 3 §H.9 says Recipe
        # rows are not locked; the Product lock is sufficient.
        recipe.refresh_from_db(fields=['status'])
        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                f'Recipe status changed while waiting for the configuration lock: '
                f'expected "draft" or "pending", found "{recipe.status}". '
                'Another request may have already approved or retired this recipe.'
            )
        # ── Collect RecipeItems (ordinary read, no lock) ──────────────────────
        items_qs = list(
            RecipeItem.objects
            .filter(recipe=recipe)
            .select_related('inventory_item')
        )
        if not items_qs:
            raise RecipeConfigError(
                'A recipe must have at least one ingredient line before it can be approved.'
            )

        # ── Level 3: Lock referenced InventoryItems in ascending pk order ─────
        # Rev 3 §H.9: "Verifies items are active ingredients under the lock;
        # a concurrent approval holds the item lock until it commits."
        item_pks = sorted(ri.inventory_item_id for ri in items_qs)
        locked_items = {
            item.pk: item
            for item in InventoryItem.objects
            .select_for_update()
            .filter(pk__in=item_pks)
            .order_by('pk')
        }

        # Validate under lock: every item must be active and of type ingredient.
        for ri in items_qs:
            inv_item = locked_items[ri.inventory_item_id]
            if not inv_item.is_active:
                raise RecipeConfigError(
                    f'Ingredient "{inv_item.name}" is inactive. '
                    'Reactivate it or remove it from the recipe before approving.'
                )
            if inv_item.item_type != InventoryItem.ITEM_TYPE_INGREDIENT:
                raise RecipeConfigError(
                    f'"{inv_item.name}" is a packaging item, not an ingredient. '
                    'Recipe lines must reference ingredients only.'
                )

        # ── Retire the existing approved revision for this (product, size)
        # (ordinary read). The Product lock guarantees no concurrent writer can
        # change this row's status while we hold the Product lock. No FOR UPDATE
        # needed here.
        existing_approved = Recipe.objects.filter(
            product=product,
            size=recipe.size,
            status=Recipe.STATUS_APPROVED,
        ).first()

        retired = None
        if existing_approved and existing_approved.pk != recipe.pk:
            existing_approved.status = Recipe.STATUS_RETIRED
            existing_approved.save(update_fields=['status', 'updated_at'])
            retired = existing_approved

        # ── Approve ───────────────────────────────────────────────────────────
        recipe.status        = Recipe.STATUS_APPROVED
        recipe.approved_by   = approved_by
        recipe.approved_at   = timezone.now()
        recipe.approval_note = approval_note.strip()
        recipe.save(update_fields=['status', 'approved_by', 'approved_at', 'approval_note', 'updated_at'])

        # Audit: record who caused the automatic retirement of the predecessor.
        # Both rows change in the one transaction, so the log is written here,
        # where both revisions are known.
        if retired is not None:
            from apps.audit.services import log_action

            log_action(
                approved_by, 'inventory.recipe_retire', retired,
                detail=(
                    f'Automatically retired revision {retired.revision} when '
                    f'revision {recipe.revision} was approved.'
                ),
            )

    return recipe


def retire_recipe(recipe_id, user=None):
    """
    Retire an approved Recipe.

    Rev 3 §H.9 lock order: Product.
    Rev 3 §H.9 explicitly states that Recipe rows are NOT locked.  The Product
    row is the configuration lock; acquiring it serialises concurrent writers.

    Refuses standalone retirement if the product is in ingredient mode and no
    replacement approved recipe exists for the same (product, size).
    For legacy-mode products, retirement is always safe.

    Returns the retired Recipe.
    """
    from apps.inventory.models import Recipe
    from apps.menu.models import Product

    if user is not None:
        require_owner(user, RecipeConfigError, 'retire recipes')

    with transaction.atomic():
        # Read the Recipe WITHOUT select_for_update — Rev 3 §H.9: Recipe rows
        # are not locked.  The Product lock (acquired next) serialises writers.
        recipe = Recipe.objects.get(pk=recipe_id)

        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError('This recipe is already retired.')
        if recipe.status == Recipe.STATUS_DRAFT:
            raise RecipeConfigError(
                'Draft recipes are not retired — delete them instead.'
            )
        if recipe.status == Recipe.STATUS_PENDING:
            raise RecipeConfigError(
                'A recipe that needs approval is not retired — approve it, '
                'or delete it instead.'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        product = Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ─────────────────────────────────────────────
        # Another transaction may have changed the recipe's status between the
        # initial pre-lock read and the moment this transaction acquired the
        # Product lock.  Refresh from DB now that the lock is held.
        # No select_for_update() on Recipe — Rev 3 §H.9: Recipe rows not locked.
        recipe.refresh_from_db(fields=['status'])
        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError('This recipe is already retired.')
        if recipe.status == Recipe.STATUS_DRAFT:
            raise RecipeConfigError(
                'Draft recipes are not retired — delete them instead.'
            )
        if recipe.status == Recipe.STATUS_PENDING:
            raise RecipeConfigError(
                'A recipe that needs approval is not retired — approve it, '
                'or delete it instead.'
            )
        if recipe.status != Recipe.STATUS_APPROVED:
            raise RecipeConfigError(
                f'Recipe status changed while waiting for the configuration lock: '
                f'found "{recipe.status}". Cannot retire.'
            )

        # Rev 3 §H.9: "Retire recipe | Product | Refused for an ingredient-mode
        # product unless a replacement is approved in the same transaction."
        if product.inventory_tracking_mode == Product.INVENTORY_TRACKING_INGREDIENT:
            replacement = Recipe.objects.filter(
                product=product,
                size=recipe.size,
                status=Recipe.STATUS_APPROVED,
            ).exclude(pk=recipe.pk).exists()
            if not replacement:
                raise RecipeConfigError(
                    'Cannot retire the only approved recipe for an ingredient-tracked product '
                    'without a replacement. Approve a new revision first.'
                )

        recipe.status = Recipe.STATUS_RETIRED
        recipe.save(update_fields=['status', 'updated_at'])

    return recipe


def archive_recipe(recipe_id):
    """
    Archive (retire) an approved Recipe using the existing ``retired`` status.

    Rev 3 §H.9 lock order: Product.  Recipe rows are not locked; the Product
    row is the configuration lock and is re-read/validated after acquisition.

    Archiving is allowed when:
      - the product is in legacy inventory mode;
      - a replacement approved recipe exists for the same (product, size); or
      - the product is inactive (``is_active=False``), so no new orders can
        be placed for it.

    An active ingredient-tracked product can never lose its last approved
    recipe: that would make resolve_plan() fail for future orders.

    The recipe row, its ingredient lines, approval metadata and revision
    number are preserved; ``resolve_plan()`` ignores retired rows.

    Returns the archived Recipe.
    """
    from apps.inventory.models import Recipe
    from apps.menu.models import Product

    with transaction.atomic():
        # Read the Recipe WITHOUT select_for_update — Rev 3 §H.9: Recipe rows
        # are not locked.  The Product lock (acquired next) serialises writers.
        recipe = Recipe.objects.get(pk=recipe_id)

        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError('This recipe is already archived.')
        if recipe.status == Recipe.STATUS_DRAFT:
            raise RecipeConfigError(
                'Draft recipes are not archived — delete them instead.'
            )
        if recipe.status == Recipe.STATUS_PENDING:
            raise RecipeConfigError(
                'A recipe that needs approval is not archived — approve it, '
                'or delete it instead.'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        product = Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ─────────────────────────────────────────────
        # No select_for_update() on Recipe — Rev 3 §H.9: Recipe rows not locked.
        recipe.refresh_from_db(fields=['status'])
        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError('This recipe is already archived.')
        if recipe.status == Recipe.STATUS_DRAFT:
            raise RecipeConfigError(
                'Draft recipes are not archived — delete them instead.'
            )
        if recipe.status == Recipe.STATUS_PENDING:
            raise RecipeConfigError(
                'A recipe that needs approval is not archived — approve it, '
                'or delete it instead.'
            )
        if recipe.status != Recipe.STATUS_APPROVED:
            raise RecipeConfigError(
                f'Recipe status changed while waiting for the configuration lock: '
                f'found "{recipe.status}". Cannot archive.'
            )

        # Rev 3 §H.9: an ingredient-mode product may only lose its approved
        # recipe when a replacement exists (or the product itself is inactive,
        # so no new orders can resolve a plan).
        if product.inventory_tracking_mode == Product.INVENTORY_TRACKING_INGREDIENT:
            replacement = Recipe.objects.filter(
                product=product,
                size=recipe.size,
                status=Recipe.STATUS_APPROVED,
            ).exclude(pk=recipe.pk).exists()
            if not replacement and product.is_active:
                raise RecipeConfigError(
                    'Cannot archive the only approved recipe for an active '
                    'ingredient-tracked product without a replacement. '
                    'Approve a new revision first, or deactivate the product.'
                )

        recipe.status = Recipe.STATUS_RETIRED
        recipe.save(update_fields=['status', 'updated_at'])

    return recipe


def next_recipe_revision(product_id, size):
    """Return the next never-used revision number for one (product, size).

    The maximum is taken across every status, including retired revisions, so
    retiring revision 2 still makes the next revision 3 (never 2).  Callers
    that create rows should hold the Product row lock first; the DB unique
    constraint ``recipe_revision_unique`` is the final backstop.
    """
    from django.db.models import Max

    from apps.inventory.models import Recipe

    latest = (
        Recipe.objects
        .filter(
            product_id=product_id,
            size=size,
        )
        .aggregate(latest=Max('revision'))['latest']
    )
    return (latest or 0) + 1


def create_recipe_revision(recipe_id, user=None, status=None, items=None):
    """
    Create a new draft revision copied from an approved Recipe.

    Rev 3 §H.9 lock order: Product.

    The source recipe is read without a row lock (Recipe rows are not locked
    by configuration writers); the Product lock serialises this copy against
    every other configuration writer for the product.

    Validation (after the Product lock is acquired):
      - The source recipe must still be approved.
      - The next revision is ``max(revision) + 1`` across all statuses
        (draft, approved, retired) for the same (product, size), so a
        revision number is never reused.

    The new draft copies the header and every ingredient line.  Approval
    metadata (``approved_by``, ``approved_at``, ``approval_note``) is left
    empty.  The source approved recipe is not modified.

    Parameters
    ----------
    recipe_id : int
    user : CustomUser, optional
        The acting user.  Accepted for symmetry with the other services; the
        audit entry is written by the calling view.
    status : str, optional
        Status of the copy.  Defaults to ``draft``.  The view passes
        ``pending`` when a Cashier creates the revision, so it waits for the
        Owner's approval.
    items : iterable of (InventoryItem, Decimal), optional
        Ingredient lines for the new revision.  When given, these rows are
        written instead of a copy of the source lines, so the Owner or Cashier
        can change the ingredients while creating the revision.  When omitted
        (the default), every source line is copied unchanged.

    Returns
    -------
    Recipe  The new draft revision.

    Raises
    ------
    RecipeConfigError
    """
    from apps.inventory.models import Recipe, RecipeItem
    from apps.menu.models import Product

    with transaction.atomic():
        recipe = Recipe.objects.get(pk=recipe_id)

        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError(
                'Cannot create a revision from an archived recipe. '
                'Create a new recipe header instead.'
            )
        if recipe.status != Recipe.STATUS_APPROVED:
            raise RecipeConfigError(
                'Only approved recipes can be revised. A draft can be edited '
                'in place before it is approved.'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ────────────────────────────────────────────
        recipe.refresh_from_db(fields=['status', 'size', 'revision'])
        if recipe.status != Recipe.STATUS_APPROVED:
            raise RecipeConfigError(
                'Recipe status changed while waiting for the configuration lock: '
                f'found "{recipe.status}". Cannot create a revision.'
            )

        # Beverage size guard: a revision repeats the source (product, size),
        # so the size must still be one the product sells and prices. This
        # stops a revision when the size was unpriced (or disabled) after the
        # approved revision was made. Food products are unaffected.
        from .recipe_sizes import recipe_size_error

        size_error = recipe_size_error(recipe.product, recipe.size)
        if size_error:
            raise RecipeConfigError(
                f'This recipe cannot be revised. {size_error}'
            )

        # Max across every status (including retired) and under the Product
        # lock, so concurrent revision requests cannot pick the same number.
        revision = next_recipe_revision(recipe.product_id, recipe.size)

        draft = Recipe.objects.create(
            product_id=recipe.product_id,
            size=recipe.size,
            status=status or Recipe.STATUS_DRAFT,
            revision=revision,
        )

        if items is not None:
            # Edited rows supplied by the caller: write them as given.  No
            # inventory stock is touched here — a recipe line is configuration.
            RecipeItem.objects.bulk_create([
                RecipeItem(
                    recipe=draft,
                    inventory_item=inv_item,
                    quantity=quantity,
                )
                for inv_item, quantity in items
            ])
            return draft

        source_items = list(
            RecipeItem.objects
            .filter(recipe=recipe)
            .values_list('inventory_item_id', 'quantity')
        )
        if source_items:
            RecipeItem.objects.bulk_create([
                RecipeItem(recipe=draft, inventory_item_id=item_id, quantity=quantity)
                for item_id, quantity in source_items
            ])

    return draft


def delete_draft_recipe(recipe_id):
    """
    Safely delete a draft Recipe and its ingredient lines.

    Rev 3 §H.9 lock order: Product.

    Only drafts may be deleted.  Approved and retired recipes are historical
    configuration and are never removed.  Drafts are never selected by
    ``resolve_plan()``, so they cannot be referenced by order reservations;
    the explicit reservation check below is defence in depth and also keeps
    the operation safe if that invariant ever changes.

    Returns a dict describing the deleted recipe, captured before deletion so
    the caller can write an audit entry referencing the now-missing row.

    Raises
    ------
    RecipeConfigError
    """
    from django.db.models.deletion import ProtectedError

    from apps.inventory.models import Recipe
    from apps.menu.models import Product

    with transaction.atomic():
        recipe = Recipe.objects.select_related('product').get(pk=recipe_id)

        if recipe.status == Recipe.STATUS_APPROVED:
            raise RecipeConfigError(
                'Approved recipes cannot be deleted. Archive it instead.'
            )
        if recipe.status == Recipe.STATUS_RETIRED:
            raise RecipeConfigError(
                'Archived recipes cannot be deleted — they are retained as history.'
            )
        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                'Only draft or "Needs Approval" recipes can be deleted '
                f'(found "{recipe.status}").'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ────────────────────────────────────────────
        recipe.refresh_from_db(fields=['status'])
        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                'Recipe status changed while waiting for the configuration lock: '
                f'found "{recipe.status}". Only drafts and recipes that need '
                'approval can be deleted.'
            )

        # ── Dependency check: historical order reservations ──────────────────
        from apps.orders.models import OrderIngredientReservationItem

        if OrderIngredientReservationItem.objects.filter(source_recipe_id=recipe.pk).exists():
            raise RecipeConfigError(
                'This recipe is referenced by historical order reservations and '
                'cannot be deleted. Archive it instead.'
            )

        info = {
            'pk':             recipe.pk,
            'product_name':   recipe.product.name,
            'size':           recipe.size,
            'size_display':   recipe.get_size_display(),
            'revision':       recipe.revision,
            'repr':           str(recipe),
        }

        try:
            recipe.delete()
        except ProtectedError:
            raise RecipeConfigError(
                'This recipe is referenced by other records and cannot be deleted.'
            )

    return info


def update_recipe_item(recipe_id, item_id, inventory_item, quantity):
    """
    Update one ingredient line on a draft Recipe.

    Rev 3 §H.9 lock order: Product → InventoryItem.

    The Product lock serialises this write against approval and against order
    placement.  The replacement ingredient must be an active ingredient-type
    item, the quantity must be positive, and the line must belong to the given
    recipe.  Approved and retired recipes are immutable.

    Returns the updated RecipeItem.

    Raises
    ------
    RecipeConfigError
    """
    from apps.inventory.models import InventoryItem, Recipe, RecipeItem
    from apps.menu.models import Product

    quantity = quantity if quantity is not None else 0
    if quantity <= 0:
        raise RecipeConfigError('Quantity must be greater than zero.')

    with transaction.atomic():
        recipe = Recipe.objects.get(pk=recipe_id)
        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                'Ingredient lines can only be edited on a draft recipe or on a '
                'recipe that needs approval.'
            )

        # ── Level 2: Lock the Product row (Rev 3 §H.9) ───────────────────────
        Product.objects.select_for_update().get(pk=recipe.product_id)

        # ── Post-lock TOCTOU guard ────────────────────────────────────────────
        recipe.refresh_from_db(fields=['status'])
        if recipe.status not in (Recipe.STATUS_DRAFT, Recipe.STATUS_PENDING):
            raise RecipeConfigError(
                'Recipe status changed while waiting for the configuration lock: '
                f'found "{recipe.status}". Ingredient lines are immutable once approved.'
            )

        ri = RecipeItem.objects.get(pk=item_id, recipe=recipe)

        # ── Level 3: Lock the replacement InventoryItem ──────────────────────
        locked_item = (
            InventoryItem.objects
            .select_for_update()
            .get(pk=inventory_item.pk)
        )
        if not locked_item.is_active:
            raise RecipeConfigError(
                f'Ingredient "{locked_item.name}" is inactive and cannot be added to a recipe.'
            )
        if locked_item.item_type != InventoryItem.ITEM_TYPE_INGREDIENT:
            raise RecipeConfigError(
                f'"{locked_item.name}" is a packaging item, not an ingredient.'
            )

        if (
            RecipeItem.objects
            .filter(recipe=recipe, inventory_item=locked_item)
            .exclude(pk=ri.pk)
            .exists()
        ):
            raise RecipeConfigError(
                f'"{locked_item.name}" already has a line in this recipe. '
                'Edit the existing line instead.'
            )

        ri.inventory_item = locked_item
        ri.quantity = quantity
        ri.save(update_fields=['inventory_item', 'quantity'])

    return ri


# ── Packaging profile services ────────────────────────────────────────────────

def approve_packaging_profile(profile_id, approved_by, approval_note=''):
    """
    Approve a PackagingProfile that needs approval.

    Rev 3 §H.9: lock PackagingProfile.

    Concurrent-approval serialisation:
      Each profile has its own PK, so locking one profile row does not block
      a concurrent transaction that is approving a *different* profile row
      with the same name (a different revision).  To serialise concurrent
      approvals of same-name revisions without introducing deadlocks, this
      service:

        1. Reads the target profile's name without a lock.
        2. Within the transaction, locks ALL profiles sharing that name
           (case-insensitive) in a single, ascending-PK-ordered query.
           Both concurrent transactions will contend on the same lowest-PK
           row in the set, so one blocks and the other proceeds first.
        3. Re-validates the target profile's status from the locked result.
           If the target is absent (its name was changed between steps 1 and
           2), raises a retryable PackagingConfigError.  The caller must
           retry the call in a fresh transaction — by that time the new name
           will be returned in step 1 and the correct lock set acquired.
           No additional profile locks are acquired in this error path.
        4. Checks that no sibling revision is already approved.
        5. Wraps the final save in a savepoint so that a concurrent commit
           that slips past the sibling check (an extremely narrow window)
           is caught as an IntegrityError and translated to PackagingConfigError.

    Lock order: PackagingProfile rows (ascending pk) → InventoryItems (ascending pk).
    No Product lock: approving a profile changes no resolution until rules are
    repointed.

    Validation:
      - Profile must be pending ("Needs Approval").
      - Profile must have at least one PackagingProfileItem.
      - All items must be active packaging items.

    Retirement of the previous revision:
      The previously approved revision of the same name is retired in this
      same transaction.  Every packaging rule that used it is first moved to
      this revision.  A rule keeps its product, size and order type, and a
      No Packaging rule (profile is NULL) is never touched.

      If any step fails, the transaction rolls back: the rules still point at
      the old revision and the old revision stays approved.  One exception
      keeps the old behaviour: when the new revision has no items or an
      inactive item, the approval fails before any rule is changed.

    Returns the approved profile.
    """
    from apps.inventory.models import PackagingProfile, PackagingProfileItem
    from django.db import IntegrityError as _IntegrityError
    from django.utils import timezone

    # The one-click approval workflow does not require a note. Accept a blank
    # or missing note gracefully and store an empty string, matching Recipe.
    if approval_note is None:
        approval_note = ''

    # Only the Owner may approve.  Enforced here as well as in the view so a
    # crafted request cannot approve by opening the URL directly.
    require_owner(approved_by, PackagingConfigError,
                  'approve packaging profiles')

    with transaction.atomic():
        # ── Step 1: read the profile name without a lock ──────────────────────
        # A plain read is safe here because we re-validate the profile's status
        # under the ordered lock in step 3.  If the profile's name is changed
        # concurrently between this read and the ordered lock query, the target
        # will be absent from the locked set; step 3 raises a retryable error
        # rather than acquiring any additional locks out of order.
        try:
            profile_name = (
                PackagingProfile.objects
                .values_list('name', flat=True)
                .get(pk=profile_id)
            )
        except PackagingProfile.DoesNotExist:
            raise PackagingConfigError(f'Packaging profile {profile_id} not found.')

        # ── Step 2: lock all same-name profiles in ascending pk order ─────────
        # Both concurrent transactions for the same name will contend on the
        # lowest-pk row in the result, serialising their execution.
        # filter uses iexact to match the pp_one_approved_per_name constraint's
        # case-insensitive uniqueness scope.
        same_name_locked = list(
            PackagingProfile.objects
            .filter(name__iexact=profile_name)
            .select_for_update()
            .order_by('pk')
        )

        # ── Step 3: find the target profile in the locked set ─────────────────
        # If the target is absent, the profile's name changed between step 1
        # and the ordered lock query — a concurrent rename overtook this
        # approval attempt.  We MUST NOT acquire an additional lock outside
        # the ordered set: doing so could invert the lock order and create a
        # deadlock with another transaction that already holds a lock from the
        # new name set.
        #
        # Safe resolution: abort this attempt with a retryable error.  The
        # caller can retry approve_packaging_profile() immediately; the second
        # call will read the profile's new name in step 1 and lock the correct
        # same-name set in step 2.
        #
        # A bounded retry inside this function is not safe while locks from
        # step 2 are still held by the current transaction.  Releasing those
        # locks requires the enclosing transaction.atomic() to commit or
        # roll back, which cannot happen in the middle of this function body.
        # The caller's retry starts a fresh transaction and acquires the right
        # locks from scratch.
        profile = next(
            (p for p in same_name_locked if p.pk == profile_id), None
        )
        if profile is None:
            raise PackagingConfigError(
                f'Packaging profile {profile_id} was not found under the '
                'expected name lock. Its name may have been changed concurrently. '
                'Please retry the approval.'
            )

        # ── Step 4: validate status under lock ────────────────────────────────
        if profile.status != PackagingProfile.STATUS_PENDING:
            raise PackagingConfigError(
                f'Only profiles that need approval can be approved. '
                f'This profile has status="{profile.status}".'
            )

        # ── Step 6: validate items ────────────────────────────────────────────
        items_qs = list(
            PackagingProfileItem.objects
            .filter(profile=profile)
            .select_related('inventory_item')
        )
        if not items_qs:
            raise PackagingConfigError(
                'A packaging profile must have at least one item line before it can be approved.'
            )

        # Lock the referenced InventoryItems in ascending pk order.
        item_pks = sorted(ppi.inventory_item_id for ppi in items_qs)
        locked_items = {
            item.pk: item
            for item in InventoryItem.objects.select_for_update()
            .filter(pk__in=item_pks).order_by('pk')
        }

        for ppi in items_qs:
            inv_item = locked_items[ppi.inventory_item_id]
            if not inv_item.is_active:
                raise PackagingConfigError(
                    f'Packaging item "{inv_item.name}" is inactive. '
                    'Reactivate it or remove it before approving the profile.'
                )
            if inv_item.item_type != InventoryItem.ITEM_TYPE_PACKAGING:
                raise PackagingConfigError(
                    f'"{inv_item.name}" is an ingredient, not a packaging item. '
                    'Packaging profile lines must reference packaging items only.'
                )

        # ── Step 7: repoint the rules, then retire the old revision ───────────
        # Every packaging rule that used the previous approved revision is moved
        # to this revision.  Each rule keeps its product, size and order type;
        # a rule with no_packaging=True has profile=NULL, so it is never
        # selected and stays exactly as it is.
        #
        # All of this happens in this one transaction together with the
        # approval below.  If any step fails, the rules still point at the old
        # revision and the old revision stays approved.
        #
        # The old revision is retired before the new one is approved because
        # the pp_one_approved_per_name constraint allows only one approved
        # revision per name.
        from apps.inventory.models import ProductPackagingRule

        already_approved = next(
            (p for p in same_name_locked
             if p.pk != profile_id
             and p.status == PackagingProfile.STATUS_APPROVED),
            None,
        )
        retired = None
        repointed_rules = []
        if already_approved is not None:
            rules = list(
                ProductPackagingRule.objects
                .select_for_update()
                .filter(profile=already_approved)
                .order_by('pk')
            )
            repointed_at = timezone.now()
            for rule in rules:
                rule.profile = profile          # product/size/order_type unchanged
                rule.updated_by = approved_by
                rule.updated_at = repointed_at
                rule.save(update_fields=['profile', 'updated_by', 'updated_at'])
                repointed_rules.append(rule)

            already_approved.status = PackagingProfile.STATUS_RETIRED
            already_approved.save(update_fields=['status', 'updated_at'])
            retired = already_approved

        # ── Step 8: approve with savepoint backstop ───────────────────────────
        # The savepoint catches the narrow window where two transactions both
        # pass the sibling check and attempt to commit approved status for the
        # same name.  The pp_one_approved_per_name constraint fires for the
        # second committer; the savepoint rolls back that INSERT/UPDATE only,
        # leaving the outer transaction intact so we can raise cleanly.
        profile.status       = PackagingProfile.STATUS_APPROVED
        profile.approved_by  = approved_by
        profile.approved_at  = timezone.now()
        profile.approval_note = approval_note.strip()
        try:
            with transaction.atomic(savepoint=True):
                profile.save(update_fields=[
                    'status', 'approved_by', 'approved_at', 'approval_note', 'updated_at',
                ])
        except _IntegrityError as exc:
            # Translate only the expected constraint violation.  Any other
            # IntegrityError (e.g. a NOT NULL violation) is re-raised so it
            # surfaces as the real error rather than a misleading PackagingConfigError.
            if 'pp_one_approved_per_name' in str(exc):
                raise PackagingConfigError(
                    f'An approved packaging profile named "{profile.name}" '
                    'already exists. '
                    '(Concurrent approval committed while this transaction was running.)'
                ) from exc
            raise

        # Audit: record who caused the automatic repointing and retirement.
        if retired is not None or repointed_rules:
            from apps.audit.services import log_action

            for rule in repointed_rules:
                log_action(
                    approved_by, 'inventory.packaging_rule_repoint', rule,
                    detail=(
                        f'Moved to revision {profile.revision} of '
                        f'"{profile.name}" when that revision was approved. '
                        f'Kept product "{rule.product.name}", size '
                        f'{rule.get_size_display()}, order type '
                        f'{rule.get_order_type_display()}.'
                    ),
                )
            if retired is not None:
                log_action(
                    approved_by, 'inventory.packaging_profile_retire', retired,
                    detail=(
                        f'Automatically retired revision {retired.revision} when '
                        f'revision {profile.revision} was approved.'
                    ),
                )

    return profile


def retire_packaging_profile(profile_id, user=None):
    """
    Retire an approved PackagingProfile.

    Rev 3 §H.9: lock PackagingProfile.  Refused while any ProductPackagingRule
    references it (counted under the lock).

    ``user``, when given, must be an Owner: a Cashier may not retire.

    Returns the retired profile.
    """
    from apps.inventory.models import PackagingProfile, ProductPackagingRule

    if user is not None:
        require_owner(user, PackagingConfigError, 'retire packaging profiles')

    with transaction.atomic():
        profile = PackagingProfile.objects.select_for_update().get(pk=profile_id)

        if profile.status == PackagingProfile.STATUS_RETIRED:
            raise PackagingConfigError('This profile is already retired.')
        if profile.status == PackagingProfile.STATUS_PENDING:
            raise PackagingConfigError(
                'A profile that needs approval is not retired — approve it '
                'instead.'
            )

        # Check under the lock that no rule still references this profile.
        rule_count = ProductPackagingRule.objects.filter(profile=profile).count()
        if rule_count:
            raise PackagingConfigError(
                f'Cannot retire this profile: {rule_count} product packaging '
                f'rule(s) still reference it. Repoint those rules first.'
            )

        profile.status = PackagingProfile.STATUS_RETIRED
        profile.save(update_fields=['status', 'updated_at'])

    return profile


def next_packaging_profile_revision(name, exclude_pk=None):
    """Return the next never-used revision number for a profile name.

    The maximum is taken across every status, including retired revisions, so
    retiring revision 2 still makes the next revision 3 (never 2). The name
    match is case-insensitive, matching the rest of the packaging profile
    code. Callers that create rows should hold the profile rows for this name
    locked; the DB unique constraint ``pp_revision_unique`` is the final
    backstop.
    """
    from django.db.models import Max

    from apps.inventory.models import PackagingProfile

    cleaned = (name or '').strip()
    qs = PackagingProfile.objects.filter(name__iexact=cleaned)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    latest = qs.aggregate(latest=Max('revision'))['latest']
    return (latest or 0) + 1


def create_packaging_profile_revision(profile_id, user=None, status=None,
                                      items=None):
    """
    Create a new revision copied from an approved PackagingProfile.

    Rev 3 §H.9: lock PackagingProfile rows sharing the same name (ascending
    pk).  This matches the lock set used by approve_packaging_profile(), so a
    revision copy cannot race with an approval and reuse a revision number.

    Validation (after the lock is acquired):
      - The source profile must still be approved.
      - The next revision is ``max(revision) + 1`` across all statuses
        (pending, approved, retired) for the same name, so a revision number is
        never reused.

    The new revision copies the header and every packaging item line.  Approval
    metadata is left empty.  The source approved profile is not modified and
    stays live until the new revision is approved.

    ``items`` (iterable of (InventoryItem, Decimal), optional): when given,
    these packaging lines are written instead of a copy of the source lines,
    so the user can edit the rows in the revision form before submitting.
    When omitted, every source line is copied unchanged.

    Returns the new PackagingProfile revision.

    Raises
    ------
    PackagingConfigError
    """
    from django.db.models import Max

    from apps.inventory.models import PackagingProfile, PackagingProfileItem

    with transaction.atomic():
        profile = PackagingProfile.objects.get(pk=profile_id)

        if profile.status == PackagingProfile.STATUS_RETIRED:
            raise PackagingConfigError(
                'Cannot create a revision from a retired profile. '
                'Create a new profile header instead.'
            )
        if profile.status != PackagingProfile.STATUS_APPROVED:
            raise PackagingConfigError(
                'Only approved packaging profiles can be revised. A profile '
                'that needs approval can be edited in place before it is approved.'
            )

        # ── Lock every revision sharing this name (ascending pk) ─────────────
        locked = list(
            PackagingProfile.objects
            .select_for_update()
            .filter(name__iexact=profile.name)
            .order_by('pk')
        )
        target = next((p for p in locked if p.pk == profile.pk), None)
        if target is None:
            raise PackagingConfigError(
                'The profile name changed while waiting for the configuration '
                'lock. Please try again.'
            )
        if target.status != PackagingProfile.STATUS_APPROVED:
            raise PackagingConfigError(
                'Profile status changed while waiting for the configuration '
                f'lock: found "{target.status}". Cannot create a revision.'
            )

        latest_revision = (
            PackagingProfile.objects
            .filter(name__iexact=target.name)
            .aggregate(latest=Max('revision'))['latest']
        ) or 0

        draft = PackagingProfile.objects.create(
            name=target.name,
            status=status or PackagingProfile.STATUS_PENDING,
            revision=latest_revision + 1,
        )

        if items is not None:
            # Edited rows supplied by the caller: write them as given. No
            # inventory stock is touched here — a packaging line is
            # configuration.
            PackagingProfileItem.objects.bulk_create([
                PackagingProfileItem(profile=draft, inventory_item=inv_item,
                                     quantity=quantity)
                for inv_item, quantity in items
            ])
            return draft

        source_items = list(
            PackagingProfileItem.objects
            .filter(profile=target)
            .values_list('inventory_item_id', 'quantity')
        )
        if source_items:
            PackagingProfileItem.objects.bulk_create([
                PackagingProfileItem(profile=draft, inventory_item_id=item_id,
                                     quantity=quantity)
                for item_id, quantity in source_items
            ])

    return draft


def save_packaging_rule(product_id, size, order_type,
                        profile_id=None, no_packaging=False,
                        confirmed_by=None, existing_rule_id=None):
    """
    Create or update a ProductPackagingRule.

    Rev 3 §H.9: lock Product → lock target PackagingProfile (ascending).
    Re-reads the profile's status under its lock; rejects a non-approved profile.

    Parameters
    ----------
    product_id : int
    size : str
    order_type : str   'dine_in' or 'takeout'
    profile_id : int or None   None when no_packaging=True
    no_packaging : bool
    confirmed_by : CustomUser
    existing_rule_id : int or None   If updating an existing rule.

    Returns
    -------
    ProductPackagingRule

    Raises
    ------
    PackagingConfigError
    """
    from apps.inventory.models import PackagingProfile, ProductPackagingRule
    from apps.menu.models import Product
    from django.utils import timezone

    # Validate the XOR invariant before touching the DB.
    if no_packaging and profile_id is not None:
        raise PackagingConfigError(
            'A packaging rule cannot have both a profile and no_packaging=True.'
        )
    if not no_packaging and profile_id is None:
        raise PackagingConfigError(
            'A packaging rule must either reference an approved profile or '
            'explicitly declare no_packaging=True.'
        )

    with transaction.atomic():
        # Lock Product (level 2).
        product = Product.objects.select_for_update().get(pk=product_id)

        # Lock PackagingProfile (level 3 in the config sub-hierarchy).
        profile = None
        if profile_id is not None:
            profile = PackagingProfile.objects.select_for_update().get(pk=profile_id)
            if profile.status != PackagingProfile.STATUS_APPROVED:
                raise PackagingConfigError(
                    f'The packaging profile "{profile.name}" is not approved '
                    f'(status="{profile.status}"). Only approved profiles may be '
                    'referenced by a packaging rule.'
                )

        now = timezone.now()
        if existing_rule_id is not None:
            rule = ProductPackagingRule.objects.select_for_update().get(
                pk=existing_rule_id, product=product,
            )
            rule.size         = size
            rule.order_type   = order_type
            rule.profile      = profile
            rule.no_packaging = no_packaging
            rule.updated_by   = confirmed_by
            rule.updated_at   = now
            rule.save(update_fields=[
                'size', 'order_type', 'profile', 'no_packaging',
                'updated_by', 'updated_at',
            ])
        else:
            # ── TOCTOU guard (create path only) ───────────────────────────────
            # The Product lock ensures no concurrent writer has committed a rule
            # for this combination since we acquired the lock.  A plain check
            # here is sufficient because the Product lock serialises all
            # create() calls for this product.
            if ProductPackagingRule.objects.filter(
                product=product, size=size, order_type=order_type,
            ).exists():
                raise PackagingConfigError(
                    f'A packaging rule for {product.name!r} '
                    f'size={size!r} order_type={order_type!r} already exists.'
                )
            # Savepoint backstop: the TOCTOU check above handles the common case.
            # The savepoint catches the extremely narrow window between the check
            # and the INSERT where a concurrent transaction could commit first
            # (both passed the check under the same Product lock, which cannot
            # happen in practice because the Product lock serialises writers —
            # but the savepoint protects against any future code path that
            # bypasses the lock).
            from django.db import IntegrityError as _IntegrityError
            try:
                with transaction.atomic(savepoint=True):
                    rule = ProductPackagingRule.objects.create(
                        product=product,
                        size=size,
                        order_type=order_type,
                        profile=profile,
                        no_packaging=no_packaging,
                        confirmed_by=confirmed_by,
                        confirmed_at=now,
                        updated_by=confirmed_by,
                        updated_at=now,
                    )
            except _IntegrityError as exc:
                # Translate the expected unique-combination constraint only.
                if 'ppr_unique_combination' in str(exc):
                    raise PackagingConfigError(
                        f'A packaging rule for {product.name!r} '
                        f'size={size!r} order_type={order_type!r} already exists.'
                    ) from exc
                raise

    return rule


# ── Packaging rule approval workflow ─────────────────────────────────────────
#
# A Cashier's Packaging Rule change never writes ProductPackagingRule.  It is
# stored as a pending PackagingRuleSubmission, which resolve_plan() never
# reads.  Only the Owner/Admin can approve a submission, and the approval is
# the single point that writes the active rule.

def _validate_packaging_rule_outcome(profile_id, no_packaging):
    """Check the profile / no_packaging XOR before touching the DB."""
    if no_packaging and profile_id is not None:
        raise PackagingConfigError(
            'A packaging rule cannot have both a profile and no_packaging=True.'
        )
    if not no_packaging and profile_id is None:
        raise PackagingConfigError(
            'A packaging rule must either reference an approved profile or '
            'explicitly declare no_packaging=True.'
        )


def submit_packaging_rule(product_id, size, order_type,
                          profile_id=None, no_packaging=False,
                          submitted_by=None, existing_rule_id=None):
    """Store a Cashier's proposed packaging rule as a pending submission.

    Rev 3 §H.9 lock order: Product → target PackagingProfile (ascending pk).
    The profile is re-read under its lock and must be approved.

    Nothing is written to ProductPackagingRule: an existing rule passed as
    ``existing_rule_id`` stays exactly as it is until the Owner approves.

    A second pending submission for the same (product, size, order_type), or
    a second pending submission for the same existing rule, is refused.  The
    partial unique constraints pprs_one_pending_combination and
    pprs_one_pending_per_rule are the DB backstop.

    A new proposal is also refused when an active rule already covers every
    valid size and order type of the product: such a product has nothing left
    to configure.  A proposal that changes an existing rule
    (``existing_rule_id``) is never refused for that reason.

    Returns the new PackagingRuleSubmission (status 'pending').

    Raises
    ------
    PackagingConfigError
    """
    from apps.inventory.models import (
        PackagingProfile,
        PackagingRuleSubmission,
        ProductPackagingRule,
    )
    from apps.menu.models import Product
    from django.db import IntegrityError as _IntegrityError

    _validate_packaging_rule_outcome(profile_id, no_packaging)

    with transaction.atomic():
        # ── Level 2: lock the Product row (configuration lock) ────────────────
        product = Product.objects.select_for_update().get(pk=product_id)

        # ── Level 3: lock the proposed PackagingProfile and revalidate ────────
        profile = None
        if profile_id is not None:
            profile = PackagingProfile.objects.select_for_update().get(pk=profile_id)
            if profile.status != PackagingProfile.STATUS_APPROVED:
                raise PackagingConfigError(
                    f'The packaging profile "{profile.name}" is not approved '
                    f'(status="{profile.status}"). Only approved profiles may be '
                    'proposed in a packaging rule.'
                )

        target = None
        if existing_rule_id is not None:
            target = ProductPackagingRule.objects.select_for_update().get(
                pk=existing_rule_id,
            )
            if target.product_id != product.pk:
                raise PackagingConfigError(
                    'The packaging rule being changed does not belong to the '
                    'selected product.'
                )

        # ── Refuse a new proposal for a fully configured product ──────────────
        # When an active rule already covers every valid size and order type,
        # the product has nothing left to configure.  A hand-crafted request
        # must not slip past the disabled dropdown entry.  The rule being
        # changed is the exception: editing it must keep working.
        if target is None:
            from .packaging_configuration import missing_packaging_combinations

            if not missing_packaging_combinations(product):
                raise PackagingConfigError(
                    f'{product.name!r} already has an active packaging rule '
                    'for every size and order type. No new rule can be added; '
                    'edit an existing rule instead.'
                )

        # ── Refuse a proposal that duplicates an active rule ──────────────────
        # A proposal for a combination that is already covered could never be
        # approved (ppr_unique_combination), so it is refused here with a
        # message that points at the Edit flow.  The rule being changed is
        # excluded: its proposal may move the rule to another combination.
        conflicting_rules = ProductPackagingRule.objects.filter(
            product=product, size=size, order_type=order_type,
        )
        if target is not None:
            conflicting_rules = conflicting_rules.exclude(pk=target.pk)
        if conflicting_rules.exists():
            raise PackagingConfigError(
                f'An active packaging rule already covers {product.name!r} '
                f'size={size!r} order_type={order_type!r}. '
                'Edit that rule instead of creating a new one.'
            )

        # ── Refuse conflicting pending proposals ──────────────────────────────
        if PackagingRuleSubmission.objects.filter(
            product=product, size=size, order_type=order_type,
            status=PackagingRuleSubmission.STATUS_PENDING,
        ).exists():
            raise PackagingConfigError(
                f'A pending proposal for {product.name!r} size={size!r} '
                f'order_type={order_type!r} already exists. '
                'Wait for the Owner to review it first.'
            )
        if target is not None and PackagingRuleSubmission.objects.filter(
            target_rule=target,
            status=PackagingRuleSubmission.STATUS_PENDING,
        ).exists():
            raise PackagingConfigError(
                f'A pending proposal for this packaging rule already exists. '
                'Wait for the Owner to review it first.'
            )

        try:
            with transaction.atomic(savepoint=True):
                submission = PackagingRuleSubmission.objects.create(
                    product=product,
                    size=size,
                    order_type=order_type,
                    profile=profile,
                    no_packaging=no_packaging,
                    target_rule=target,
                    status=PackagingRuleSubmission.STATUS_PENDING,
                    submitted_by=submitted_by,
                )
        except _IntegrityError as exc:
            if ('pprs_one_pending_combination' in str(exc)
                    or 'pprs_one_pending_per_rule' in str(exc)):
                raise PackagingConfigError(
                    'A pending proposal for this packaging rule already exists. '
                    'Wait for the Owner to review it first.'
                ) from exc
            raise

    return submission


def edit_packaging_rule_submission(submission_id, edited_by, profile_id=None,
                                   no_packaging=False):
    """Edit a Cashier's own pending PackagingRuleSubmission.

    Only the Cashier who submitted the proposal may call this, and only while
    the proposal is still pending.  The Product row is locked first (the same
    configuration lock order as ``approve_packaging_rule_submission``), then
    the submission is locked and its ownership and status are rechecked before
    the write.  This prevents a stale Cashier save from overwriting a proposal
    that an Owner/Admin has just approved or rejected.

    Only the proposed Packaging Profile and No Packaging Required values are
    updated.  Product, size, order type, status, submission metadata, reviewer
    metadata and final_* fields stay unchanged, and no ProductPackagingRule is
    created or modified.

    Returns the updated PackagingRuleSubmission.

    Raises
    ------
    PackagingConfigError
    """
    from apps.inventory.models import (
        PackagingProfile,
        PackagingRuleSubmission,
    )
    from apps.menu.models import Product

    if not getattr(edited_by, 'is_cashier', False):
        raise PackagingConfigError(
            'Only a Cashier can edit a pending packaging rule proposal.'
        )

    _validate_packaging_rule_outcome(profile_id, no_packaging)

    with transaction.atomic():
        product_id = (
            PackagingRuleSubmission.objects
            .filter(pk=submission_id)
            .values_list('product_id', flat=True)
            .first()
        )
        if product_id is None:
            raise PackagingConfigError(
                'This packaging rule proposal no longer exists.'
            )

        # ── Level 2: lock the Product row (configuration lock) ────────────────
        # The Owner/Admin approval service takes this lock first too, so the
        # two operations are serialized even when they target the same proposal.
        Product.objects.select_for_update().get(pk=product_id)

        # ── Lock the proposal and recheck ownership and pending status ────────
        submission = PackagingRuleSubmission.objects.select_for_update().get(
            pk=submission_id,
        )
        if submission.submitted_by_id != edited_by.pk:
            raise PackagingConfigError(
                'You can only edit packaging rule proposals you submitted.'
            )
        if submission.status != PackagingRuleSubmission.STATUS_PENDING:
            raise PackagingConfigError(
                'Only a "Needs Approval" proposal can be edited. '
                f'This proposal has status="{submission.status}".'
            )

        # ── Level 3: lock and revalidate the proposed PackagingProfile ────────
        profile = None
        if profile_id is not None:
            try:
                profile = PackagingProfile.objects.select_for_update().get(
                    pk=profile_id,
                )
            except PackagingProfile.DoesNotExist:
                raise PackagingConfigError(
                    'The selected packaging profile does not exist.'
                )
            if profile.status != PackagingProfile.STATUS_APPROVED:
                raise PackagingConfigError(
                    f'The packaging profile "{profile.name}" is not approved '
                    f'(status="{profile.status}"). Only approved profiles may be '
                    'proposed in a packaging rule.'
                )

        previous_profile = submission.profile
        previous_no_packaging = submission.no_packaging

        # Only the two proposed outcome fields change.  The identity fields,
        # status, submitted_* metadata, reviewer metadata and final_* values
        # are intentionally left untouched.
        submission.profile = profile
        submission.no_packaging = bool(no_packaging)
        submission.save(update_fields=['profile', 'no_packaging', 'updated_at'])

        from apps.audit.services import log_action

        def _profile_label(item):
            return (
                f'"{item.name}" (rev {item.revision})'
                if item is not None else 'none'
            )

        log_action(
            edited_by,
            'inventory.packaging_rule_submission_edit',
            submission,
            detail=(
                f'Cashier edited pending proposal at '
                f'{submission.updated_at:%Y-%m-%d %H:%M} '
                f'(product={submission.product_id}, size={submission.size}, '
                f'order_type={submission.order_type}). '
                f'Previous: profile={_profile_label(previous_profile)}, '
                f'no_packaging={previous_no_packaging}. '
                f'Latest: profile={_profile_label(profile)}, '
                f'no_packaging={submission.no_packaging}.'
            ),
        )

    return submission


def approve_packaging_rule_submission(submission_id, approved_by,
                                      review_note='', final=None):
    """Approve a pending PackagingRuleSubmission and apply it atomically.

    Rev 3 §H.9 lock order: Product → PackagingProfile → ProductPackagingRule.

    ``final`` (optional dict) lets the Owner correct the proposal while
    approving ("Edit & Approve").  Keys: ``product_id``, ``size``,
    ``order_type``, ``profile_id``, ``no_packaging``.  Missing keys keep the
    Cashier's proposed value.  The proposed fields on the submission are never
    changed, so the original request stays available for audit; the values
    actually written are stored in the submission's ``final_*`` fields.

    Within one transaction:
      - re-read the submission after the Product lock and refuse it unless it
        is still pending (two approvals cannot both apply);
      - revalidate the selected PackagingProfile under its lock (only an
        approved profile may be referenced);
      - for a new rule, create the ProductPackagingRule;
      - for an edit, update the existing ProductPackagingRule (or refuse it
        if that rule no longer exists);
      - mark the submission approved with reviewer metadata and the final
        values.

    Only approved profiles can be referenced, and ppr_unique_combination stays
    effective: a proposal that would collide with another active rule is
    refused before any write.

    Returns the approved PackagingRuleSubmission.

    Raises
    ------
    PackagingConfigError
    """
    from apps.inventory.models import (
        PackagingProfile,
        PackagingRuleSubmission,
        ProductPackagingRule,
    )
    from apps.menu.models import Product
    from django.db import IntegrityError as _IntegrityError
    from django.utils import timezone

    require_owner(approved_by, PackagingConfigError, 'approve packaging rules')
    review_note = (review_note or '').strip()
    overrides = final or {}

    with transaction.atomic():
        submission = PackagingRuleSubmission.objects.get(pk=submission_id)
        if submission.status != PackagingRuleSubmission.STATUS_PENDING:
            raise PackagingConfigError(
                f'Only a "Needs Approval" proposal can be approved. '
                f'This proposal has status="{submission.status}".'
            )

        # ── Resolve the final values (the Owner's corrections or the proposal)
        final_product_id = overrides.get('product_id') or submission.product_id
        final_size = overrides.get('size') or submission.size
        final_order_type = overrides.get('order_type') or submission.order_type
        if 'no_packaging' in overrides:
            final_no_packaging = bool(overrides['no_packaging'])
        else:
            final_no_packaging = submission.no_packaging
        if 'profile_id' in overrides:
            final_profile_id = overrides['profile_id']
        else:
            final_profile_id = submission.profile_id

        _validate_packaging_rule_outcome(final_profile_id, final_no_packaging)

        # ── An existing rule can never be moved to another product ────────────
        # Read the target's product before taking any lock: the column never
        # changes, and refusing first avoids locking a second Product row.
        if submission.target_rule_id is not None:
            target_product_id = (
                ProductPackagingRule.objects
                .filter(pk=submission.target_rule_id)
                .values_list('product_id', flat=True)
                .first()
            )
            if target_product_id is None:
                raise PackagingConfigError(
                    'The packaging rule being changed no longer exists. '
                    'The proposal was not applied.'
                )
            if target_product_id != final_product_id:
                raise PackagingConfigError(
                    'The product of an existing packaging rule cannot be '
                    'changed. Choose the rule\'s own product.'
                )

        # ── Level 2: lock the Product row that will be written ────────────────
        product = Product.objects.select_for_update().get(pk=final_product_id)

        # ── Post-lock TOCTOU guard ────────────────────────────────────────────
        submission.refresh_from_db()
        if submission.status != PackagingRuleSubmission.STATUS_PENDING:
            raise PackagingConfigError(
                'This proposal was already reviewed while waiting for the '
                'configuration lock. It was not applied again.'
            )

        # ── Level 3: lock and revalidate the final profile ────────────────────
        profile = None
        if final_profile_id is not None:
            profile = PackagingProfile.objects.select_for_update().get(
                pk=final_profile_id,
            )
            if profile.status != PackagingProfile.STATUS_APPROVED:
                raise PackagingConfigError(
                    f'The packaging profile "{profile.name}" is not approved '
                    f'(status="{profile.status}"). Only approved profiles may be '
                    'referenced by a packaging rule.'
                )

        now = timezone.now()
        applied_profile = None if final_no_packaging else profile

        # ── Level 3: apply to the active rule ─────────────────────────────────
        if submission.target_rule_id is not None:
            try:
                rule = ProductPackagingRule.objects.select_for_update().get(
                    pk=submission.target_rule_id,
                )
            except ProductPackagingRule.DoesNotExist:
                raise PackagingConfigError(
                    'The packaging rule being changed no longer exists. '
                    'The proposal was not applied.'
                )
            conflict = ProductPackagingRule.objects.filter(
                product=product, size=final_size, order_type=final_order_type,
            ).exclude(pk=rule.pk).exists()
            if conflict:
                raise PackagingConfigError(
                    'Another packaging rule already covers this '
                    'product/size/order_type. The proposal was not applied.'
                )
            rule.size         = final_size
            rule.order_type   = final_order_type
            rule.profile      = applied_profile
            rule.no_packaging = final_no_packaging
            rule.updated_by   = approved_by
            rule.updated_at   = now
            rule.save(update_fields=[
                'size', 'order_type', 'profile', 'no_packaging',
                'updated_by', 'updated_at',
            ])
            created = False
        else:
            # Confirm the final combination is still free under the Product
            # lock; ppr_unique_combination is the DB backstop.
            if ProductPackagingRule.objects.filter(
                product=product, size=final_size, order_type=final_order_type,
            ).exists():
                raise PackagingConfigError(
                    f'A packaging rule for {product.name!r} '
                    f'size={final_size!r} '
                    f'order_type={final_order_type!r} already exists. '
                    'The proposal was not applied.'
                )
            try:
                with transaction.atomic(savepoint=True):
                    rule = ProductPackagingRule.objects.create(
                        product=product,
                        size=final_size,
                        order_type=final_order_type,
                        profile=applied_profile,
                        no_packaging=final_no_packaging,
                        confirmed_by=approved_by,
                        confirmed_at=now,
                        updated_by=approved_by,
                        updated_at=now,
                    )
            except _IntegrityError as exc:
                if 'ppr_unique_combination' in str(exc):
                    raise PackagingConfigError(
                        f'A packaging rule for {product.name!r} '
                        f'size={final_size!r} '
                        f'order_type={final_order_type!r} already exists. '
                        'The proposal was not applied.'
                    ) from exc
                raise
            created = True

        # ── Mark the submission reviewed ───────────────────────────────────────
        submission.status             = PackagingRuleSubmission.STATUS_APPROVED
        submission.reviewed_by        = approved_by
        submission.reviewed_at        = now
        submission.review_note        = review_note
        submission.final_product      = product
        submission.final_size         = final_size
        submission.final_order_type   = final_order_type
        submission.final_profile      = applied_profile
        submission.final_no_packaging = final_no_packaging
        submission.save(update_fields=[
            'status', 'reviewed_by', 'reviewed_at', 'review_note',
            'final_product', 'final_size', 'final_order_type',
            'final_profile', 'final_no_packaging', 'updated_at',
        ])

        from apps.audit.services import log_action

        corrected = (
            final_product_id != submission.product_id
            or final_size != submission.size
            or final_order_type != submission.order_type
            or final_no_packaging != submission.no_packaging
            or final_profile_id != submission.profile_id
        )
        log_action(
            approved_by, 'inventory.packaging_rule_submission_approve',
            submission,
            detail=(
                f'{"Created" if created else "Updated"} packaging rule '
                f'{rule}.'
                + (' Owner corrected the proposed values before approval.'
                   if corrected else '')
            ),
        )

    return submission


def reject_packaging_rule_submission(submission_id, reviewed_by,
                                     review_note=''):
    """Reject a pending PackagingRuleSubmission without touching any rule.

    The active rule, if any, stays exactly as it is.  The submission is kept
    with status 'rejected' for history, plus who rejected it and when.

    The Product row is locked so an approval and a rejection of the same
    proposal cannot both succeed.

    Returns the rejected PackagingRuleSubmission.

    Raises
    ------
    PackagingConfigError
    """
    from apps.inventory.models import PackagingRuleSubmission
    from apps.menu.models import Product
    from django.utils import timezone

    require_owner(reviewed_by, PackagingConfigError, 'reject packaging rules')
    review_note = (review_note or '').strip()

    with transaction.atomic():
        submission = PackagingRuleSubmission.objects.get(pk=submission_id)
        if submission.status != PackagingRuleSubmission.STATUS_PENDING:
            raise PackagingConfigError(
                f'Only a "Needs Approval" proposal can be rejected. '
                f'This proposal has status="{submission.status}".'
            )

        Product.objects.select_for_update().get(pk=submission.product_id)

        submission.refresh_from_db()
        if submission.status != PackagingRuleSubmission.STATUS_PENDING:
            raise PackagingConfigError(
                'This proposal was already reviewed while waiting for the '
                'configuration lock. It was not rejected again.'
            )

        submission.status      = PackagingRuleSubmission.STATUS_REJECTED
        submission.reviewed_by = reviewed_by
        submission.reviewed_at = timezone.now()
        submission.review_note = review_note
        submission.save(update_fields=[
            'status', 'reviewed_by', 'reviewed_at', 'review_note', 'updated_at',
        ])

        from apps.audit.services import log_action

        log_action(
            reviewed_by, 'inventory.packaging_rule_submission_reject',
            submission, detail=f'Rejected proposal {submission}.'
        )

    return submission
