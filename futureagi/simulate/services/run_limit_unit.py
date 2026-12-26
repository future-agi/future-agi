"""The unit a web page counts a run's credit limit or an Epoch's budget in."""

from __future__ import annotations

from typing import Any

from rest_framework import status

from simulate.services import harness_usage
from simulate.services.hosted_harness import HostedHarnessError

# Sent by the web app with every limit it saves and every Epoch budget it asks
# for (frontend/src/utils/axios.js).
CREDIT_UNIT_HEADER = "X-FI-Credit-Unit"
DOLLAR_CREDIT_UNIT = "usd_1"


def refuse_limit_from_outdated_page(request: Any, max_credits: Any) -> None:
    """Refuse a limit typed in a page loaded before a credit became $1.00.

    Such a page still counts 100 credits per dollar, so its limit would allow
    100 times the amount it showed. A browser sends ``Origin`` with every write
    and the current page names its unit, so a limit with an ``Origin`` and no
    unit comes from an earlier page. API callers send no ``Origin``. Without
    cloud billing every limit is refused for its own reason.
    """
    if max_credits is None or not request.headers.get("Origin"):
        return
    if request.headers.get(CREDIT_UNIT_HEADER) == DOLLAR_CREDIT_UNIT:
        return
    if not harness_usage.is_cloud_billing_active():
        return
    raise HostedHarnessError(
        "run_limit_page_outdated",
        "Credits are now worth $1.00 each and this page still counts 100 per "
        "dollar. Reload the page, then set the limit again.",
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
    )


def refuse_budget_from_outdated_page(request: Any, budget_credits: Any) -> None:
    """Refuse an Epoch budget from such a page, as a run limit is refused.

    With or without cloud billing: a self-hosted Epoch is held to its budget too.
    """
    if budget_credits is None or not request.headers.get("Origin"):
        return
    if request.headers.get(CREDIT_UNIT_HEADER) == DOLLAR_CREDIT_UNIT:
        return
    raise HostedHarnessError(
        "fix_budget_page_outdated",
        "Credits are now worth $1.00 each and this page still counts 100 per "
        "dollar. Reload the page, then set the budget again.",
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
    )
