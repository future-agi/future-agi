"""Whether a calendar month's platform usage has been settled against the wallet.

Platform usage (Observe, evals, sandboxes and so on) is metered all month and
drawn from the wallet only when Future AGI Cloud closes the month, one debit
per organization, dimension and ``YYYY-MM``. Until then the ledger balance does
not show it. Whoever removes credit by date must ask here first, or the
customer pays cash for usage that the credit covered.

The close starts at 00:00 UTC on the 1st, is retried for an organization that
could not be closed, and can add usage that was stored late. It draws new
credits for a month:

- without a card plan, for ``CLOSE_WINDOW_DAYS`` days after the month;
- with one, while Stripe's invoice is a draft (an hour, three days at most by
  Stripe's setting) or while the organization is on the list of open months;
- never later than ``LAST_CLOSE_DAYS`` days after it: Stripe takes no older usage.

A self-hosted install has no month close, so there only the calendar counts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any

import structlog

from tfc.ee_loader import has_ee, is_cloud_env

logger = structlog.get_logger(__name__)

CLOSE_WINDOW_DAYS = 7
LAST_CLOSE_DAYS = 35

MONTH_NOT_OVER = "month_not_over"
CLOSE_WINDOW_OPEN = "close_window_open"
CLOSE_NOT_FINISHED = "close_not_finished"
ORGANIZATION_MONTH_OPEN = "organization_month_open"
CLOSE_STATE_UNKNOWN = "close_state_unknown"


def _open_months() -> Any | None:
    """The Cloud month close's own notes, or None on an install without one.

    Raises when this is Cloud and they cannot be loaded.
    """
    if not has_ee("ee.cloud") and not is_cloud_env():
        return None
    return import_module("ee.cloud.billing.open_months")


def month_end_covering(expires_at: datetime) -> datetime:
    """The first instant after the month that ``expires_at`` lets credit pay for.

    ``expires_at`` is exclusive: credit that ends on 1 February at 00:00 UTC
    covers January and nothing of February.
    """
    last = expires_at.astimezone(UTC) - timedelta(microseconds=1)
    first = last.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


def unsettled_reason(
    organization_id: Any, expires_at: datetime, *, now: datetime
) -> str | None:
    """Why usage before ``expires_at`` may still need its credit, or None.

    None means that no later close can draw wallet credit for that month. An
    unreadable answer is a reason too: credit kept too long costs little, and
    credit removed too early is charged to the customer.
    """
    month_end = month_end_covering(expires_at)
    if now < month_end:
        return MONTH_NOT_OVER
    if now < month_end + timedelta(days=CLOSE_WINDOW_DAYS):
        return CLOSE_WINDOW_OPEN
    # The close names a month by the one in which it runs.
    period = f"{month_end:%Y-%m}"
    try:
        open_months = _open_months()
        if open_months is None:
            return None
        waiting = {str(organization_id), open_months.ALL_DEVELOPER}
        if any(
            entry["org_id"] in waiting and entry["period"] <= period
            for entry in open_months.listed()
        ):
            return ORGANIZATION_MONTH_OPEN
        # The note of a finished run is kept for a limited time. It is not
        # needed once no close can draw credits for the month any more.
        if now < month_end + timedelta(
            days=LAST_CLOSE_DAYS
        ) and not open_months.is_finished(period):
            return CLOSE_NOT_FINISHED
    except Exception:
        logger.exception(
            "month_settlement_unreadable",
            org_id=str(organization_id),
            period=period,
        )
        return CLOSE_STATE_UNKNOWN
    return None
