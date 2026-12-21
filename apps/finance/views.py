"""
Finance views — Daily Cash Reconciliation for Kape De Manubag.
"""
import datetime
from decimal import Decimal

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse
from django.db import IntegrityError
from django.db.models import (
    Sum, Count, OuterRef, Subquery, DecimalField, ExpressionWrapper, F, Value,
)
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from django.utils import timezone

from apps.accounts.decorators import cashier_or_admin_required
from apps.audit.services import log_action
from apps.orders.models import Order
from .models import DailyFinance
from .forms import DailyFinanceForm
from .services import (
    fill_missing_finance_records,
    get_previous_retained_coins_info,
)


# ── Shared annotation helpers ─────────────────────────────────────────────────

def _cash_sales_subquery():
    """Completed, paid cash-order total for the outer DailyFinance date."""
    return Subquery(
        Order.objects.filter(
            created_at__date=OuterRef('date'),
            is_paid=True,
            payment_method='cash',
            status='completed',
        )
        .values('created_at__date')
        .annotate(total=Sum('total'))
        .values('total')[:1],
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )


def _gcash_sales_subquery():
    """Completed, paid GCash-order total for the outer DailyFinance date."""
    return Subquery(
        Order.objects.filter(
            created_at__date=OuterRef('date'),
            is_paid=True,
            payment_method='gcash',
            status='completed',
        )
        .values('created_at__date')
        .annotate(total=Sum('total'))
        .values('total')[:1],
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )


def _annotate_history_qs(qs):
    """
    Attach nullable-aware SQL annotations to a DailyFinance queryset.

    NULL inputs stay NULL in SQL arithmetic, so annotated_cash_remitted is
    None for unverified records. Cash and GCash sales are COALESCEd to 0
    because the Order table always has a known total (0 when no orders).
    """
    cash_sales_expr = Coalesce(
        _cash_sales_subquery(),
        Value(Decimal('0.00')),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    gcash_sales_expr = Coalesce(
        _gcash_sales_subquery(),
        Value(Decimal('0.00')),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    money = DecimalField(max_digits=12, decimal_places=2)

    opening_expr = ExpressionWrapper(
        F('previous_retained_coins') + F('additional_starting_cash'),
        output_field=money,
    )
    total_sales_expr = ExpressionWrapper(
        cash_sales_expr + gcash_sales_expr,
        output_field=money,
    )
    physical_expr = ExpressionWrapper(
        F('previous_retained_coins') + F('additional_starting_cash') + cash_sales_expr,
        output_field=money,
    )
    deductions_expr = ExpressionWrapper(
        F('expenses') + F('cash_advance') + F('floating_cash') + F('retained_coins'),
        output_field=money,
    )
    remitted_expr = ExpressionWrapper(
        F('previous_retained_coins')
        + F('additional_starting_cash')
        + cash_sales_expr
        - F('expenses')
        - F('cash_advance')
        - F('floating_cash')
        - F('retained_coins')
        - F('additional_starting_cash'),
        output_field=money,
    )
    return qs.annotate(
        annotated_cash_sales=cash_sales_expr,
        annotated_gcash_sales=gcash_sales_expr,
        annotated_total_sales=total_sales_expr,
        annotated_opening_coh=opening_expr,
        annotated_physical_cash=physical_expr,
        annotated_total_deductions=deductions_expr,
        annotated_cash_remitted=remitted_expr,
    )


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_cash_sales_for_date(date):
    """Return (total Decimal, order count int) for a given date.

    Kept unchanged — Reports tests import this helper.
    """
    result = Order.objects.filter(
        created_at__date=date,
        is_paid=True,
        payment_method='cash',
        status='completed',
    ).aggregate(
        total=Sum('total'),
        count=Count('id'),
    )
    return result['total'] or Decimal('0.00'), result['count'] or 0


def _get_gcash_sales_for_date(date):
    """Return (total Decimal, order count int) for GCash orders on a date.

    Kept unchanged — Reports tests import this helper.
    """
    result = Order.objects.filter(
        created_at__date=date,
        is_paid=True,
        payment_method='gcash',
        status='completed',
    ).aggregate(
        total=Sum('total'),
        count=Count('id'),
    )
    return result['total'] or Decimal('0.00'), result['count'] or 0


def _compute_figures(previous_retained, additional_cash, cash_sales, gcash_sales,
                     expenses, cash_advance, floating_cash, retained_coins):
    """Return a dict of computed figures with None for unverified inputs."""
    opening = None
    if previous_retained is not None and additional_cash is not None:
        opening = previous_retained + additional_cash

    total_sales = cash_sales + gcash_sales

    physical = opening + cash_sales if opening is not None else None

    deduction_values = (expenses, cash_advance, floating_cash, retained_coins)
    deductions = None
    if all(value is not None for value in deduction_values):
        deductions = sum(deduction_values, Decimal('0.00'))

    remitted = None
    if opening is not None and deductions is not None:
        remitted = (
            opening + cash_sales
            - expenses - cash_advance - floating_cash
            - retained_coins - additional_cash
        )

    return {
        'opening_coh': opening,
        'total_sales': total_sales,
        'physical_cash_available': physical,
        'total_deductions': deductions,
        'cash_remitted_to_owner': remitted,
    }


# ── View 1: Finance Index ─────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def finance_index(request):
    today = timezone.localdate()

    # Auto-fill any missed days (up to yesterday) before doing anything else.
    if request.method == 'GET':
        yesterday = today - datetime.timedelta(days=1)
        if not DailyFinance.objects.filter(date=yesterday).exists():
            fill_missing_finance_records()

    date_str = request.GET.get('date', '')
    try:
        selected_date = datetime.date.fromisoformat(date_str)
    except (ValueError, TypeError):
        selected_date = today

    existing_record = DailyFinance.objects.filter(date=selected_date).first()

    previous_info = get_previous_retained_coins_info(
        selected_date,
        stored_value=(
            existing_record.previous_retained_coins if existing_record else None
        ),
        has_existing_record=existing_record is not None,
    )

    cash_sales, order_count = _get_cash_sales_for_date(selected_date)
    gcash_sales, gcash_order_count = _get_gcash_sales_for_date(selected_date)

    # Previous Retained Coins must be typed explicitly when the earlier
    # record is unverified (or absent), so unknown never becomes zero.
    require_previous = (
        existing_record.previous_retained_coins is None
        if existing_record else not previous_info['is_verified']
    )

    if request.method == 'POST':
        form = DailyFinanceForm(
            request.POST,
            instance=existing_record,
            prior_retained_coins=previous_info['suggested'],
            require_previous_retained_coins=require_previous,
        )
        if form.is_valid():
            record = form.save(commit=False)

            # Date-lock guard on updates.
            if existing_record and record.date != selected_date:
                form.add_error(
                    None,
                    "The date of an existing finance record cannot be changed.",
                )
            else:
                if not existing_record:
                    record.prepared_by = request.user

                # Clear auto-generated flag when a real user saves it.
                if existing_record and record.is_auto_generated:
                    record.is_auto_generated = False
                    record.prepared_by = request.user

                try:
                    record.save()
                    log_action(
                        request.user,
                        'finance.update' if existing_record else 'finance.create',
                        record,
                        object_repr=f"Finance {record.date}",
                    )
                    messages.success(
                        request,
                        f"Finance record for {record.date} saved successfully."
                    )
                    return redirect(f"{request.path}?date={record.date}")
                except IntegrityError:
                    saved_record = DailyFinance.objects.filter(
                        date=selected_date
                    ).first()
                    if saved_record:
                        messages.success(
                            request,
                            f"Finance record for {saved_record.date} "
                            "saved successfully."
                        )
                        return redirect(
                            f"{request.path}?date={saved_record.date}"
                        )
                    messages.error(
                        request,
                        "The finance record could not be saved. Please try again.",
                    )
                    return redirect(f"{request.path}?date={selected_date}")
    else:
        if existing_record:
            form = DailyFinanceForm(
                instance=existing_record,
                prior_retained_coins=previous_info['suggested'],
                require_previous_retained_coins=require_previous,
            )
        else:
            form = DailyFinanceForm(
                initial={
                    'date': selected_date,
                    'previous_retained_coins': (
                        previous_info['suggested']
                        if previous_info['is_verified'] else None
                    ),
                    'additional_starting_cash': Decimal('0.00'),
                    'expenses': Decimal('0.00'),
                    'cash_advance': Decimal('0.00'),
                    'floating_cash': Decimal('0.00'),
                    'retained_coins': Decimal('0.00'),
                },
                prior_retained_coins=previous_info['suggested'],
                require_previous_retained_coins=require_previous,
            )

    # Values for the initial page render and JS data attributes.
    if existing_record:
        prev_display = existing_record.previous_retained_coins
        addl_display = existing_record.additional_starting_cash
        expenses_display = existing_record.expenses
        ca_display = existing_record.cash_advance
        floating_display = existing_record.floating_cash
        retained_display = existing_record.retained_coins
    else:
        prev_display = (
            previous_info['suggested'] if previous_info['is_verified'] else None
        )
        addl_display = Decimal('0.00')
        expenses_display = Decimal('0.00')
        ca_display = Decimal('0.00')
        floating_display = Decimal('0.00')
        retained_display = Decimal('0.00')

    figures = _compute_figures(
        prev_display, addl_display, cash_sales, gcash_sales,
        expenses_display, ca_display, floating_display, retained_display,
    )

    finance_history = (
        _annotate_history_qs(
            DailyFinance.objects.select_related('prepared_by')
        )
        .order_by('-date')[:31]
    )

    context = {
        'form': form,
        'selected_date': selected_date,
        'today': today,
        'existing_record': existing_record,
        'cash_sales': cash_sales,
        'order_count': order_count,
        'gcash_sales': gcash_sales,
        'gcash_order_count': gcash_order_count,
        'prev_retained_display': prev_display,
        'additional_starting_cash_display': addl_display,
        'expenses_display': expenses_display,
        'cash_advance_display': ca_display,
        'floating_cash_display': floating_display,
        'retained_coins_display': retained_display,
        'previous_retained_source': previous_info['source'],
        'previous_retained_is_verified': previous_info['is_verified'],
        'previous_mismatch_warning': previous_info['mismatch_message'],
        'previous_mismatch': previous_info['mismatch'],
        'finance_history': finance_history,
        **figures,
    }
    return render(request, 'finance/index.html', context)


# ── View 2: AJAX Cash Sales ───────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def finance_api_cash_sales(request):
    date_str = request.GET.get('date', '')
    try:
        date = datetime.date.fromisoformat(date_str)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)

    cash_total, cash_count = _get_cash_sales_for_date(date)
    gcash_total, gcash_count = _get_gcash_sales_for_date(date)

    # SQLite SUM can return extra decimal places; format to 2dp strings so
    # JS parseFloat() receives exact centavo strings.
    cash_text = str(cash_total.quantize(Decimal('0.01')))
    gcash_text = str(gcash_total.quantize(Decimal('0.01')))

    return JsonResponse({
        'cash_sales':           cash_text,
        'cash_sales_formatted': f'₱{cash_text}',
        'cash_order_count':     cash_count,
        'gcash_sales':           gcash_text,
        'gcash_sales_formatted': f'₱{gcash_text}',
        'gcash_order_count':     gcash_count,
    })


# ── View 3: Print Report ──────────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def finance_print(request, pk):
    record = get_object_or_404(DailyFinance, pk=pk)

    cash_sales, order_count = _get_cash_sales_for_date(record.date)
    gcash_sales, gcash_order_count = _get_gcash_sales_for_date(record.date)

    figures = _compute_figures(
        record.previous_retained_coins,
        record.additional_starting_cash,
        cash_sales,
        gcash_sales,
        record.expenses,
        record.cash_advance,
        record.floating_cash,
        record.retained_coins,
    )

    context = {
        'record': record,
        'cash_sales': cash_sales,
        'order_count': order_count,
        'gcash_sales': gcash_sales,
        'gcash_order_count': gcash_order_count,
        'printed_at': timezone.now(),
        **figures,
    }
    return render(request, 'finance/print.html', context)


# ── View 4: Finance History ───────────────────────────────────────────────────

@login_required
@cashier_or_admin_required
def finance_history(request):
    records = (
        _annotate_history_qs(
            DailyFinance.objects.select_related('prepared_by')
        )
        .order_by('-date')
    )

    month_str = request.GET.get('month', '')
    if month_str:
        try:
            year, month = month_str.split('-')
            records = records.filter(
                date__year=int(year),
                date__month=int(month),
            )
        except (ValueError, AttributeError):
            pass

    q = request.GET.get('q', '').strip()
    if q:
        records = records.filter(date__icontains=q)

    paginator = Paginator(records, 10)
    page = request.GET.get('page', 1)
    records_page = paginator.get_page(page)

    context = {
        'records': records_page,
        'month_filter': month_str,
        'search': q,
        'show_history_only': True,
    }
    return render(request, 'finance/history.html', context)
