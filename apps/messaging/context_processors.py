"""Template context helpers for customer unread indicators."""
from . import services
from .models import Conversation


def customer_unread(request):
    user = getattr(request, 'user', None)
    if not (
        user is not None
        and user.is_authenticated
        and getattr(user, 'is_customer_account', False)
    ):
        return {}
    conversation = Conversation.objects.filter(customer=user).first()
    if conversation is None:
        return {'customer_unread_count': 0}
    return {
        'customer_unread_count': services.unread_count_customer(conversation),
    }
