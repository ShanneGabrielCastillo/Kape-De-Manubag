import logging

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Count
from django.core.paginator import Paginator
from .models import Category, Product
from .forms import ProductForm, CategoryForm
from .services import (
    category_active_order_count,
    get_order_reference_counts,
    annotate_order_reference_counts,
    lock_category_ordering,
    renumber_categories,
)
from apps.accounts.decorators import admin_required
from apps.audit.services import log_action
from apps.inventory.models import InventoryLog


logger = logging.getLogger(__name__)


# ── Lifecycle confirmation guard ────────────────────────────────────────────
# Deactivating a product (or marking it unavailable) while it is referenced
# by orders that are still being fulfilled requires an explicit ``confirm``
# flag. The first POST without the flag returns ``requires_confirmation`` so
# the UI can show a clear warning; the action only runs once the flag is
# present. Completed/cancelled orders are history and never require this.
# Soft deactivation is safe for those orders (their line items store a
# snapshot of name/price), but admins must knowingly take the action.


def _require_lifecycle_confirmation(request, product, action_label):
    """Return a JsonResponse when confirmation is required, else None.

    Only active order references matter; historical (completed/cancelled)
    references never block a lifecycle action.
    """
    counts = get_order_reference_counts(product)
    if counts['active'] and request.POST.get('confirm') != '1':
        return counts, JsonResponse({
            'success': False,
            'requires_confirmation': True,
            'active_order_count': counts['active'],
            'message': (
                f'This product is currently in {counts["active"]} active '
                f'order(s) that are still being fulfilled. {action_label} '
                'applies immediately to the menu and POS, but those orders '
                'keep their saved line items and remain fulfillable. '
                'Confirm to proceed.'
            ),
        })
    return counts, None


def menu_index(request):
    """Public-facing menu page.

    Products are rendered grouped by category from the prefetch below, which
    already returns only sellable products (Product.objects.sellable()). The
    page's search box and category tabs filter those cards client-side
    (main.js), so no separate server-side product queryset is needed.
    """
    categories = Category.objects.with_sellable_products()

    # Phase 8B (Rev 3 §E.3b): ingredient-tracked products gate on derived
    # availability (per configured size — sellable while ANY size is
    # sellable), never on the frozen legacy stock_quantity. Legacy products
    # keep the stock_quantity gate. The template gates each card through
    # this PK list, so the server-rendered initial state matches the
    # product_stock polling payload.
    unavailable_ingredient_pks = []
    for category in categories:
        for product in category.products.all():
            if product.inventory_tracking_mode == 'ingredient':
                _max_units, any_sellable, _per_size = _ingredient_availability(
                    product)
                if not any_sellable:
                    unavailable_ingredient_pks.append(product.pk)

    return render(request, 'menu/index.html', {
        'categories': categories,
        'ingredient_unavailable_pks': unavailable_ingredient_pks,
    })


# ── Phase 8B: read-side availability (Rev 3 §E.3b) ───────────────────────────

def configured_sizes_for_product(product):
    """Size identifiers actually configured for this product.

    Existing identifiers only (no invented sizes): the 'none' (base-price)
    size exists when the product prices it; sized products add the sizes
    they price (medium / large / hot) — the same set the menu card renders.
    A beverage without a Small price has no 'none' size."""
    if not product.has_sizes:
        return ['none']
    sizes = []
    if product.price is not None:
        sizes.append('none')
    if product.price_medium:
        sizes.append('medium')
    if product.price_large:
        sizes.append('large')
    if product.price_hot:
        sizes.append('hot')
    return sizes


def _ingredient_availability(product):
    """Per-size availability for one ingredient-tracked product (Rev 3
    §E.3b). Returns (max_units, any_sellable, per_size) where per_size maps
    each configured size to {'available_units', 'configuration_complete',
    'sellable'}.  A size is sellable when its plan is complete AND units
    > 0; the product is sellable while ANY configured size is sellable
    (any size orderable).  any_sellable therefore conflates completeness
    with current stock — configuration completeness alone is available per
    size via per_size[size]['configuration_complete']."""
    from apps.inventory.services import get_available_units

    per_size = {}
    max_units = 0
    any_sellable = False
    for size in configured_sizes_for_product(product):
        r = get_available_units(product, size)
        sellable = r.configuration_complete and r.units > 0
        per_size[size] = {
            'available_units': r.units,
            'configuration_complete': r.configuration_complete,
            'sellable': sellable,
        }
        max_units = max(max_units, r.units)
        any_sellable = any_sellable or sellable
    return max_units, any_sellable, per_size


def product_stock(request):
    """Stock/availability snapshot for the public menu's live polling.

    Returns every active product's stock level and availability so the menu
    page can disable an "Add to cart" button the moment a product runs out
    (or is marked unavailable) without reloading. Only the fields the cards
    already display are exposed; names, prices and images stay server-side.

    Performance:
    - An ETag derived from the data fingerprint is set on every response.
    - If the client sends ``If-None-Match`` matching the current ETag the
      server returns 304 Not Modified with an empty body, saving JSON
      serialisation and transfer on the ~90 % of polls where nothing changed.
    - Cache-Control is set to private, no-store so proxies and CDNs do not
      cache customer-specific data between different browsers.
    """
    import hashlib, json as _json

    # Phase 8B (Rev 3 §E.3b): availability is computed per product, PER SIZE
    # for ingredient-tracked products (owner decision — no collapsing), and
    # from stock_quantity for legacy products (zero extra queries). The
    # response is ADDITIVE: the legacy fields are preserved verbatim.
    products = list(Product.objects.filter(is_active=True).order_by('pk'))

    data = {}
    for p in products:
        entry = {
            'stock_quantity': p.stock_quantity,   # legacy field, preserved
            'is_available':   p.is_available,     # preserved
            'is_active':      True,               # preserved
            # Phase 8B additive fields:
            'inventory_tracking_mode': p.inventory_tracking_mode,
        }
        if p.inventory_tracking_mode == 'ingredient':
            max_units, any_sellable, per_size = _ingredient_availability(p)
            entry['available_units'] = max_units
            # Configuration completeness is independent of current stock:
            # true only when EVERY configured size has a complete plan
            # (Phase 8B audit fix M1).  sellable/out_of_stock carry the
            # availability semantics.
            entry['configuration_complete'] = all(
                size_data['configuration_complete']
                for size_data in per_size.values())
            entry['sellable'] = any_sellable
            entry['out_of_stock'] = not any_sellable
            entry['sizes'] = per_size
        else:
            entry['available_units'] = int(p.stock_quantity)
            entry['configuration_complete'] = True
            entry['sellable'] = p.is_available and p.stock_quantity > 0
            entry['out_of_stock'] = p.stock_quantity <= 0
        data[str(p.pk)] = entry

    # Build a cheap ETag from a hash of the serialised data.
    # Only changes when stock or availability actually changes.
    payload = _json.dumps(data, sort_keys=True, separators=(',', ':'))
    etag = f'"{hashlib.md5(payload.encode(), usedforsecurity=False).hexdigest()}"'

    if request.META.get('HTTP_IF_NONE_MATCH') == etag:
        from django.http import HttpResponse
        resp304 = HttpResponse(status=304)
        resp304['ETag'] = etag
        resp304['Cache-Control'] = 'private, no-store'
        return resp304

    response = JsonResponse({'products': data})
    response['ETag'] = etag
    response['Cache-Control'] = 'private, no-store'
    return response

# --- Admin Menu Management ---


def _save_form_or_render(request, form_class, *, template, title, list_url,
                         action, success_message, instance=None,
                         extra_context=None, log_detail='', log_inventory=False):
    """Shared create/edit flow for products and categories.

    Validates the form, saves, audit-logs the action, flashes a success toast
    and redirects to the list page; on GET or an invalid POST it renders the
    form page. Keeping this in one place removes the duplicated boilerplate
    from the four create/edit views below.

    ``log_inventory`` additionally records stock movements made through the
    product create/edit forms (source ``inventory_update``) so the inventory
    audit trail covers manual stock edits too. The stock itself is saved
    exactly as before -- only a log row is added.
    """
    form = form_class(request.POST or None, request.FILES or None, instance=instance)
    # Snapshot the pre-edit stock BEFORE validation. ModelForm applies the
    # cleaned data to the instance during is_valid()/_post_clean(), so reading
    # it afterwards would capture the NEW value instead of the old one.
    old_stock = instance.stock_quantity if (
        log_inventory and instance is not None and instance.pk
        and request.method == 'POST'
    ) else None
    if request.method == 'POST' and form.is_valid():
        obj = form.save()
        if log_inventory:
            _log_inventory_update(request, obj, old_stock)
        log_action(request.user, action, obj, detail=log_detail)
        messages.success(request, success_message)
        return redirect(list_url)
    context = {
        'form': form,
        'title': title,
        # Phase 7C-1: the template only renders the legacy finished-product
        # stock inputs when the product actually uses the legacy ledger.
        'show_legacy_stock_fields': getattr(
            form, 'show_legacy_stock_fields', False),
    }
    if extra_context:
        context.update(extra_context)
    return render(request, template, context)


def _log_inventory_update(request, product, old_stock):
    """Record a stock change made through the product create/edit forms.

    Only actual movements are logged: creating a product with an initial
    stock, or an edit that changes the stock level. Edits that leave stock
    untouched produce no entry.

    Phase 7C-1: this is a LEGACY-ledger writer only. Ingredient-tracked
    products record their movements in IngredientMovementLog and their
    Product.stock_quantity is frozen/non-authoritative (Rev 3 §C.4, §E.3b),
    so writing an InventoryLog row for them would fabricate obsolete
    finished-product history (previously a misleading "Initial stock" row on
    every product creation). The guard is the authoritative behaviour and
    does not depend on the form hiding the fields.
    """
    if product.inventory_tracking_mode != Product.INVENTORY_TRACKING_LEGACY:
        return

    new_stock = product.stock_quantity
    if old_stock is None:
        if new_stock <= 0:
            return
        change, before = new_stock, 0
        reason = 'Initial stock'
    else:
        if old_stock == new_stock:
            return
        change, before = new_stock - old_stock, old_stock
        reason = 'Product stock update'
    InventoryLog.record(
        product=product,
        action='adjustment',
        source='inventory_update',
        reason=reason,
        quantity_change=change,
        quantity_before=before,
        quantity_after=new_stock,
        performed_by=request.user,
    )


@login_required
@admin_required
def product_list(request):
    products = Product.objects.select_related('category').order_by('-created_at')
    # Lifecycle visibility: every row carries how many live orders reference
    # it (active_order_count) and how many orders overall (total_order_count),
    # so admins can see at a glance which products are mid-flight.
    products = annotate_order_reference_counts(products)
    categories = Category.objects.all()
    category_filter = request.GET.get('category', '')
    if category_filter:
        products = products.filter(category__slug=category_filter)
    search = request.GET.get('q', '').strip()
    if search:
        products = products.filter(name__icontains=search)
    # Count active-order references BEFORE pagination slices the queryset.
    products_in_active_orders = products.filter(active_order_count__gt=0).count()
    paginator = Paginator(products, 10)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)  # handles invalid/out-of-range gracefully
    return render(request, 'menu/product_list.html', {
        'products': page_obj,       # template iterates this (Page is iterable)
        'page_obj': page_obj,       # used by the pagination block
        'categories': categories,
        'category_filter': category_filter,
        'search': search,
        'products_in_active_orders': products_in_active_orders,
    })


@login_required
@admin_required
def product_create(request):
    return _save_form_or_render(
        request, ProductForm,
        template='menu/product_form.html', title='Add Product',
        list_url='menu:product_list', action='product.create',
        success_message='Product created successfully!', log_inventory=True,
    )


@login_required
@admin_required
def product_edit(request, pk):
    product = get_object_or_404(Product, pk=pk)
    # Warn the editor when this product is referenced by live orders: price
    # and name changes never rewrite saved line items, so existing orders are
    # unaffected -- the banner just makes that explicit before saving.
    ref = get_order_reference_counts(product)
    return _save_form_or_render(
        request, ProductForm,
        template='menu/product_form.html', title='Edit Product',
        list_url='menu:product_list', action='product.update',
        success_message='Product updated successfully!',
        instance=product,
        extra_context={
            'product': product,
            'active_order_count': ref['active'],
            'total_order_count': ref['total'],
        },
        log_detail=f'active_orders={ref["active"]}',
        log_inventory=True,
    )


@login_required
@admin_required
@require_POST
def product_toggle_active(request, pk):
    """Deactivate or reactivate a product (soft-delete workflow).

    Deactivated products disappear from the customer menu and the POS, but
    keep their row, ID and every historical reference (orders, reports,
    finance records, analytics) intact so they can be reactivated later.
    """
    product = get_object_or_404(Product, pk=pk)
    if product.is_active:
        # Guard: never deactivate silently while live orders reference it.
        counts, pending = _require_lifecycle_confirmation(
            request, product, 'Deactivation',
        )
        if pending:
            return pending
        product.deactivate()
        log_action(request.user, 'product.deactivate', product,
                   detail=f'active_orders={counts["active"]}')
        status = 'deactivated'
    else:
        try:
            product.activate()
        except ValidationError as exc:
            # Phase 7D-4: legacy-tracked products are historical and cannot
            # be reactivated. The error is returned as a controlled failure;
            # the product list JS already renders ``error`` in a toast.
            return JsonResponse(
                {'success': False, 'error': ' '.join(exc.messages)},
                status=400,
            )
        log_action(request.user, 'product.reactivate', product)
        status = 'reactivated'
    return JsonResponse({'success': True, 'status': status, 'is_active': product.is_active})


@login_required
@admin_required
def product_toggle(request, pk):
    product = get_object_or_404(Product, pk=pk)
    if product.is_available:
        # Making the product unavailable is a lifecycle change: guard it the
        # same way as deactivation when live orders reference the product.
        counts, pending = _require_lifecycle_confirmation(
            request, product, 'Marking it unavailable',
        )
        if pending:
            return pending
    product.is_available = not product.is_available
    product.save()
    log_action(request.user, 'product.availability', product)
    return JsonResponse({'success': True, 'is_available': product.is_available})


# ── Product image removal ───────────────────────────────────────────────────
# Removing a saved image is a small, self-contained POST action (never part of
# the main edit form, which would otherwise silently submit unrelated changes).
# The reference is cleared on the model first; the stored file is destroyed
# only afterwards and only when no other record still points at it, so a shared
# asset can never be deleted out from under another record.  Storage failures
# are reported as a warning: the database is already consistent and the
# unreferenced asset can be cleaned up later.


def _image_referenced_elsewhere(image_name):
    """True when any product still references ``image_name``.

    Called after the edited record's reference has been cleared, so the
    record being edited is no longer included.  The check protects against
    manually assigned/shared names across products.
    """
    return Product.objects.filter(image=image_name).exists()


def _destroy_stored_image(storage, name):
    """Best-effort deletion of an unreferenced stored image.

    Returns True when the file is definitely gone (deleted, or already
    missing).  Returns False on a genuine storage/API failure so the caller
    can warn the user.  Never raises, and logs only the exception class name:
    storage exception text can embed signed URLs or credential fragments.
    """
    if not name:
        return True
    try:
        destroyed = storage.delete(name)
    except FileNotFoundError:
        return True
    except Exception as exc:
        logger.error(
            'Stored image deletion failed (storage_error=%s)',
            type(exc).__name__,
        )
        return False
    # FileSystemStorage.delete() returns None on success; the Cloudinary
    # backend returns an explicit bool.  Only explicit falsy is a failure.
    return True if destroyed is None else bool(destroyed)


def _remove_entity_image(request, instance, *, label, redirect_name, action):
    """Clear ``instance.image`` and safely destroy the now-unused asset."""
    def back():
        return redirect(redirect_name, pk=instance.pk)

    image = instance.image
    if not image:
        messages.info(request, f'This {label.lower()} has no image to remove.')
        return back()

    # The reference is captured from the server-side model instance only;
    # nothing from the request identifies a file or public ID.
    name = image.name
    storage = image.storage

    # Clear the database reference FIRST.  An orphaned file is recoverable
    # (storage cleanup can be retried); a dangling reference would render a
    # broken image everywhere until someone notices.
    instance.image = None
    try:
        instance.save(update_fields=['image'])
    except Exception as exc:
        logger.error(
            '%s image reference update failed (db_error=%s)',
            label, type(exc).__name__,
        )
        messages.error(
            request,
            f'The {label.lower()} image could not be removed. Please try again.',
        )
        return back()

    log_action(request.user, action, instance)

    if _image_referenced_elsewhere(name):
        # Shared asset: clear only this record's reference and keep the file.
        messages.success(
            request,
            f'{label} image removed. The stored file is also used by another '
            'record, so it was kept in storage.',
        )
        return back()

    if _destroy_stored_image(storage, name):
        messages.success(request, f'{label} image removed successfully.')
    else:
        messages.warning(
            request,
            f'The {label.lower()} image was removed from this record, but '
            'the stored file could not be deleted from media storage. '
            'It can be cleaned up later.',
        )
    return back()


@login_required
@admin_required
@require_POST
def product_remove_image(request, pk):
    """Remove a product image without deleting the product itself."""
    product = get_object_or_404(Product, pk=pk)
    return _remove_entity_image(
        request, product,
        label='Product',
        redirect_name='menu:product_edit',
        action='product.image.remove',
    )


@login_required
@admin_required
def category_list(request):
    categories = Category.objects.annotate(product_count=Count('products')).order_by('order')
    return render(request, 'menu/category_list.html', {'categories': categories})


@login_required
@admin_required
def category_create(request):
    return _save_form_or_render(
        request, CategoryForm,
        template='menu/category_form.html', title='Add Category',
        list_url='menu:category_list', action='category.create',
        success_message='Category created!',
    )


@login_required
@admin_required
def category_edit(request, pk):
    category = get_object_or_404(Category, pk=pk)
    return _save_form_or_render(
        request, CategoryForm,
        template='menu/category_form.html', title='Edit Category',
        list_url='menu:category_list', action='category.update',
        success_message='Category updated!',
        instance=category,
        extra_context={'category': category},
    )


@login_required
@admin_required
@require_POST
def category_toggle_active(request, pk):
    """Deactivate or reactivate a category (soft-delete workflow).

    Inactive categories disappear from the customer menu, the POS and the
    product-creation dropdown, but keep their row, products and every
    historical reference intact so they can be reactivated anytime.
    """
    category = get_object_or_404(Category, pk=pk)
    if category.is_active:
        category.deactivate()
        log_action(request.user, 'category.deactivate', category)
        status = 'deactivated'
    else:
        category.activate()
        log_action(request.user, 'category.reactivate', category)
        status = 'reactivated'
    return JsonResponse({'success': True, 'status': status, 'is_active': category.is_active})


def _category_delete_blocked_response(category, product_count):
    """Explain why a non-empty category cannot be deleted. Writes nothing."""
    message = (
        f'"{category.name}" cannot be deleted because it still has '
        f'{product_count} product(s). Instead, deactivate it with the '
        'Deactivate button (it can be reactivated anytime), or move '
        'its products to another category first -- a category can '
        'only be deleted once it is empty.'
    )
    active_orders = category_active_order_count(category)
    if active_orders:
        message += (
            f' Note: {active_orders} active order(s) reference its '
            'products and are not affected by this.'
        )
    return JsonResponse({
        'success': False,
        'error': 'Category cannot be deleted',
        'message': message,
        'product_count': product_count,
    })


@login_required
@admin_required
def category_delete(request, pk):
    category = get_object_or_404(Category, pk=pk)
    if request.method == 'POST':
        with transaction.atomic():
            # Serialize with category creation/deletion so the sequence is
            # renumbered exactly once from a consistent snapshot.
            lock_category_ordering()
            category = Category.objects.get(pk=pk)
            product_count = category.products.count()
            if product_count:
                # Data-integrity guard: a category with products can never be
                # deleted (its products are never hard-deleted either), so
                # block the attempt and explain how to proceed. Nothing is
                # changed and nothing is renumbered.
                return _category_delete_blocked_response(category, product_count)
            try:
                # Nested atomic = savepoint, so a guard refusal cannot poison
                # the surrounding transaction if it is caught here.
                with transaction.atomic():
                    category.delete()
            except ValidationError:
                # A product was attached between the count and the delete;
                # the model guard refused. Still nothing is renumbered.
                return _category_delete_blocked_response(
                    category, category.products.count())
            # Django nulls obj.pk on delete, so the id is passed explicitly.
            log_action(request.user, 'category.delete', category,
                       object_id=pk, object_repr=str(category))
            # Only a successful delete closes the gap.
            renumber_categories(lock=False)
        return JsonResponse({'success': True})
    return JsonResponse({'success': False})


def get_product_price(request, pk):
    """AJAX endpoint to get product price by size"""
    product = get_object_or_404(Product, pk=pk)
    size = request.GET.get('size', 'none')
    # Return as string (matching the Finance API convention) so JS parseFloat()
    # of '123.10' is exact at 2dp — float('123.10') can produce 123.09999999...
    # which accumulates into the JS price×quantity subtotal calculation.
    price = product.get_price_for_size(size)
    return JsonResponse({'price': str(price), 'formatted': f'₱{price:.2f}'})
