"""
Finance service functions.

fill_missing_finance_records() creates DailyFinance rows for missed past days.
Auto-generated records are UNVERIFIED: every cashier input is stored as NULL
(unknown), never as an invented zero. The page flags them for cashier review.

get_previous_retained_coins_info() is read-only. It returns the suggested
Previous Retained Coins from the latest earlier record and a mismatch warning
when the stored snapshot differs. It never changes stored snapshots.
"""

import datetime
import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


def get_previous_retained_coins_info(selected_date, stored_value=None,
                                    has_existing_record=False):
    """
    Return a dict describing the Previous Retained Coins suggestion and
    any mismatch with a stored snapshot.

    Mismatch checks only run when ``has_existing_record`` is True. A new
    record has no stored snapshot to compare, so it never reports a mismatch.

    Keys:
      prior               — latest earlier DailyFinance row or None
      prior_date          — date of that row or None
      suggested           — its retained_coins (Decimal or None)
      source              — human-readable source label
      is_verified         — True only when the prior row has a numeric value
      has_existing_record — True when the selected date already has a record
      mismatch            — True when a stored snapshot differs from suggested
      mismatch_message    — warning text or None
    """
    from apps.finance.models import DailyFinance

    prior = (
        DailyFinance.objects
        .filter(date__lt=selected_date)
        .order_by('-date')
        .first()
    )
    mismatch = False
    mismatch_message = None

    if prior is None:
        prior_date = None
        suggested = None
        source = "No previous record found"
        is_verified = False
    elif prior.retained_coins is None:
        prior_date = prior.date
        suggested = None
        source = f"Previous record ({prior.date}) is not verified"
        is_verified = False
    else:
        prior_date = prior.date
        suggested = prior.retained_coins
        source = f"From {prior.date}"
        is_verified = True

    if has_existing_record:
        if stored_value is not None and suggested is not None and stored_value != suggested:
            mismatch = True
            mismatch_message = (
                f"Stored Previous Retained Coins (₱{stored_value:.2f}) differs from "
                f"{prior_date} Retained Coins (₱{suggested:.2f}). "
                "The stored snapshot was not changed automatically."
            )
        elif stored_value is None and suggested is not None and prior is not None:
            mismatch = True
            mismatch_message = (
                f"Stored Previous Retained Coins is not verified. "
                f"{prior_date} Retained Coins is ₱{suggested:.2f}. "
                "Review this value before saving."
            )
        elif stored_value is not None and prior is not None and prior.retained_coins is None:
            mismatch = True
            mismatch_message = (
                f"Previous record ({prior_date}) Retained Coins is not verified. "
                f"Stored value ₱{stored_value:.2f} is kept as saved."
            )
        elif stored_value is None and prior is not None and prior.retained_coins is None:
            mismatch = True
            mismatch_message = (
                f"Previous record ({prior_date}) Retained Coins is not verified. "
                "Enter the counted amount to verify."
            )

    return {
        'prior': prior,
        'prior_date': prior_date,
        'suggested': suggested,
        'source': source,
        'is_verified': is_verified,
        'has_existing_record': has_existing_record,
        'mismatch': mismatch,
        'mismatch_message': mismatch_message,
    }


def fill_missing_finance_records(up_to_date=None):
    """
    Create DailyFinance records for any past dates (up to and including
    ``up_to_date``) that have no record yet.

    Auto-generated records store NULL for every cashier input:
      previous_retained_coins = prior record's retained_coins (may be NULL)
      additional_starting_cash, expenses, cash_advance, floating_cash,
      retained_coins = NULL
      is_auto_generated = True, prepared_by = None
    No cash amount is invented or assumed.

    Returns the list of dates for which new records were created.
    """
    from apps.finance.models import DailyFinance

    if up_to_date is None:
        up_to_date = timezone.localdate() - datetime.timedelta(days=1)

    earliest = (
        DailyFinance.objects
        .order_by('date')
        .values_list('date', flat=True)
        .first()
    )
    if earliest is None:
        return []

    scan_from = earliest
    if scan_from > up_to_date:
        return []

    existing_dates = set(
        DailyFinance.objects
        .filter(date__gte=scan_from, date__lte=up_to_date)
        .values_list('date', flat=True)
    )

    missing_dates = []
    current = scan_from
    while current <= up_to_date:
        if current not in existing_dates:
            missing_dates.append(current)
        current += datetime.timedelta(days=1)

    if not missing_dates:
        return []

    created = []

    for missing_date in missing_dates:
        prior = (
            DailyFinance.objects
            .filter(date__lt=missing_date)
            .order_by('-date')
            .first()
        )
        previous_retained_coins = prior.retained_coins if prior else None

        try:
            with transaction.atomic():
                DailyFinance.objects.create(
                    date=missing_date,
                    previous_retained_coins=previous_retained_coins,
                    additional_starting_cash=None,
                    expenses=None,
                    cash_advance=None,
                    floating_cash=None,
                    retained_coins=None,
                    expenses_notes="",
                    is_auto_generated=True,
                    prepared_by=None,
                )
            created.append(missing_date)
            logger.info("Auto-generated finance record for %s", missing_date)
        except IntegrityError:
            logger.debug(
                "fill_missing_finance_records: concurrent create for %s, skipping",
                missing_date,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "fill_missing_finance_records: failed to create record for %s",
                missing_date,
            )

    return created
