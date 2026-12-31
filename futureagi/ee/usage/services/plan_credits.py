"""What a usage event sent as AI credits costs the organization's plan.

Every sender names model cost at billing.yaml's rate. Plans sold before Pricing V2 pay
a markup on top, which only the usage consumer adds, when it books the event. Whatever
limits spending or shows a price ahead of the event asks here, so both count the amount
that is billed. An event itself is always sent with the sender's own amount.
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def billed_credits(
    org_id: Any,
    credits: float,
    event_type: str = "",
    properties: dict[str, Any] | None = None,
) -> float:
    """The AI credits the consumer books for an event of ``credits``.

    ``properties`` are the event's: the consumer reads the model cost from
    ``raw_cost_usd``, and an event without one bills as sent. Without Cloud billing
    nothing is added. A plan that can't be read adds nothing either, so a charge is
    still counted.
    """
    if not org_id:
        return credits
    try:
        from ee.cloud.billing.consumer import _legacy_plan_credits, _org_uses_v2_first
    except ModuleNotFoundError as exc:
        if exc.name not in {
            "ee.cloud",
            "ee.cloud.billing",
            "ee.cloud.billing.consumer",
        }:
            raise
        return credits
    try:
        if _org_uses_v2_first(str(org_id)):
            return credits
    except Exception:  # noqa: BLE001 - the plan lookup must not lose the amount
        logger.warning("billed_credits_plan_unread", org_id=str(org_id), exc_info=True)
        return credits
    billed: float = _legacy_plan_credits(float(credits), event_type, properties or {})
    return billed
