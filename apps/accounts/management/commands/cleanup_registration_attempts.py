"""Delete expired registration-throttle counters in bounded batches.

Run manually when needed, or schedule it later with cron/Render Cron Jobs:

    python manage.py cleanup_registration_attempts

Only rows older than the active throttle window are removed. Active counters
are never deleted. No migration or background worker is required.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.accounts.registration_throttle import cleanup_expired_attempts


class Command(BaseCommand):
    help = 'Delete expired registration throttle records in batches.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--batch-size',
            type=int,
            default=500,
            help='Maximum rows deleted per batch (default: 500).',
        )

    def handle(self, *args, **options):
        batch_size = options['batch_size']
        if batch_size < 1:
            raise CommandError('--batch-size must be at least 1.')
        deleted = cleanup_expired_attempts(batch_size=batch_size)
        self.stdout.write(self.style.SUCCESS(
            f'Deleted {deleted} expired registration throttle record(s).'
        ))
