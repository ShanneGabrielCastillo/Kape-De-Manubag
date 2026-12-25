# Generated manually for Phase 7 Step 2 reliability corrections.
#
# Adds the ``needs_review`` terminal status to StaffReplyNotification.
#
# ``needs_review`` records require manual investigation: the application
# cannot determine whether the original Resend request was accepted before
# the process crashed, so automatic retry could deliver a duplicate email.
# They are never automatically retried by the management command.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('messaging', '0004_staffreplynotification_and_more'),
    ]

    operations = [
        # Widen the status column from max_length=10 to max_length=12 so
        # 'needs_review' (12 characters) fits.  Django's CharField maps to
        # VARCHAR on most backends; altering the length is safe and
        # non-destructive.
        migrations.AlterField(
            model_name='staffreplynotification',
            name='status',
            field=models.CharField(
                choices=[
                    ('pending', 'Pending'),
                    ('sending', 'Sending'),
                    ('sent', 'Sent'),
                    ('failed', 'Failed'),
                    ('skipped', 'Skipped'),
                    ('needs_review', 'Needs review'),
                ],
                default='pending',
                max_length=12,
            ),
        ),
        # Remove the old check constraint that did not include 'needs_review'.
        migrations.RemoveConstraint(
            model_name='staffreplynotification',
            name='msg_notify_valid_status',
        ),
        # Add the updated check constraint that includes all six values.
        migrations.AddConstraint(
            model_name='staffreplynotification',
            constraint=models.CheckConstraint(
                check=models.Q(status__in=[
                    'pending', 'sending', 'sent', 'failed', 'skipped',
                    'needs_review',
                ]),
                name='msg_notify_valid_status',
            ),
        ),
    ]
