"""
Audit trail views — Admin-only Activity Log page.

The Activity Log provides administrators with a chronological, read-only
view of significant system actions: WHO did WHAT to WHICH record and WHEN.

Access is enforced server-side by @admin_required. Cashiers who navigate
directly to /audit/ are redirected to the dashboard — hiding the sidebar
link is not sufficient on its own.
"""
import datetime

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import render

from apps.accounts.decorators import admin_required
from apps.accounts.models import CustomUser

from .models import AuditLog

# ── Category → action string mapping ─────────────────────────────────────────
# Used to translate the "category" filter param into a set of action strings
# for the queryset filter. Keep in sync with the action strings used in
# log_action() calls across the project.

ACTION_CATEGORIES = {
    'authentication': [
        'account.password_change',
        'account.password_reset',
        'account.deactivate',
        'account.email_change',
    ],
    'orders': [
        'order.payment',
        'order.cancel',
        'order.status_changed',
        'order.accepted',
        'order.gcash_submitted',
        'order.gcash_verified',
        'order.gcash_rejected',
    ],
    'products': [
        'product.create',
        'product.update',
        'product.deactivate',
        'product.reactivate',
        'product.availability',
    ],
    'categories': [
        'category.create',
        'category.update',
        'category.deactivate',
        'category.reactivate',
        'category.delete',
    ],
    'staff': [
        'staff.create',
        'staff.deactivate',
        'staff.activate',
    ],
    'messaging': [
        'messaging.conversation_created',
        'messaging.customer_message_sent',
        'messaging.staff_message_sent',
        'messaging.staff_read',
        'messaging.conversation_closed',
        'messaging.conversation_reopened',
    ],
    'finance': [
        'finance.create',
        'finance.update',
    ],
    'inventory': [
        'inventory.restock',
    ],
    'system': [
        'settings.update',
    ],
}

# Reverse map: action string → category label.
# Used per-row so the template renders the right badge colour without per-row if/else logic.
ACTION_TO_CATEGORY = {
    action: cat
    for cat, actions in ACTION_CATEGORIES.items()
    for action in actions
}


@login_required
@admin_required
def activity_log(request):
    """Admin-only Activity Log page.

    Read-only view of the AuditLog table. Supports:
    - Full-text search across user, action, object_repr, and detail
    - Category filter (maps to sets of action strings)
    - User filter (by staff user pk)
    - Date range filter (date_from / date_to)
    - Pagination: 10 entries per page, newest first

    Access is enforced server-side by @admin_required. A cashier who
    navigates directly to /audit/ is redirected to the dashboard with
    an "Access denied" message — the sidebar link is hidden too, but
    the decorator is the real gate.
    """
    qs = AuditLog.objects.select_related('user').order_by('-created_at')

    q = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    user_id = request.GET.get('user', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()

    if q:
        qs = qs.filter(
            Q(user__username__icontains=q)
            | Q(action__icontains=q)
            | Q(object_repr__icontains=q)
            | Q(detail__icontains=q)
        )
    if category and category in ACTION_CATEGORIES:
        qs = qs.filter(action__in=ACTION_CATEGORIES[category])
    if user_id:
        try:
            qs = qs.filter(user_id=int(user_id))
        except (ValueError, TypeError):
            pass

    # Parse date strings; discard unparseable values and surface an error.
    parsed_date_from = None
    parsed_date_to = None
    date_error = None

    if date_from:
        try:
            parsed_date_from = datetime.date.fromisoformat(date_from)
        except ValueError:
            date_error = 'Invalid start date format.'
            date_from = ''

    if date_to:
        try:
            parsed_date_to = datetime.date.fromisoformat(date_to)
        except ValueError:
            if date_error is None:
                date_error = 'Invalid end date format.'
            date_to = ''

    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        date_error = 'Start date cannot be later than end date.'
    else:
        if parsed_date_from:
            qs = qs.filter(created_at__date__gte=parsed_date_from)
        if parsed_date_to:
            qs = qs.filter(created_at__date__lte=parsed_date_to)

    paginator = Paginator(qs, 10)
    page_number = request.GET.get('page', 1)
    logs_page = paginator.get_page(page_number)

    # Attach a human-readable category label to each log entry so the
    # template renders the right badge colour without per-row if/else logic.
    for entry in logs_page:
        entry.category_label = ACTION_TO_CATEGORY.get(entry.action, 'system')

    # Staff user list for the "Filter by user" dropdown.
    # Includes deactivated staff so historical entries remain filterable.
    staff_users = (
        CustomUser.objects
        .filter(role__in=['admin', 'cashier'])
        .order_by('username')
    )

    return render(request, 'audit/activity_log.html', {
        'logs': logs_page,
        'q': q,
        'category': category,
        'user_id': user_id,
        'date_from': date_from,
        'date_to': date_to,
        'categories': list(ACTION_CATEGORIES.keys()),
        'staff_users': staff_users,
        'total_count': paginator.count,
        'date_error': date_error or '',
    })
