from django.contrib import messages
from django.contrib.auth import logout
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import (
    require_POST,
    require_http_methods,
)

from apps.accounts.decorators import customer_required
from apps.audit.services import log_action
from apps.orders.models import CustomerOrderCancellation, Order
from apps.orders.services import (
    CustomerOrderCancellationError,
    cancel_order_as_customer,
)

from . import services
from .forms import (
    CustomerAddressForm,
    CustomerCloseAccountForm,
    CustomerOrderCancelForm,
)
from .models import CustomerAddress


@customer_required
def customer_home(request):
    """Customer account landing page."""
    return render(request, 'customers/home.html')


@customer_required
def address_list(request):
    addresses = CustomerAddress.objects.filter(user=request.user)
    return render(request, 'customers/address_list.html', {
        'addresses': addresses,
    })


@customer_required
def address_add(request):
    form = CustomerAddressForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        services.create_address(request.user, form)
        messages.success(request, 'Address saved.')
        return redirect('customers:address_list')
    return render(request, 'customers/address_form.html', {
        'form': form,
        'address': None,
    })


@customer_required
def address_edit(request, pk):
    address = get_object_or_404(CustomerAddress, pk=pk, user=request.user)
    form = CustomerAddressForm(request.POST or None, instance=address)
    if request.method == 'POST' and form.is_valid():
        try:
            services.update_address(address, form)
        except services.AddressMissing:
            # The address was deleted by a concurrent request after this view
            # loaded it; the row must not be resurrected by the update.
            raise Http404('Address no longer exists.')
        messages.success(request, 'Address updated.')
        return redirect('customers:address_list')
    return render(request, 'customers/address_form.html', {
        'form': form,
        'address': address,
    })


@customer_required
def address_delete(request, pk):
    address = get_object_or_404(CustomerAddress, pk=pk, user=request.user)
    if request.method == 'POST':
        result = services.delete_address(address)
        if not result.deleted:
            # Nothing was removed, so no other address's default status may
            # change either; report the missing address like any other one.
            raise Http404('Address no longer exists.')
        if result.promoted:
            messages.success(
                request,
                'Address deleted. Another saved address is now your default.',
            )
        else:
            messages.success(request, 'Address deleted.')
        return redirect('customers:address_list')
    return render(request, 'customers/address_confirm_delete.html', {
        'address': address,
        'has_other_addresses': CustomerAddress.objects.filter(
            user=request.user,
        ).exclude(pk=address.pk).exists(),
    })


@customer_required
def order_list(request):
    """Read-only list of the customer's own orders, newest first."""
    orders = (
        Order.objects
        .filter(customer=request.user)
        .order_by('-created_at', '-pk')
    )
    paginator = Paginator(orders, 10)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'customers/order_list.html', {
        'page_obj': page_obj,
        'orders': page_obj.object_list,
    })


@customer_required
def order_detail(request, pk):
    """Read-only detail for one order owned by the customer.

    Any order that does not belong to ``request.user`` returns 404, the same
    as a missing order, so the response never confirms that another
    customer's order exists.
    """
    order = get_object_or_404(Order, pk=pk, customer=request.user)
    items = order.items.order_by('pk')
    cancellation = (
        CustomerOrderCancellation.objects
        .filter(order=order)
        .select_related('cancelled_by')
        .first()
    )
    can_cancel = order.status == 'awaiting_payment' and not order.is_paid
    return render(request, 'customers/order_detail.html', {
        'order': order,
        'items': items,
        'can_cancel': can_cancel,
        'customer_cancellation': cancellation,
    })


@customer_required
@require_POST
def order_cancel(request, pk):
    """Cancel one customer-owned unpaid order before payment/preparation.

    POST only, CSRF protected.  The order lookup is scoped to
    ``customer=request.user`` so another customer's order and a missing
    order both return 404.  All eligibility checks run against the fresh,
    locked row inside the service; browser-supplied fields other than the
    optional reason are ignored.
    """
    # Ownership check first so an invalid reason on a foreign order still
    # returns 404 rather than leaking existence through a validation error.
    get_object_or_404(Order, pk=pk, customer=request.user)

    form = CustomerOrderCancelForm(request.POST)
    if not form.is_valid():
        errors = form.errors.get('reason')
        message = (
            '; '.join(errors)
            if errors else 'Invalid cancellation reason.'
        )
        messages.error(request, message)
        return redirect('customers:order_detail', pk=pk)

    try:
        result = cancel_order_as_customer(
            pk, request.user, form.cleaned_data.get('reason', ''),
        )
    except Order.DoesNotExist:
        raise Http404('No Order matches the given query.')
    except CustomerOrderCancellationError as exc:
        messages.error(request, str(exc))
        return redirect('customers:order_detail', pk=pk)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('customers:order_detail', pk=pk)

    if result.already_cancelled:
        messages.info(request, 'This order is already cancelled.')
    else:
        messages.success(request, 'Your order has been cancelled.')
    return redirect('customers:order_detail', pk=pk)


@customer_required
@require_POST
def address_set_default(request, pk):
    address = get_object_or_404(CustomerAddress, pk=pk, user=request.user)
    try:
        result = services.set_default_address(address)
    except services.AddressMissing:
        raise Http404('Address no longer exists.')
    if result.already_default:
        messages.info(request, 'This is already your default address.')
    else:
        messages.success(request, 'Default address updated.')
    return redirect('customers:address_list')


@customer_required
@require_http_methods(['GET', 'POST'])
def customer_close_account(request):
    """Customer self-service account closure (Phase 6 Step 3).

    GET renders a confirmation page spelling out the consequences; it never
    changes any state.  POST verifies the current password with the same
    ``check_password`` idiom the staff password-change form uses, then:
      * soft-deactivates the account through ``CustomUser.deactivate()``
        (never ``delete()`` and never a bulk ``is_active`` update) inside a
        transaction, registering the audit callback with
        ``transaction.on_commit`` so a rolled-back closure leaves no audit
        row;
      * logs the session out so closure takes effect immediately, and queues
        the success message *after* the logout so it lands in the fresh
        session and is rendered on the login page;
      * redirects to the existing login view.

    Staff, superusers, inactive accounts and anonymous visitors are rejected
    by ``customer_required`` for both methods.
    """
    if request.method == 'POST':
        form = CustomerCloseAccountForm(user=request.user, data=request.POST)
        if form.is_valid():
            with transaction.atomic():
                request.user.deactivate()
                transaction.on_commit(
                    lambda u=request.user: log_action(
                        u, 'account.deactivate', u,
                        detail='self-service closure',
                    )
                )
            logout(request)
            messages.success(
                request,
                'Your account has been closed. You have been logged out.',
            )
            return redirect('accounts:login')
    else:
        form = CustomerCloseAccountForm(user=request.user)
    return render(
        request, 'customers/account_close_confirm.html', {'form': form},
    )
