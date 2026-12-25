# Generated manually for Phase 7 Step 2 reliability corrections.
#
# Adds the ``first_dispatch_at`` nullable DateTimeField to
# StaffReplyNotification.
#
# This field is set exactly once — atomically when the row is first claimed
# and status transitions to 'sending'.  It is never overwritten on subsequent
# retry claims.
#
# It serves as the anchor for the Resend idempotency-window check in
# recover_stale_notifications(): Resend's 24-hour key-retention period starts
# at the moment of first submission, not at the most recent attempt, so
# last_attempt_at would advance with each retry and never expire.  Using
# first_dispatch_at ensures the window is measured from first possible
# provider contact.
#
# Rows already in 'sending' before this migration have NULL for this field;
# recover_stale_notifications() treats NULL conservatively by moving those
# rows to needs_review rather than assuming the window is still valid.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('messaging', '0005_staffreplynotification_needs_review'),
    ]

    operations = [
        migrations.AddField(
            model_name='staffreplynotification',
            name='first_dispatch_at',
            field=models.DateTimeField(
                blank=True,
                null=True,
                help_text=(
                    'Timestamp of the first claim that set status to sending. '
                    'Written once, never overwritten on retry. '
                    "Used as the anchor for the Resend idempotency-window "
                    "check: the window is measured from this timestamp, not "
                    "from the most recent attempt, because Resend's 24-hour "
                    "key retention period starts at first submission."
                ),
            ),
        ),
    ]
