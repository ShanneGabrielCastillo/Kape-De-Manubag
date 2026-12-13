"""Remove Category.is_packaging_required.

Category-level packaging configuration is retired. Packaging materials are
configured per product (ProductPackagingRule + PackagingProfile) and the
takeout packaging fee is configured per product
(Product.takeout_packaging_fee). The fee data was copied to products in
migration 0012, so no information is lost here.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('menu', '0012_migrate_category_packaging_fee_to_product'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='category',
            name='is_packaging_required',
        ),
        migrations.AlterField(
            model_name='category',
            name='category_type',
            field=models.CharField(
                max_length=10,
                choices=[('drink', 'Drink / Beverage'),
                         ('food', 'Food / Meal'),
                         ('other', 'Other')],
                default='other',
                help_text=(
                    'Semantic type used by the AI chatbot to classify this '
                    'category as a drink, food, or other. Categories have no '
                    'packaging settings.'
                ),
            ),
        ),
    ]
