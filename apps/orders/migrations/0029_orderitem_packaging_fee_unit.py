"""Add OrderItem.packaging_fee_unit (per-unit takeout packaging fee snapshot).

New order lines store the product's takeout packaging fee at placement
time, so a later change to the product's fee never rewrites a placed
order's amount.

Existing lines stay NULL on purpose: they keep the retired category-based
pricing path (``packaging_eligible`` + the legacy global rate), so their
totals reproduce exactly what was charged before this change.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0028_private_media_storage'),
    ]

    operations = [
        migrations.AddField(
            model_name='orderitem',
            name='packaging_fee_unit',
            field=models.DecimalField(
                max_digits=8,
                decimal_places=2,
                null=True,
                blank=True,
                default=None,
                help_text=(
                    'Snapshot of Product.takeout_packaging_fee at order time, '
                    'in pesos per unit. NULL on legacy lines (pre '
                    'product-level fee), which are still priced by the '
                    'packaging_eligible snapshot.'
                ),
            ),
        ),
        migrations.AlterField(
            model_name='orderitem',
            name='packaging_eligible',
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Legacy snapshot: True when the item's category had "
                    "is_packaging_required=True at order time (category-level "
                    "fee era). Only read for order lines saved before the "
                    "product-level fee existed. New lines use "
                    "packaging_fee_unit instead."
                ),
            ),
        ),
    ]
