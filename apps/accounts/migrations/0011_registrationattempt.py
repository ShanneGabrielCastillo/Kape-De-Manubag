# Hand-written Phase 1 customer-account migration: creates ONLY the
# RegistrationAttempt throttle table. Deliberately does not bundle any other
# accounts model changes.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0010_customuser_unique_email_ci'),
    ]

    operations = [
        migrations.CreateModel(
            name='RegistrationAttempt',
            fields=[
                ('id', models.BigAutoField(
                    auto_created=True, primary_key=True, serialize=False,
                    verbose_name='ID')),
                ('scope', models.CharField(
                    choices=[('email', 'Email (keyed hash)'),
                             ('ip', 'IP address')],
                    max_length=10)),
                ('value', models.CharField(max_length=64)),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('last_attempt_at', models.DateTimeField()),
            ],
            options={
                'verbose_name': 'Registration attempt',
                'verbose_name_plural': 'Registration attempts',
                'constraints': [
                    models.UniqueConstraint(
                        fields=['scope', 'value'],
                        name='unique_registration_scope_value'),
                ],
            },
        ),
    ]
