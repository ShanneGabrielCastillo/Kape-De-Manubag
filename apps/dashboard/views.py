"""
Dashboard views - Statistics and analytics for Admin/Cashier
"""
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import (
    Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum,
)
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.decorators import (
    admin_required, cashier_or_admin_required, poll_staff_required,
)
from apps.audit.services import log_action
from apps.inventory.models import IngredientMovementLog, InventoryItem
from apps.orders.models import Order, OrderItem

from .models import SystemSetting, GCashSettings

logger = logging.getLogger(__name__)


# ── Error-resilient widget loading ─────────────────────────────────────────
# Every dashboard widget is computed independently and guarded by _widget():
# an unexpected failure in one dataset logs the error (with traceback) and
# returns a safe fallback instead of taking down the whole page or the whole
# summary response. The page tracks which widgets failed (``widget_errors``)
# so the template can render a friendly fallback message per widget; the
# summary endpoint returns ``None`` for a failed widget so the client keeps
# updating everything else.


# Zeroed sales snapshot used when the sales-stats query itself fails (a
# missing/empty aggregate result and a failed query are different states).
_ZERO_STATS = {
    'total_sales': 0, 'total_orders': 0,
    'daily_sales': 0, 'daily_orders': 0,
    'weekly_sales': 0, 'weekly_orders': 0,
    'monthly_sales': 0, 'monthly_orders': 0,
    'yearly_sales': 0, 'yearly_orders': 0,
}


def _widget(label, fallback, fn):
    """Compute one dashboard widget in isolation.

    Returns ``(value, failed)``. On any unexpected exception the error is
    logged and ``(fallback, True)`` is returned, so a failure in one dataset
    can never break the rest of the dashboard. This wraps existing widget
    logic only -- the computations themselves are unchanged.
    """
    try:
        return fn(), False
    except Exception:
        logger.exception('Dashboard widget failed: %s', label)
        return fallback, True


def _poll_json(payload, *, status=200):
    """JSON response for a dashboard poll — never stored by a browser/proxy.

    The dashboard summary and chart responses are per-request snapshots, so a
    cached copy would show stale counts, a stale chart, or a stale low-stock
    list after the data has changed. Mirrors the order polling API
    (apps/orders/views.py ``_poll_json``).
    """
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'no-store'
    return response


# ── Shared widget computations ─────────────────────────────────────────────
# The page render and the realtime summary endpoint both build the dashboard
# widgets from the SAME consolidated queries (one per dataset, never one per
# day or per row). Keeping them in one place guarantees the summary endpoint
# cannot drift from what the page shows.


def _sales_stats():
    """All four sales totals/counts (all-time, today, week, month) in a SINGLE
    aggregate query using conditional aggregates.

    Filters: is_paid=True AND status='completed' — consistent with the finance
    module's definition of a completed sale.  Cancelled orders are excluded
    even if is_paid somehow ended up True (e.g. direct DB edit).

    NOTE: the plain aggregate is named ``all_time``/``all_time_orders``, NOT
    ``total``/``total_orders``: on Django >= 5.0 an aggregate output name that
    collides with a model field referenced by a later conditional aggregate
    (``Sum('total', filter=...)``) is resolved as the annotation alias and
    raises "Cannot compute Sum('total'): 'total' is an aggregate".
    """
    today = timezone.localdate()
    week_start = today - timedelta(days=today.isoweekday() % 7)  # Sunday-start (Sun=0…Sat=6)
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)

    sales = Order.objects.filter(is_paid=True, status='completed').aggregate(
        all_time=Sum('total'),
        all_time_orders=Count('id'),
        daily=Sum('total', filter=Q(created_at__date=today)),
        daily_orders=Count('id', filter=Q(created_at__date=today)),
        weekly=Sum('total', filter=Q(created_at__date__gte=week_start)),
        weekly_orders=Count('id', filter=Q(created_at__date__gte=week_start)),
        monthly=Sum('total', filter=Q(created_at__date__gte=month_start)),
        monthly_orders=Count('id', filter=Q(created_at__date__gte=month_start)),
        yearly=Sum('total', filter=Q(created_at__date__gte=year_start)),
        yearly_orders=Count('id', filter=Q(created_at__date__gte=year_start)),
    )
    return {
        'total_sales': sales['all_time'] or 0,
        'total_orders': sales['all_time_orders'] or 0,
        'daily_sales': sales['daily'] or 0,
        'daily_orders': sales['daily_orders'] or 0,
        'weekly_sales': sales['weekly'] or 0,
        'weekly_orders': sales['weekly_orders'] or 0,
        'monthly_sales': sales['monthly'] or 0,
        'monthly_orders': sales['monthly_orders'] or 0,
        'yearly_sales': sales['yearly'] or 0,
        'yearly_orders': sales['yearly_orders'] or 0,
    }


def _status_counts():
    """Awaiting-payment/preparing counts plus the current max order id.

    Returns ``(pending, preparing, max_order_id)`` from a single aggregate
    query. The max id is the page-render boundary for the polling client
    (see dashboard_index); the summary endpoint ignores it.
    """
    counts = Order.objects.aggregate(
        pending=Count('id', filter=Q(status='awaiting_payment')),
        preparing=Count('id', filter=Q(status='preparing')),
        max_id=Max('pk'),
    )
    return (
        counts['pending'] or 0,
        counts['preparing'] or 0,
        counts['max_id'] or 0,
    )


def _period_start(period, today):
    """Return the first date of the requested dashboard period.

    This is the single source of truth for both the Sales Overview chart and
    the Top Products widget so the two can never show different windows.

    'week'  → Sunday of the current calendar week (Sun–Sat).
              isoweekday() returns 1 (Mon) … 7 (Sun).
              7 % 7 == 0 keeps Sunday as day-0; every other day subtracts
              its 1-based weekday so Mon→-1, Tue→-2 … Sat→-6.
    'month' → The 1st of the current calendar month.

    timezone.localdate() is already in Asia/Manila (USE_TZ=True,
    TIME_ZONE='Asia/Manila'), so no manual tz conversion is needed.
    """
    if period == 'month':
        return today.replace(day=1)
    # week: Sunday-start calendar week
    return today - timedelta(days=today.isoweekday() % 7)


def _chart_series(period='week', label_fmt=None):
    """Chart labels+data for the requested period — one grouped query for the
    whole range instead of one per day.

    Period boundaries come from _period_start() — the single source of truth:
      'week'  → Sunday of the current calendar week … Saturday (always 7 days)
      'month' → 1st of the current calendar month  … today

    Filters: is_paid=True AND status='completed' — matches _sales_stats() and
    the finance module so the chart bars agree with the stats tiles.
    """
    today = timezone.localdate()
    start = _period_start(period, today)

    if period == 'week':
        end = start + timedelta(days=6)   # always Saturday (Sun + 6 = Sat)
    else:
        end = today                        # month: up to today only

    if label_fmt is None:
        label_fmt = '%b %d' if period == 'month' else '%a'

    day_sales = (
        Order.objects.filter(
            is_paid=True, status='completed',
            created_at__date__gte=start,
            created_at__date__lte=end,
        )
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(total=Sum('total'))
    )
    sales_by_day = {row['day']: row['total'] for row in day_sales}

    labels = []
    data = []
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        labels.append(day.strftime(label_fmt))
        data.append(float(sales_by_day.get(day, 0) or 0))
    return labels, data


def _top_products(period='week'):
    """Top selling products for the given period — one grouped query, top 5.

    Uses _period_start() — the same source of truth as _chart_series() — so
    the Top Products widget always reflects exactly the same date window as
    the Sales Overview chart:
      'week'  → Sunday of the current calendar week … today  (Sun–Sat)
      'month' → 1st of the current calendar month  … today

    Filters to completed orders only so cancelled order items do not
    inflate product counts or revenue totals.
    Ranked by total quantity sold (highest first).
    """
    today = timezone.localdate()
    start = _period_start(period, today)

    return list(
        OrderItem.objects
        .filter(
            order__status='completed',
            order__created_at__date__gte=start,
        )
        .values('product_name')
        .annotate(
            total_qty=Sum('quantity'),
            total_revenue=Sum('subtotal'),
        )
        .order_by('-total_qty')[:5]
    )



def _format_quantity(value):
    """Render a 3-decimal quantity without unnecessary trailing zeros."""
    return format(value.normalize(), 'f')


def _format_signed_quantity(value):
    """Format a signed quantity with an explicit sign for non-zero values."""
    formatted = _format_quantity(value)
    if value == 0 or formatted.startswith('-'):
        return formatted
    return f'+{formatted}'


def _humanize_reason(code):
    """Turn a stored reason code into readable text without inventing one."""
    return code.replace('_', ' ').strip().capitalize() if code else ''


# Phase 7.3: only these movement types change physical on-hand stock.
_PHYSICAL_MOVEMENT_TYPES = (
    IngredientMovementLog.MOVEMENT_PURCHASE,
    IngredientMovementLog.MOVEMENT_CONSUMPTION,
    IngredientMovementLog.MOVEMENT_WASTAGE,
    IngredientMovementLog.MOVEMENT_ADJUSTMENT,
)


def _ingredient_movement_summary(period='week'):
    """Per-unit physical movement totals for the active dashboard period.

    Uses IngredientMovementLog as the sole source and reads only
    ``on_hand_delta``. Reservation and release rows are non-physical and are
    excluded explicitly. Opening stock is not written to the ledger, so these
    are period activity totals, not a stock reconciliation.

    Rows are grouped by ``base_unit`` and ``movement_type`` in ONE query.
    Units are never combined: grams, millilitres, and pieces are different
    dimensions. Only units with at least one physical movement are returned.
    Decimal values are preformatted as strings for stable JSON serialization.
    """
    today = timezone.localdate()
    start_date = _period_start(period, today)
    if period == 'month':
        if start_date.month == 12:
            end_date = start_date.replace(year=start_date.year + 1, month=1)
        else:
            end_date = start_date.replace(month=start_date.month + 1)
    else:
        end_date = start_date + timedelta(days=7)

    start = timezone.make_aware(datetime.combine(start_date, time.min))
    end = timezone.make_aware(datetime.combine(end_date, time.min))

    rows = (
        IngredientMovementLog.objects
        .filter(
            movement_type__in=_PHYSICAL_MOVEMENT_TYPES,
            created_at__gte=start,
            created_at__lt=end,
        )
        .values('base_unit', 'movement_type')
        .annotate(total=Sum('on_hand_delta'))
    )

    totals_by_unit = {}
    for row in rows:
        unit_totals = totals_by_unit.setdefault(
            row['base_unit'],
            {
                'consumed': Decimal('0'),
                'purchased': Decimal('0'),
                'wasted': Decimal('0'),
                'net_adjustment': Decimal('0'),
            },
        )
        total = row['total'] or Decimal('0')
        if row['movement_type'] == IngredientMovementLog.MOVEMENT_CONSUMPTION:
            unit_totals['consumed'] = -total
        elif row['movement_type'] == IngredientMovementLog.MOVEMENT_PURCHASE:
            unit_totals['purchased'] = total
        elif row['movement_type'] == IngredientMovementLog.MOVEMENT_WASTAGE:
            unit_totals['wasted'] = -total
        elif row['movement_type'] == IngredientMovementLog.MOVEMENT_ADJUSTMENT:
            unit_totals['net_adjustment'] = total

    unit_order = {
        InventoryItem.BASE_UNIT_G: 0,
        InventoryItem.BASE_UNIT_ML: 1,
        InventoryItem.BASE_UNIT_PCS: 2,
    }
    return [
        {
            'base_unit': unit,
            'consumed': _format_quantity(totals['consumed']),
            'purchased': _format_quantity(totals['purchased']),
            'wasted': _format_quantity(totals['wasted']),
            'net_adjustment': _format_quantity(totals['net_adjustment']),
            'net_adjustment_display': _format_signed_quantity(
                totals['net_adjustment'],
            ),
        }
        for unit, totals in sorted(
            totals_by_unit.items(),
            key=lambda item: (unit_order.get(item[0], 99), item[0]),
        )
    ]


def _recent_ingredient_activity():
    """Five most recent physical ingredient/packaging movements.

    Independent of the selected Week/Month summary period: this is the most
    recent activity overall. One SELECT ordered by ``-created_at, -pk`` keeps
    ties deterministic. Snapshot fields avoid an inventory-item join and an
    N+1 when the template or JavaScript renders each row.
    """
    rows = (
        IngredientMovementLog.objects
        .filter(movement_type__in=_PHYSICAL_MOVEMENT_TYPES)
        .order_by('-created_at', '-pk')
        .values(
            'pk', 'item_name', 'movement_type', 'on_hand_delta',
            'base_unit', 'order_number', 'reason_code', 'note',
            'created_at',
        )[:5]
    )
    type_labels = dict(IngredientMovementLog.MOVEMENT_TYPE_CHOICES)
    return [
        {
            'pk': row['pk'],
            'item_name': row['item_name'],
            'movement_type': row['movement_type'],
            'movement_type_display': type_labels.get(
                row['movement_type'], row['movement_type'],
            ),
            'on_hand_delta': _format_quantity(row['on_hand_delta']),
            'quantity_display': _format_signed_quantity(
                row['on_hand_delta'],
            ),
            'base_unit': row['base_unit'],
            'order_number': row['order_number'],
            'reason_code': row['reason_code'],
            'reason_display': _humanize_reason(row['reason_code']),
            'note': row['note'],
            'created_at': row['created_at'].isoformat(),
            'created_at_display': timezone.localtime(
                row['created_at'],
            ).strftime('%b %d, %Y %I:%M %p'),
        }
        for row in rows
    ]


def _ingredient_low_stock():
    """Active ingredient/packaging items at or below their own threshold.

    Availability is ``on_hand_quantity - reserved_quantity`` (Rev 3 §C.3),
    never on-hand alone: an item is low when the quantity still sellable is
    low, even if physical stock looks healthy. The predicate matches the
    ingredient-list screen exactly (apps/inventory/views.py).

    Both item types share the ingredient ledger and its per-item
    ``low_stock_threshold``, so packaging is included. The legacy
    ``CRITICAL_STOCK_THRESHOLD`` is a finished-product unit count and is
    deliberately not used here; Critical means available <= 0.

    Returns plain dictionaries so the page context and the summary JSON
    expose the same ordered dataset. Quantities stay Decimal internally and
    are preformatted as strings for display/serialization.
    """
    available = ExpressionWrapper(
        F('on_hand_quantity') - F('reserved_quantity'),
        output_field=DecimalField(max_digits=14, decimal_places=3),
    )
    items = (
        InventoryItem.objects
        .filter(is_active=True)
        .annotate(available=available)
        .filter(available__lte=F('low_stock_threshold'))
        .order_by('available', 'name')[:5]
    )
    return [
        {
            'pk': item.pk,
            'name': item.name,
            'item_type': item.get_item_type_display(),
            'base_unit': item.base_unit,
            'available_quantity': item.available,
            'quantity_display': _format_quantity(item.available),
            'threshold_display': _format_quantity(item.low_stock_threshold),
            'is_critical': item.available <= Decimal('0.000'),
        }
        for item in items
    ]


def _recent_orders():
    """The ten most recent orders, with the cashier preloaded (no N+1)."""
    return list(Order.objects.select_related('cashier').order_by('-created_at')[:10])


_VALID_CHART_PERIODS = ('week', 'month')


def _validated_period(request):
    """Return the requested chart period, defaulting to 'week' for anything
    that is not a known period."""
    period = request.GET.get('period', 'week')
    return period if period in _VALID_CHART_PERIODS else 'week'


# ── Consolidated widget loader ──────────────────────────────────────────────
# _load_widgets() is the single place that computes the dashboard datasets.
# Both the page render and the realtime summary endpoint call it, so the
# summary can never drift from what the page shows (the original motivation
# for the shared ``_sales_stats`` style helpers). Each widget stays isolated:
# a failure is logged by _widget(), the widget keeps its fallback value, and
# its label is recorded in the ``failed`` set for the caller to surface.


def _load_widgets(period='week', chart_label_fmt=None, *, include_recent=False,
                  include_chart=True):
    """Compute every dashboard widget in one pass.

    Returns ``(widgets, failed)`` where ``widgets`` is a flat dict keyed by
    the exact names the page context / summary JSON use (e.g. ``total_sales``,
    ``pending_count``, ``chart_data``) and ``failed`` is the set of widget
    labels that raised (see _widget). ``include_recent`` adds the recent
    orders widget — used only by the page render, since the summary endpoint
    refreshes recent orders from the realtime feed instead.

    ``include_chart=False`` skips the chart series entirely (both keys are
    ``None``): a chart-period switch already fetches
    ``/dashboard/chart-data/`` for the series, so the summary it also needs
    must not compute or ship the same series a second time. The chart is not
    reported as failed in that case — it was not attempted, not broken.
    """
    failed = set()
    widgets = {}

    stats, stats_failed = _widget(
        'sales stats', dict(_ZERO_STATS), _sales_stats,
    )
    if stats_failed:
        failed.add('stats')
    widgets.update(stats)

    counts, counts_failed = _widget(
        'status counts', (0, 0, 0), _status_counts,
    )
    if counts_failed:
        failed.add('status_counts')
    (
        widgets['pending_count'],
        widgets['preparing_count'],
        page_max_order_id,
    ) = counts

    # Polling boundary for the page render. This runs BEFORE the recent-orders
    # query below, so it reflects the committed state as the table starts to
    # render: an order committed after this point has a larger id and is new.
    # It is not a strict guarantee that every rendered id is <= the boundary
    # (an order committing between this aggregate and _recent_orders() can be
    # rendered with a larger id), so the frontend must upsert by order_id and
    # only announce ids that are not already in the DOM. Exposed only on the
    # page render — the summary endpoint must never move a live page's
    # baseline.
    if include_recent:
        widgets['page_max_order_id'] = page_max_order_id
        widgets['page_rendered_at'] = timezone.now()

    if include_chart:
        chart, chart_failed = _widget(
            'chart series', ([], []),
            lambda: _chart_series(period, label_fmt=chart_label_fmt),
        )
        if chart_failed:
            failed.add('chart')
        widgets['chart_labels'], widgets['chart_data'] = chart
    else:
        widgets['chart_labels'], widgets['chart_data'] = None, None

    if include_recent:
        recent, recent_failed = _widget('recent orders', [], _recent_orders)
        if recent_failed:
            failed.add('recent_orders')
        widgets['recent_orders'] = recent

    top_products, top_failed = _widget(
        'top products', [], lambda: _top_products(period),
    )
    if top_failed:
        failed.add('top_products')
    widgets['top_products'] = top_products

    ingredient_low_stock, ingredient_failed = _widget(
        'ingredient stock', [], _ingredient_low_stock,
    )
    if ingredient_failed:
        failed.add('ingredient_low_stock')
    widgets['ingredient_low_stock'] = ingredient_low_stock

    movement_summary, movement_summary_failed = _widget(
        'ingredient movement summary', [],
        lambda: _ingredient_movement_summary(period),
    )
    if movement_summary_failed:
        failed.add('ingredient_movement_summary')
    widgets['ingredient_movement_summary'] = movement_summary

    recent_activity, recent_activity_failed = _widget(
        'recent ingredient activity', [], _recent_ingredient_activity,
    )
    if recent_activity_failed:
        failed.add('recent_ingredient_activity')
    widgets['recent_ingredient_activity'] = recent_activity

    return widgets, failed


@login_required
@cashier_or_admin_required
def dashboard_index(request):
    # All widgets come from the one consolidated loader (see _load_widgets).
    # Each dataset is guarded, so a failure in one logs the error and falls
    # back to safe values while the rest of the dashboard keeps rendering;
    # the failed labels are passed to the template so it can show a friendly
    # fallback per widget.
    widgets, widget_errors = _load_widgets(
        'week', chart_label_fmt=None, include_recent=True,
    )
    context = dict(widgets)
    context['widget_errors'] = widget_errors
    context['initial_period'] = 'week'   # tells the template which period label to render initially
    return render(request, 'dashboard/index.html', context)


@require_GET
@poll_staff_required
def dashboard_summary(request):
    """JSON snapshot of every dashboard widget, fetched by the page ONLY when a
    realtime event (new_order / status_changed) indicates the data may have
    changed. Reuses the same consolidated loader as the page render, so a
    refresh is ONE request (no per-widget polling).

    ``?chart=0`` omits the chart series: the chart-period switch fetches
    /dashboard/chart-data/ for it, so the period-dependent lists are
    refreshed without computing (or shipping) the same series twice.
    """
    period = _validated_period(request)
    include_chart = request.GET.get('chart') != '0'
    widgets, failed = _load_widgets(period, include_chart=include_chart)

    # A failed widget is reported as ``None`` so the client can keep updating
    # the healthy ones (each failure is logged by _widget).
    stats_failed = 'stats' in failed
    counts_failed = 'status_counts' in failed
    chart_failed = 'chart' in failed
    top_failed = 'top_products' in failed
    ingredient_low_failed = 'ingredient_low_stock' in failed
    movement_summary_failed = 'ingredient_movement_summary' in failed
    recent_activity_failed = 'recent_ingredient_activity' in failed

    return _poll_json({
        'daily_sales': None if stats_failed else float(widgets['daily_sales']),
        'daily_orders': None if stats_failed else widgets['daily_orders'],
        'weekly_sales': None if stats_failed else float(widgets['weekly_sales']),
        'weekly_orders': None if stats_failed else widgets['weekly_orders'],
        'monthly_sales': None if stats_failed else float(widgets['monthly_sales']),
        'monthly_orders': None if stats_failed else widgets['monthly_orders'],
        'yearly_sales': None if stats_failed else float(widgets['yearly_sales']),
        'yearly_orders': None if stats_failed else widgets['yearly_orders'],
        'total_sales': None if stats_failed else float(widgets['total_sales']),
        'total_orders': None if stats_failed else widgets['total_orders'],
        'pending_count': None if counts_failed else widgets['pending_count'],
        'preparing_count': None if counts_failed else widgets['preparing_count'],
        'chart_labels': None if chart_failed else widgets['chart_labels'],
        'chart_data': None if chart_failed else widgets['chart_data'],
        'top_products': None if top_failed else [
            {
                'product_name': t['product_name'],
                'total_qty': t['total_qty'],
                'total_revenue': float(t['total_revenue']),
            }
            for t in widgets['top_products']
        ],
        'ingredient_low_stock': None if ingredient_low_failed else [
            {
                'pk': i['pk'],
                'name': i['name'],
                'item_type': i['item_type'],
                'base_unit': i['base_unit'],
                'quantity_display': i['quantity_display'],
                'threshold_display': i['threshold_display'],
                'is_critical': i['is_critical'],
            }
            for i in widgets['ingredient_low_stock']
        ],
        'ingredient_movement_summary': (
            None if movement_summary_failed
            else widgets['ingredient_movement_summary']
        ),
        'recent_ingredient_activity': (
            None if recent_activity_failed
            else widgets['recent_ingredient_activity']
        ),
    })


@require_GET
@poll_staff_required
def chart_data(request):
    """AJAX endpoint for chart data"""
    period = _validated_period(request)
    try:
        labels, data = _chart_series(period)
    except Exception:
        logger.exception('Dashboard chart-data widget failed (period=%s)', period)
        # A friendly 503 instead of an unhandled 500: the page keeps the
        # last good chart and the JS shows a fallback message.
        return _poll_json({'error': 'chart unavailable'}, status=503)
    return _poll_json({'labels': labels, 'data': data})


@login_required
@admin_required
def gcash_settings(request):
    """Admin-only GCash payment settings page.

    Allows authorized admin staff to configure the business owner's GCash
    account information that customers see when they select GCash at checkout.
    Uses the GCashSettings singleton model (always pk=1).
    """
    settings_obj = GCashSettings.get_settings()

    if request.method == 'POST':
        account_name   = request.POST.get('account_name', '').strip()
        account_number = request.POST.get('account_number', '').strip()
        instructions   = request.POST.get('instructions', '').strip()
        clear_qr       = request.POST.get('clear_qr') == '1'
        qr_file        = request.FILES.get('qr_image')

        errors = []

        # Validate QR image if uploaded
        if qr_file:
            from apps.accounts.validators import validate_payment_proof_upload
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                validate_payment_proof_upload(qr_file)
            except DjangoValidationError as e:
                errors.append(e.message)

        if account_number and not account_number.replace('-', '').replace(' ', '').isdigit():
            errors.append('GCash account number should contain only digits.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            settings_obj.account_name   = account_name
            settings_obj.account_number = account_number
            settings_obj.instructions   = instructions
            if clear_qr:
                settings_obj.qr_image = None
            elif qr_file:
                settings_obj.qr_image = qr_file
            settings_obj.save()

            log_action(
                request.user, 'settings.update',
                object_type='GCashSettings',
                object_repr='GCash Settings',
                detail='GCash payment settings updated.',
            )
            messages.success(request, 'GCash settings saved.')
            return redirect('dashboard:gcash_settings')

    return render(request, 'dashboard/gcash_settings.html', {
        'gcash': settings_obj,
    })


@login_required
@admin_required
def system_settings(request):
    """Settings page — admin only. Manage configurable system values."""
    # Legacy rate: READ-ONLY audit reference. No pricing path reads it.
    # New orders use product-level fee snapshots, and historical orders keep
    # the packaging fee stored on the order (see
    # apps.orders.services.calculate_packaging_fee), so editing this value
    # could never reproduce or change what an old order was charged. It is
    # kept (not deleted) so existing data and audit history stay intact.
    legacy_key = 'PACKAGING_FEE_PER_ITEM'
    SystemSetting.objects.get_or_create(
        key=legacy_key,
        defaults={
            'value': '6.00',
            'description': (
                'Read-only legacy takeout packaging rate in PHP, kept for '
                'audit reference only. New orders use the product-level fee '
                '(Product.takeout_packaging_fee) and historical orders keep '
                'their stored fee, so this value does not reconstruct or '
                'change what any order was charged.'
            ),
        }
    )

    settings_list = SystemSetting.objects.all().order_by('key')

    if request.method == 'POST':
        updated = 0
        errors = []
        updated_keys = []
        for setting in settings_list:
            if setting.key == legacy_key:
                # Retired and read-only: any posted value is ignored so the
                # legacy rate cannot be changed (and cannot be mistaken for a
                # way to re-price historical orders).
                continue
            new_value = request.POST.get(f'value_{setting.key}', '').strip()
            if new_value == '':
                errors.append(f'"{setting.key}" cannot be empty.')
                continue
            if setting.value != new_value:
                setting.value = new_value
                setting.save(update_fields=['value', 'updated_at'])
                updated += 1
                updated_keys.append(setting.key)

        if updated:
            log_action(
                request.user, 'settings.update',
                object_type='SystemSetting', object_repr='System Settings',
                detail='Changed: ' + ', '.join(sorted(updated_keys)),
            )

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            if updated:
                messages.success(request, f'{updated} setting{"s" if updated != 1 else ""} updated successfully.')
            else:
                messages.info(request, 'No changes were made.')
        return redirect('dashboard:system_settings')

    return render(request, 'dashboard/settings.html', {
        'settings_list': settings_list,
    })
