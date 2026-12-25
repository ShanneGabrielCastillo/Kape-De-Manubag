"""Retry pending, failed, and stale staff reply email notifications.

Manual usage:
    python manage.py retry_staff_reply_notifications
    python manage.py retry_staff_reply_notifications --batch-size 50

The batch size defaults to ``CHAT_NOTIFICATION_RETRY_BATCH_SIZE`` (100) and
can be overridden with ``--batch-size``.  Attempts are bounded by
``CHAT_NOTIFICATION_MAX_ATTEMPTS`` (default 5).  Stale ``sending`` claims older
than ``CHAT_NOTIFICATION_STALE_AFTER_SECONDS`` (default 600 seconds) are
recovered first:

- Claims younger than the Resend idempotency window
  (``CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS``, default 86 400 s / 24 h)
  are moved to ``failed`` and become eligible for automatic retry.
- Claims older than the idempotency window are moved to ``needs_review``
  and require manual investigation; the application cannot establish whether
  Resend accepted the original request, so automatic retry could deliver a
  duplicate email.

``needs_review`` rows are never retried by this command.  Output contains only
counts and never customer or message data.
"""
import logging

from django.core.management.base import BaseCommand, CommandError

from apps.messaging import notifications
from apps.messaging.models import StaffReplyNotification

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Retry eligible staff reply email notifications.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--batch-size',
            type=int,
            default=None,
            help=(
                'Maximum number of notifications to process in this run. '
                'Defaults to CHAT_NOTIFICATION_RETRY_BATCH_SIZE or 100.'
            ),
        )

    def handle(self, *args, **options):
        batch_size = options.get('batch_size')
        if batch_size is None:
            batch_size = notifications.retry_batch_size()
        if batch_size < 1:
            raise CommandError('--batch-size must be a positive integer.')

        recovery = notifications.recover_stale_notifications()
        recovered_failed = recovery.get('failed', 0)
        recovered_needs_review = recovery.get('needs_review', 0)

        ids = list(
            notifications.retryable_notifications()
            .order_by('created_at', 'pk')
            .values_list('pk', flat=True)[:batch_size]
        )

        sent = failed = skipped = needs_review = 0
        for notification_id in ids:
            try:
                outcome = notifications.dispatch_staff_reply_notification(
                    notification_id,
                )
            except Exception:
                logger.error(
                    'Staff reply notification retry failed: notification_id=%s',
                    notification_id,
                )
                outcome = 'failed'
            if outcome == 'sent':
                sent += 1
            elif outcome == 'failed':
                failed += 1
            elif outcome == 'skipped':
                skipped += 1
            elif outcome == 'needs_review':
                needs_review += 1

        processed = sent + failed + skipped + needs_review
        remaining = notifications.retryable_notifications().count()

        self.stdout.write(
            f'Recovered stale sending (failed): {recovered_failed}'
        )
        self.stdout.write(
            f'Recovered stale sending (needs_review): {recovered_needs_review}'
        )
        self.stdout.write(f'Processed: {processed}')
        self.stdout.write(f'Sent: {sent}')
        self.stdout.write(f'Failed: {failed}')
        self.stdout.write(f'Skipped: {skipped}')
        self.stdout.write(f'Needs review: {needs_review}')
        self.stdout.write(f'Remaining: {remaining}')
