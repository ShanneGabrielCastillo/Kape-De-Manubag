"""Transactional default-address management for customer accounts.

Every service that operates on an existing address follows the same rule:
lock the owning customer row first, then reload the target address from the
database with an owner-filtered lookup. The address instance handed in by the
view may be stale (another request may have deleted or changed it), so it is
never used for default-address decisions or written back directly.
"""
from collections import namedtuple

from django.db import transaction

from .models import CustomerAddress

#: Fields owned by the address form and rewritten by ``update_address``.
ADDRESS_FORM_FIELDS = (
    'label',
    'recipient_name',
    'mobile_number',
    'delivery_address',
    'barangay',
    'landmark',
)

#: Outcome of ``set_default_address``.
SetDefaultResult = namedtuple('SetDefaultResult', ['address', 'already_default'])

#: Outcome of ``delete_address``.
#:
#: ``deleted`` is False when the address row vanished before the service
#: obtained the owner lock; ``promoted`` is True only when the deleted
#: address was the default and another address was promoted in its place.
DeleteResult = namedtuple('DeleteResult', ['deleted', 'promoted'])


class AddressMissing(Exception):
    """The target address no longer exists for its owning customer."""


def _lock_owner(user):
    """Lock the owning customer row to serialise default-address changes."""
    from apps.accounts.models import CustomUser
    return CustomUser.objects.select_for_update().get(pk=user.pk)


def _reload_address(address):
    """Re-read the target address under the owner lock.

    The lookup is filtered by the owning customer, so a primary key that
    belongs to a different customer is treated the same way as a missing
    address. Raises :class:`AddressMissing` when the row is gone.
    """
    try:
        return CustomerAddress.objects.get(
            pk=address.pk, user_id=address.user_id,
        )
    except CustomerAddress.DoesNotExist:
        raise AddressMissing(
            f'CustomerAddress pk={address.pk} no longer exists for '
            f'user_id={address.user_id}.'
        )


def create_address(user, form):
    """Create a saved address and keep the one-default invariant."""
    with transaction.atomic():
        _lock_owner(user)
        has_default = CustomerAddress.objects.filter(
            user=user, is_default=True,
        ).exists()
        make_default = bool(form.cleaned_data.get('is_default')) or not has_default
        if make_default:
            CustomerAddress.objects.filter(
                user=user, is_default=True,
            ).update(is_default=False)
        address = form.save(commit=False)
        address.user = user
        address.is_default = make_default
        address.save()
        return address


def update_address(address, form):
    """Update an address while preserving exactly one default when present.

    Editing the current default cannot leave the customer with zero defaults:
    unchecking "set as default" on the default address keeps it default.

    The stale ``address`` argument only identifies the row. Changes are
    applied to a freshly loaded instance and written with a targeted UPDATE,
    so a row deleted by a concurrent request is never resurrected by an
    INSERT fallback. :class:`AddressMissing` is raised when the row is gone.
    """
    with transaction.atomic():
        _lock_owner(address.user)
        fresh = _reload_address(address)
        user_id = fresh.user_id
        other_default_exists = CustomerAddress.objects.filter(
            user_id=user_id, is_default=True,
        ).exclude(pk=fresh.pk).exists()
        requested_default = bool(form.cleaned_data.get('is_default'))
        make_default = (
            fresh.is_default
            or requested_default
            or not other_default_exists
        )
        if make_default:
            CustomerAddress.objects.filter(
                user_id=user_id, is_default=True,
            ).exclude(pk=fresh.pk).update(is_default=False)
        for field in ADDRESS_FORM_FIELDS:
            setattr(fresh, field, form.cleaned_data.get(field))
        fresh.is_default = make_default
        # update_fields forces a pure UPDATE of the reloaded row; it cannot
        # fall back to inserting a row that a concurrent request deleted.
        fresh.save(update_fields=[*ADDRESS_FORM_FIELDS, 'is_default', 'updated_at'])
        return fresh


def set_default_address(address):
    """Promote ``address`` to be the customer's single default address.

    Returns :class:`SetDefaultResult`. ``already_default`` is True when the
    reloaded address already was the default, in which case nothing is
    written. :class:`AddressMissing` is raised when the row is gone.
    """
    with transaction.atomic():
        _lock_owner(address.user)
        fresh = _reload_address(address)
        if fresh.is_default:
            return SetDefaultResult(address=fresh, already_default=True)
        CustomerAddress.objects.filter(
            user_id=fresh.user_id, is_default=True,
        ).update(is_default=False)
        fresh.is_default = True
        fresh.save(update_fields=['is_default', 'updated_at'])
        return SetDefaultResult(address=fresh, already_default=False)


def delete_address(address):
    """Delete an address, promoting another one if the default was removed.

    Returns :class:`DeleteResult`. When the address row vanished before the
    owner lock was obtained, nothing is deleted and no other address has its
    default status changed.
    """
    with transaction.atomic():
        _lock_owner(address.user)
        try:
            fresh = CustomerAddress.objects.get(
                pk=address.pk, user_id=address.user_id,
            )
        except CustomerAddress.DoesNotExist:
            return DeleteResult(deleted=False, promoted=False)
        was_default = fresh.is_default
        user_id = fresh.user_id
        fresh.delete()
        promoted = False
        if was_default:
            replacement = (
                CustomerAddress.objects.filter(user_id=user_id)
                .order_by('-updated_at', '-pk')
                .first()
            )
            if replacement is not None:
                replacement.is_default = True
                replacement.save(update_fields=['is_default', 'updated_at'])
                promoted = True
        return DeleteResult(deleted=True, promoted=promoted)
