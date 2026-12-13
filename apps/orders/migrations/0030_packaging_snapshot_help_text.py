"""Clarify the packaging snapshot help texts on OrderItem.

No data or schema change. ``packaging_fee_unit`` is written once at line
creation and never updated; ``packaging_eligible`` is a legacy
category-era snapshot kept only for historical compatibility. The old help
text claimed legacy lines were still priced from ``packaging_eligible``,
which is no longer true: an order with any NULL snapshot keeps its stored
order-level packaging fee.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0029_orderitem_packaging_fee_unit'),
    ]

    operations = [
        migrations.AlterField(
            model_name='orderitem',
            name='packaging_eligible',
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Legacy snapshot from the category-level fee era: True "
                    "when the item's category was marked packaging-required "
                    "at order time. Kept for historical compatibility only; "
                    "it is never used to reprice an order. On lines placed "
                    "after the product-level fee it mirrors "
                    "packaging_fee_unit > 0 and is informational only."
                ),
            ),
        ),
        migrations.AlterField(
            model_name='orderitem',
            name='packaging_fee_unit',
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                default=None,
                help_text=(
                    "Snapshot of Product.takeout_packaging_fee at order time, "
                    "in pesos per unit. Written once when the line is created "
                    "and never updated. NULL on legacy lines (pre "
                    "product-level fee); an order with any NULL line keeps "
                    "its stored order-level packaging fee when recalculated."
                ),
                max_digits=8,
                null=True,
            ),
        ),
    ]
