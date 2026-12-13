"""Relabel the retired global packaging rate.

The takeout packaging fee is now set per product
(Product.takeout_packaging_fee). PACKAGING_FEE_PER_ITEM is kept only so
order lines placed before that change still reproduce the amount they were
charged.
"""
from django.db import migrations

_KEY = 'PACKAGING_FEE_PER_ITEM'
_DESCRIPTION = (
    'Legacy takeout packaging rate in PHP. Not charged on new orders: '
    'the fee is set per product now.'
)


def relabel(apps, schema_editor):
    SystemSetting = apps.get_model('dashboard', 'SystemSetting')
    SystemSetting.objects.filter(key=_KEY).update(description=_DESCRIPTION)


class Migration(migrations.Migration):

    dependencies = [
        ('dashboard', '0002_gcash_settings'),
    ]

    operations = [
        migrations.RunPython(relabel, migrations.RunPython.noop),
    ]
