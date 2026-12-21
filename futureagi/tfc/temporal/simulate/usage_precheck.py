"""The usage check the simulate activities run before they generate data.

One synchronous helper holds the whole check: closing stale connections,
finding the organization, calling the usage check and reading its answer. The
usage check reads Postgres when its cache is cold, so an activity that runs it
inside an ``async def`` hands this helper to a worker thread (``otel_sync_to_async``
with ``thread_sensitive=False``); the plain functions the activities already hand
to a thread call it directly.

Nothing here catches broadly. A fault in the code or its configuration leaves the
helper and fails the activity where someone will see it. Only the named
infrastructure errors below let a run go on, and each is logged as an error.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from django.conf import settings
from django.db import InterfaceError, OperationalError
from redis.exceptions import RedisError

logger = structlog.get_logger(__name__)

# A store the usage check reads is down: Redis (counters, caches) or Postgres
# (the plan, the balance, on a cold cache). These let a run through, logged.
INFRASTRUCTURE_ERRORS = (RedisError, OperationalError, InterfaceError)


@dataclass(frozen=True)
class UsageDecision:
    """What the caller acts on: go on, or stop with this reason."""

    allowed: bool
    reason: str = ""


ALLOWED = UsageDecision(allowed=True)


def check_synthetic_data_usage(
    activity: str,
    organization: str | uuid.UUID | Callable[[], str | uuid.UUID | None] | None,
    *,
    observe: bool = False,
) -> UsageDecision:
    """Run the usage check for one activity.

    ``organization`` is the organization id, or a function that finds it (it runs
    here, so a lookup that needs the database is allowed on a worker thread; a
    lookup that finds nothing is not hidden: its error leaves the helper).
    With ``observe`` a refusal is logged as ``usage_precheck_would_refuse`` and the
    run goes on.
    """
    # Looked up here, as the activities do, so a test can replace it.
    from django.db import close_old_connections

    close_old_connections()

    organization_id = organization() if callable(organization) else organization
    if not organization_id:
        logger.warning("usage_check_skipped_no_org_id", activity=activity)
        return ALLOWED
    organization_id = str(organization_id)

    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.metering import check_usage
    except ImportError:
        # No enterprise code in this install: there is no limit to check.
        logger.info(
            "usage_check_skipped_no_ee",
            activity=activity,
            organization_id=organization_id,
        )
        return ALLOWED

    try:
        result = check_usage(
            organization_id, BillingEventType.SYNTHETIC_DATA_GENERATION
        )
    except INFRASTRUCTURE_ERRORS:
        logger.error(
            "usage_precheck_infrastructure_error",
            activity=activity,
            organization_id=organization_id,
            exc_info=True,
        )
        return ALLOWED

    if result.allowed:
        return ALLOWED

    reason = result.reason or "Usage limit exceeded"
    if observe:
        logger.warning(
            "usage_precheck_would_refuse",
            activity=activity,
            organization_id=organization_id,
            error_code=getattr(result, "error_code", ""),
            reason=reason,
        )
        return ALLOWED
    return UsageDecision(allowed=False, reason=reason)


def observe_new_sites() -> bool:
    """True while the sites newly covered by this helper only log a refusal."""
    return not getattr(settings, "SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES", False)
