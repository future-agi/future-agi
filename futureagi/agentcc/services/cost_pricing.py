"""Shared classification helpers for priced vs. unpriced gateway request logs.

A request log is considered unpriced only when the gateway recorded
``metadata["cost_source"] == "unpriced"`` and the recorded cost is zero (or
missing). Logs with any other cost source (such as ``"catalogue"``,
``"org_custom"``, or ``"provider_reported"``) or a non-zero cost are treated
as priced, including genuinely free ($0) models.

A log that waits for its cost (``metadata["cost_pending"]``) is neither: its
cost comes later, in an entry of its own.
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from django.db.models import Case, DecimalField, F, Q, Value, When

COST_SOURCE_UNPRICED = "unpriced"

# Set on the log of a request whose cost is not known yet. Only ingestion writes it.
COST_PENDING = "cost_pending"

_COST_PENDING_LOG_Q = Q(metadata__isnull=False) & Q(
    metadata__contains={COST_PENDING: True}
)
_NO_PRICE_LOG_Q = (
    Q(metadata__isnull=False)
    & Q(metadata__contains={"cost_source": COST_SOURCE_UNPRICED})
    & (Q(cost=Decimal("0")) | Q(cost__isnull=True))
)
_COST_UNKNOWN_LOG_Q = _NO_PRICE_LOG_Q | _COST_PENDING_LOG_Q
UNPRICED_LOG_Q = _NO_PRICE_LOG_Q & ~_COST_PENDING_LOG_Q
PRICED_LOG_Q = ~_COST_UNKNOWN_LOG_Q

# The gateway had no price, and log ingestion priced the request from the
# control plane's own catalogue. Its cost counts as spend but is an estimate:
# gateway budgets did not see it.
ESTIMATED_COST_LOG_Q = Q(metadata__contains={"cost_source": COST_SOURCE_UNPRICED}) & Q(
    cost__gt=Decimal("0")
)


def log_cost_source(log: Any) -> str:
    """Return the recorded ``metadata["cost_source"]`` string, or ``""``."""
    metadata = getattr(log, "metadata", None)
    if not isinstance(metadata, dict):
        return ""
    source = metadata.get("cost_source")
    return source if isinstance(source, str) else ""


def waits_for_cost(entry: Any) -> bool:
    """Whether the cost of an entry's request is not known yet and comes later."""
    return isinstance(entry, dict) and entry.get("cost_pending") is True


def _is_cost_pending_log(log: Any) -> bool:
    metadata = getattr(log, "metadata", None)
    return isinstance(metadata, dict) and metadata.get(COST_PENDING) is True


def is_unpriced_log(log: Any) -> bool:
    """Return True when ``log`` is tagged unpriced with zero or missing cost."""
    return not _is_cost_pending_log(log) and is_unpriced(
        log_cost_source(log), getattr(log, "cost", None)
    )


def is_cost_unknown_log(log: Any) -> bool:
    """Return True when ``log`` is unpriced or still waits for its cost."""
    return _is_cost_pending_log(log) or is_unpriced_log(log)


def is_unpriced(cost_source: Any, cost: Any) -> bool:
    """Return True when nothing priced a request: its cost is unknown, not 0."""
    if cost_source != COST_SOURCE_UNPRICED:
        return False
    if cost is None or cost == "":
        return True
    try:
        return Decimal(str(cost)) == 0
    except (InvalidOperation, ValueError, TypeError):
        return False


def effective_cost_expression() -> Case:
    """SQL expression mapping logs without a known cost to NULL, others to ``cost``."""
    return Case(
        When(
            _COST_UNKNOWN_LOG_Q,
            then=Value(
                None,
                output_field=DecimalField(max_digits=12, decimal_places=6),
            ),
        ),
        default=F("cost"),
        output_field=DecimalField(max_digits=12, decimal_places=6),
    )


def priced_total_or_none(
    total_cost: Decimal | None,
    priced_count: int,
    unpriced_count: int,
) -> Decimal | None:
    """Return priced spend, ``None`` if only unpriced logs exist, or ``0`` if empty."""
    if priced_count == 0 and unpriced_count > 0:
        return None
    return total_cost if total_cost is not None else Decimal("0")
