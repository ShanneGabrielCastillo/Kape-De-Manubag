"""Session-cart helpers shared by checkout and authentication views."""
import logging

from django.db import transaction

from .models import Cart, CartItem

logger = logging.getLogger(__name__)

# Session marker set when login rotates the session key but cart reassignment
# or merging fails. The original cart stays under its old session key until a
# later request retries the move.
GUEST_CART_RECOVERY_KEY = 'guest_cart_recovery_key'


def _merge_or_move_cart(previous_session_key, new_session_key):
    """Move or merge a guest cart inside one transaction.

    Cart identity is ``(product, size)``; those are the fields used to merge
    lines. Prices and quantities are still refreshed and capped by the normal
    cart and checkout flows.
    """
    with transaction.atomic():
        old_cart = (
            Cart.objects.select_for_update()
            .filter(session_key=previous_session_key)
            .first()
        )
        if old_cart is None:
            return

        new_cart = (
            Cart.objects.select_for_update()
            .filter(session_key=new_session_key)
            .first()
        )

        if new_cart is None:
            old_cart.session_key = new_session_key
            old_cart.save(update_fields=['session_key', 'updated_at'])
            return

        if old_cart.pk == new_cart.pk:
            return

        for old_item in old_cart.cart_items.all():
            existing = (
                CartItem.objects.select_for_update()
                .filter(
                    cart=new_cart,
                    product_id=old_item.product_id,
                    size=old_item.size,
                )
                .first()
            )
            if existing is None:
                CartItem.objects.create(
                    cart=new_cart,
                    product_id=old_item.product_id,
                    size=old_item.size,
                    quantity=old_item.quantity,
                    unit_price=old_item.unit_price,
                )
            else:
                existing.quantity += old_item.quantity
                existing.save(update_fields=['quantity'])

        old_cart.delete()


def preserve_guest_cart_after_login(request, previous_session_key):
    """Move a guest cart to the session key created by ``login()``.

    If reassignment or merging fails, the transaction rolls back and the
    original cart remains under ``previous_session_key``. The caller must
    queue recovery; this helper does not hide database errors.
    """
    if not previous_session_key:
        return

    new_session_key = request.session.session_key
    if not new_session_key:
        raise RuntimeError('No session key is available for the guest cart.')

    if new_session_key == previous_session_key:
        request.session.pop(GUEST_CART_RECOVERY_KEY, None)
        return

    _merge_or_move_cart(previous_session_key, new_session_key)
    request.session.pop(GUEST_CART_RECOVERY_KEY, None)


def queue_guest_cart_recovery(request, previous_session_key):
    """Remember the old session key so a later request can retry recovery."""
    if previous_session_key and GUEST_CART_RECOVERY_KEY not in request.session:
        request.session[GUEST_CART_RECOVERY_KEY] = previous_session_key


def retry_pending_guest_cart_recovery(request):
    """Retry a queued cart move/merge safely.

    Returns True when there is no pending recovery or it succeeded. Database
    errors are logged and leave the marker in place for a later retry.
    """
    previous_session_key = request.session.get(GUEST_CART_RECOVERY_KEY)
    if not previous_session_key:
        return True

    try:
        preserve_guest_cart_after_login(request, previous_session_key)
    except Exception:
        logger.warning(
            'Guest cart recovery failed; original cart remains queued.',
            exc_info=True,
        )
        return False
    return GUEST_CART_RECOVERY_KEY not in request.session
