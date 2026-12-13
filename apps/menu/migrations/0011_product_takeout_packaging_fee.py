"""Add Product.takeout_packaging_fee (product-level takeout packaging fee).

The fee is charged per unit on take-out orders only and is independent of
the packaging materials a product consumes. Category-level packaging
configuration is retired by migrations 0012 and 0013.
"""
from decimal import Decimal

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('menu', '0010_remove_category_image'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='takeout_packaging_fee',
            field=models.DecimalField(
                max_digits=8,
                decimal_places=2,
                default=Decimal('0.00'),
                validators=[django.core.validators.MinValueValidator(Decimal('0.00'))],
                help_text=(
                    'Takeout packaging fee charged per unit of this product. '
                    'Dine-in orders never pay it. Independent of packaging '
                    'materials.'
                ),
            ),
        ),
    ]
