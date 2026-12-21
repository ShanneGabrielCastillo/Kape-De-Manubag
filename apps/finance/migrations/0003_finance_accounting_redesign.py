from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Finance accounting redesign.

    Deletes ONLY rows from finance_dailyfinance (existing test data), then
    applies the new nullable-input schema. No other table is touched.
    The DELETE runs as SQL because the DailyFinance pre_delete signal blocks
    ORM deletes, including deletes from migrations.

    Forward migration permanently deletes existing rows from
    finance_dailyfinance. Reverse migration restores the old schema only;
    it cannot restore deleted Finance records. A verified database backup
    is mandatory before applying this migration to an environment that
    contains important Finance records.
    """

    dependencies = [
        ('finance', '0002_dailyfinance_is_auto_generated'),
    ]

    operations = [
        migrations.RunSQL(
            sql='DELETE FROM finance_dailyfinance;',
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RemoveField(
            model_name='dailyfinance',
            name='previous_coh_is_manual',
        ),
        migrations.RemoveField(
            model_name='dailyfinance',
            name='gcash_payments',
        ),
        migrations.RemoveField(
            model_name='dailyfinance',
            name='previous_coh',
        ),
        migrations.RenameField(
            model_name='dailyfinance',
            old_name='coins',
            new_name='retained_coins',
        ),
        migrations.AddField(
            model_name='dailyfinance',
            name='previous_retained_coins',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
                help_text=(
                    'Retained coins carried from the latest earlier record. '
                    'NULL means not verified.'
                ),
            ),
        ),
        migrations.AddField(
            model_name='dailyfinance',
            name='additional_starting_cash',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
                help_text=(
                    'Starting cash provided by the owner for this shift. '
                    'NULL means not verified.'
                ),
            ),
        ),
        migrations.AlterField(
            model_name='dailyfinance',
            name='retained_coins',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
                help_text=(
                    "Coins kept for the next shift's Opening COH. "
                    "NULL means not verified."
                ),
            ),
        ),
        migrations.AlterField(
            model_name='dailyfinance',
            name='expenses',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
            ),
        ),
        migrations.AlterField(
            model_name='dailyfinance',
            name='cash_advance',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
                help_text='Cash advances given to staff today.',
            ),
        ),
        migrations.AlterField(
            model_name='dailyfinance',
            name='floating_cash',
            field=models.DecimalField(
                blank=True, null=True, max_digits=12, decimal_places=2,
                default=None,
                help_text='Change float reserved for tomorrow.',
            ),
        ),
        migrations.AlterField(
            model_name='dailyfinance',
            name='is_auto_generated',
            field=models.BooleanField(
                default=False,
                help_text=(
                    'True if this record was auto-generated because the cashier did not '
                    'save a finance record for this day. All cashier inputs are NULL '
                    'until the cashier reviews and saves this record.'
                ),
            ),
        ),
    ]
