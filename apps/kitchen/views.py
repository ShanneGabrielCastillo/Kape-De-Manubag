from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_GET, require_POST
from django.http import JsonResponse
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from apps.accounts.decorators import (
    kitchen_staff_required,
    poll_kitchen_staff_required,
)
from apps.orders.models import Order
from apps.orders.services import validate_status_transition
from apps.audit.services import log_action


def _kitchen_eligible_orders():
    """Orders allowed on the kitchen board.

    Non-delivery orders use the existing status-based rule.  Delivery orders
    need defense-in-depth: approved quotation, staff delivery confirmation,
    and verified payment when the payment method is GCash.
    """
    non_delivery = Q(order_type__in=['dine_in', 'takeout'])
    delivery = (
        Q(order_type='delivery')
        & Q(delivery_confirmed_at__isnull=False)
        & Q(delivery_confirmed_by__isnull=False)
        & Q(quotations__status='approved')
        & (
            Q(payment_method='cash')
            | Q(
                payment_method='gcash',
                is_paid=True,
                gcash_status='verified',
            )
        )
    )
    return Order.objects.filter(non_delivery | delivery).distinct()


@login_required
@kitchen_staff_required
def kitchen_orders(request):
    orders = _kitchen_eligible_orders().filter(
        status='preparing'
    ).prefetch_related('items__product').order_by('created_at')
    context = {
        'orders': orders,
        'page_title': 'Kitchen Orders',
    }
    return render(request, 'kitchen/orders.html', context)


@poll_kitchen_staff_required
@require_GET
def api_kitchen_orders(request):
    """JSON snapshot for the kitchen board's short-lived polling (Stage 2).

    The board used to receive an SSE event and reload the whole page when a
    new order arrived. It now polls this small payload every 8 s and touches
    only the affected cards:

    * ``preparing`` — the cards to render, with their line items, so a new
      order can be inserted without a page reload.
    * ``ready`` — today's ready orders (id + number only). The board uses it
      to remove a card and to announce that another terminal marked an order
      ready. It is not displayed on this page.

    Read-only, kitchen-staff only, never cached.
    """
    preparing = (
        _kitchen_eligible_orders().filter(status='preparing')
        .prefetch_related('items')
        .order_by('created_at', 'pk')
    )
    orders = []
    for order in preparing:
        orders.append({
            'order_id': order.pk,
            'order_number': order.order_number,
            'customer_name': order.customer_name,
            'order_type_display': order.get_order_type_display(),
            'created_at_display': date_format(
                timezone.localtime(order.created_at), 'g:i A'),
            'notes': order.notes or '',
            'items': [
                {
                    'quantity': item.quantity,
                    'product_name': item.product_name,
                    'size_display': (
                        item.get_size_display() if item.size != 'none' else ''
                    ),
                    'notes': item.notes or '',
                }
                for item in order.items.all()
            ],
        })

    ready = [
        {'order_id': row['pk'], 'order_number': row['order_number']}
        for row in _kitchen_eligible_orders().filter(status='ready')
        .order_by('-ready_at', '-pk')
        .values('pk', 'order_number')[:20]
    ]

    response = JsonResponse({'preparing': orders, 'ready': ready})
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@kitchen_staff_required
@require_POST
def mark_order_ready(request, pk):
    # Phase 6B: wrap the atomic block in try/except so coordinator
    # ValueError exceptions (e.g. InconsistentInventoryStateError) are caught
    # outside the transaction, after rollback, and returned as JSON errors.
    try:
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=pk)
            try:
                validate_status_transition(order.status, 'ready', order=order)
            except ValueError as e:
                return JsonResponse({'success': False, 'error': str(e)}, status=400)

            # Phase 6B: coordinator now consumes ingredients on preparing → ready.
            from apps.orders.services import on_status_changed as _osc
            _osc(order.pk, 'ready', actor=request.user)

            order.status = 'ready'
            order.ready_at = timezone.now()
            # Suppress the post_save signal's in-transaction broadcast so we can
            # publish only after the transaction commits successfully.
            order._skip_realtime = True
            order.save()

            log_action(request.user, 'order.mark_ready', order,
                       detail='Kitchen staff marked order as ready.')

            # Capture the values we need inside the closure before the atomic
            # block exits (order.pk is stable; the other fields are already set).
            _order_id    = order.pk
            _order_num   = order.order_number
            _queue_num   = order.queue_number
            _status      = order.status            # 'ready'
            _status_disp = order.get_status_display()
            _is_paid     = order.is_paid

            def _broadcast():
                from apps.realtime.broker import publish
                publish('status_changed', {
                    'order_id':           _order_id,
                    'order_number':       _order_num,
                    'queue_number':       _queue_num,
                    'new_status':         _status,
                    'new_status_display': _status_disp,
                    'is_paid':            _is_paid,
                })

            transaction.on_commit(_broadcast)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    return JsonResponse({
        'success': True,
        'order_number': order.order_number,
        'new_status': 'ready'
    })
