"""Mark the retired global packaging rate as read-only.

PACKAGING_FEE_PER_ITEM is no longer used for pricing. New orders charge the
product-level snapshot (Product.takeout_packaging_fee), and historical orders
keep the packaging fee stored on the order, so the setting cannot reconstruct
or change any charged amount.

This migration only rewrites the row's description so it no longer suggests
that the value prices historical lines. The row itself, and its value, are
kept for backward compatibility and audit history. No order data is touched.
"""
from django.db import migrations

_KEY = 'PACKAGING_FEE_PER_ITEM'
_DESCRIPTION = (
    'Read-only legacy takeout packaging rate in PHP, kept for audit '
    'reference only. New orders use the product-level fee '
    '(Product.takeout_packaging_fee) and historical orders keep their '
    'stored fee, so this value does not reconstruct or change what any '
    'order was charged.'
)
_OLD_DESCRIPTION = (
    'Legacy takeout packaging rate in PHP. Not charged on new orders: '
    'the fee is set per product now.'
)


def mark_read_only(apps, schema_editor):
    SystemSetting = apps.get_model('dashboard', 'SystemSetting')
    SystemSetting.objects.filter(key=_KEY).update(description=_DESCRIPTION)


def restore_previous_description(apps, schema_editor):
    SystemSetting = apps.get_model('dashboard', 'SystemSetting')
    SystemSetting.objects.filter(key=_KEY).update(description=_OLD_DESCRIPTION)


class Migration(migrations.Migration):

    dependencies = [
        ('dashboard', '0003_legacy_packaging_fee_description'),
    ]

    operations = [
        migrations.RunPython(mark_read_only, restore_previous_description),
    ]
