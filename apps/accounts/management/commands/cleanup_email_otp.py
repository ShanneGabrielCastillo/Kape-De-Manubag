"""Delete email OTP challenges older than the retention period.

Challenges are retained for 30 days by default before becoming eligible for
cleanup. Run manually or from a scheduled job:

    python manage.py cleanup_email_otp
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.accounts.models import EmailOTPChallenge


class Command(BaseCommand):
    help = 'Delete retained email OTP challenge records in batches.'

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
        days = int(getattr(
            settings, 'EMAIL_OTP_CHALLENGE_RETENTION_DAYS', 30,
        ))
        if days < 1:
            raise CommandError(
                'EMAIL_OTP_CHALLENGE_RETENTION_DAYS must be at least 1.',
            )
        cutoff = timezone.now() - timedelta(days=days)
        total = 0
        while True:
            ids = list(
                EmailOTPChallenge.objects
                .filter(created_at__lte=cutoff)
                .order_by('pk')
                .values_list('pk', flat=True)[:batch_size]
            )
            if not ids:
                break
            deleted, _detail = EmailOTPChallenge.objects.filter(
                pk__in=ids,
            ).delete()
            total += deleted
            if len(ids) < batch_size:
                break
        self.stdout.write(self.style.SUCCESS(
            f'Deleted {total} retained email OTP challenge record(s).'
        ))
