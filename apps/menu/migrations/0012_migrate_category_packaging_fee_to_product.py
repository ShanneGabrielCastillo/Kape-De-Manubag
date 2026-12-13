"""Data migration: copy the category packaging fee onto each product.

The retired category flag ``Category.is_packaging_required`` decided which
items paid the takeout packaging fee. Every product in a flagged category
paid the global rate stored in ``SystemSetting('PACKAGING_FEE_PER_ITEM')``
(default ₱6.00); every other product paid nothing.

This migration writes the fee that each product was actually charged into
``Product.takeout_packaging_fee`` so the same amounts continue to be
charged with no category involvement.

Reversible: the reverse direction marks a category as packaging-required
when at least one of its products carries a non-zero fee, and clears all
product fees.
"""
from decimal import Decimal, InvalidOperation

from django.db import migrations

_SETTING_KEY = 'PACKAGING_FEE_PER_ITEM'
_DEFAULT_FEE = Decimal('6.00')


def _legacy_rate(apps):
    SystemSetting = apps.get_model('dashboard', 'SystemSetting')
    setting = SystemSetting.objects.filter(key=_SETTING_KEY).first()
    if setting is None:
        return _DEFAULT_FEE
    try:
        rate = Decimal(str(setting.value))
    except (InvalidOperation, TypeError, ValueError):
        return _DEFAULT_FEE
    return rate if rate >= 0 else _DEFAULT_FEE


def copy_fee_to_products(apps, schema_editor):
    Product = apps.get_model('menu', 'Product')
    rate = _legacy_rate(apps)
    flagged_ids = list(
        Product.objects
        .filter(category__is_packaging_required=True)
        .values_list('pk', flat=True)
    )
    if flagged_ids and rate > 0:
        Product.objects.filter(pk__in=flagged_ids).update(
            takeout_packaging_fee=rate,
        )


def copy_fee_back_to_categories(apps, schema_editor):
    Category = apps.get_model('menu', 'Category')
    Product = apps.get_model('menu', 'Product')
    charged_category_ids = list(
        Product.objects
        .filter(takeout_packaging_fee__gt=0)
        .values_list('category_id', flat=True)
        .distinct()
    )
    Category.objects.filter(pk__in=charged_category_ids).update(
        is_packaging_required=True,
    )
    Product.objects.exclude(takeout_packaging_fee=0).update(
        takeout_packaging_fee=Decimal('0.00'),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('menu', '0011_product_takeout_packaging_fee'),
        ('dashboard', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(copy_fee_to_products, copy_fee_back_to_categories),
    ]
