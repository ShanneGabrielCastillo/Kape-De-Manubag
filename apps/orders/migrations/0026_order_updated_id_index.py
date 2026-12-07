"""Add the index that supports the order polling feed.

``apps.orders.polling.fetch_batch()`` filters and orders by
``(updated_at, id)`` (the id is the tie-breaker that makes strict pagination
total). Without a composite index that query is a sequential scan plus sort
of the whole orders table on every poll, for every connected client.

The index also serves the ``MAX(updated_at)`` aggregate in the baseline view.

Note: ``makemigrations`` also auto-detected unrelated ``AlterField`` metadata
churn on the OrderIngredientReservation models (help_text/related_name only,
left over from 0025). Those are intentionally excluded here — this migration
does exactly one thing.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0025_phase5b_ingredient_reservation'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='order',
            index=models.Index(
                fields=['updated_at', 'id'],
                name='idx_order_updated_id',
            ),
        ),
    ]
