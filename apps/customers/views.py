from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.decorators import customer_required

from . import services
from .forms import CustomerAddressForm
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
