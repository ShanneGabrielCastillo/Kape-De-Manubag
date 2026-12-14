"""
apps/inventory/templatetags/inventory_extras.py
================================================
Custom template filters for the inventory app.
"""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def format_qty(value):
    """Strip trailing decimal zeros from an ingredient quantity for display.

    Examples::

        40.000  →  40
        12.000  →  12
        12.500  →  12.5
        12.250  →  12.25
        0.125   →  0.125

    ``Decimal.normalize()`` removes trailing zeros but can produce scientific
    notation for whole numbers (e.g. ``4E+1``).  ``format(..., 'f')`` converts
    back to plain fixed-point notation without scientific notation.

    Returns the original value unchanged (as a string) if it cannot be parsed
    as a Decimal so the filter never raises in templates.
    """
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return value
    # normalize() removes trailing zeros: Decimal('12.500') → Decimal('12.5'),
    # Decimal('40.000') → Decimal('4E+1').
    # 'f' format specifier converts scientific notation to plain decimal string.
    return format(d.normalize(), 'f')
