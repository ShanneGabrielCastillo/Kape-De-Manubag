"""Delete the retired global takeout packaging rate.

PACKAGING_FEE_PER_ITEM is no longer read by any code. New orders charge the
product-level fee (Product.takeout_packaging_fee) and historical orders keep
their stored packaging_fee / packaging_fee_unit snapshots, so removing this
SystemSetting row does not change any past or future charge.
"""
from django.db import migrations

_KEY = 'PACKAGING_FEE_PER_ITEM'


def delete_legacy_rate(apps, schema_editor):
    SystemSetting = apps.get_model('dashboard', 'SystemSetting')
    SystemSetting.objects.filter(key=_KEY).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('dashboard', '0004_legacy_packaging_fee_readonly'),
    ]

    operations = [
        migrations.RunPython(delete_legacy_rate, migrations.RunPython.noop),
    ]
