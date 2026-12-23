"""Add StaffMessageRateLimitSlot for staff-side message rate limiting."""
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('messaging', '0001_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='StaffMessageRateLimitSlot',
            fields=[
                ('id', models.BigAutoField(
                    auto_created=True, primary_key=True,
                    serialize=False, verbose_name='ID',
                )),
                ('slot_index', models.PositiveSmallIntegerField()),
                ('used_at', models.DateTimeField(blank=True, null=True)),
                ('staff', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='staff_message_rate_slots',
                    to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'verbose_name': 'Staff message rate limit slot',
                'verbose_name_plural': 'Staff message rate limit slots',
            },
        ),
        migrations.AddIndex(
            model_name='staffmessageratelimitslot',
            index=models.Index(
                fields=['staff', 'used_at'], name='msg_rate_staff_idx',
            ),
        ),
        migrations.AddConstraint(
            model_name='staffmessageratelimitslot',
            constraint=models.UniqueConstraint(
                fields=('staff', 'slot_index'),
                name='unique_staff_message_rate_slot',
            ),
        ),
    ]
