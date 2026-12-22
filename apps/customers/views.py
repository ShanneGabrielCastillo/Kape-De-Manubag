from django.shortcuts import render

from apps.accounts.decorators import customer_required


@customer_required
def customer_home(request):
    """Minimal customer landing page; later phases add addresses and history."""
    return render(request, 'customers/home.html')
