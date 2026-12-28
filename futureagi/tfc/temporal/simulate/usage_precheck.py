"""The usage check the simulate activities run before they generate data.

One synchronous helper holds the whole check: closing stale connections,
finding the organization, calling the usage check and reading its answer. The
usage check reads Postgres when its cache is cold, so an activity that runs it
inside an ``async def`` hands this helper to a worker thread (``otel_sync_to_async``
with ``thread_sensitive=False``); the plain functions the activities already hand
to a thread call it directly.

Nothing here hides an error from the check. A fault in the code or its
configuration leaves the helper as it is. An outage of a store the check reads
(Redis, Postgres) leaves it as ``UsageCheckUnavailable``, with the store's own
error as its cause, so a caller can tell "the check could not run" from any other
failure. What the caller does with it is up to the caller: an activity that lets
it leave is retried by Temporal under its workflow's retry policy, and one that
turns every error into a FAILED result stays FAILED. The only thing caught is a
missing enterprise module, which means there is no limit to check.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from django.conf import settings
from django.db import InterfaceError, OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = structlog.get_logger(__name__)

# The stores the check reads: Redis (its cache and quota counters) and Postgres.
_STORE_OUTAGES = (
    RedisConnectionError,
    RedisTimeoutError,
    OperationalError,
    InterfaceError,
)


# The enterprise modules the check imports.
_EE_MODULES = ("ee.usage.schemas.event_types", "ee.usage.services.metering")


def _is_ee_module_missing(exc: ModuleNotFoundError) -> bool:
    """True when the module that could not be found is one of the enterprise modules
    above, or one of their parents. A dependency that a present module imports and
    cannot find is a broken install and must not read as "no enterprise code"."""
    name = exc.name
    return bool(name) and any(
        module == name or module.startswith(f"{name}.") for module in _EE_MODULES
    )


class UsageCheckUnavailable(Exception):
    """The usage check could not run because a store it reads is unavailable."""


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
    try:
        organization_id = organization() if callable(organization) else organization
        if not organization_id:
            logger.warning("usage_check_skipped_no_org_id", activity=activity)
            return ALLOWED
        organization_id = str(organization_id)

        try:
            from ee.usage.schemas.event_types import BillingEventType
            from ee.usage.services.metering import check_usage
        except ModuleNotFoundError as exc:
            if not _is_ee_module_missing(exc):
                # A dependency of the enterprise code is broken: not "no ee".
                raise
            # No enterprise code in this install: there is no limit to check.
            logger.info(
                "usage_check_skipped_no_ee",
                activity=activity,
                organization_id=organization_id,
            )
            return ALLOWED

        result = check_usage(
            organization_id, BillingEventType.SYNTHETIC_DATA_GENERATION
        )

        if result.allowed:
            return ALLOWED

        reason = result.reason or "Usage limit exceeded"
        if observe:
            logger.warning(
                "usage_precheck_would_refuse",
                activity=activity,
                organization_id=organization_id,
                error_code=getattr(result, "error_code", ""),
                dimension=getattr(result, "dimension", ""),
                reason=reason,
            )
            return ALLOWED
        return UsageDecision(allowed=False, reason=reason)
    except _STORE_OUTAGES as exc:
        raise UsageCheckUnavailable(
            f"The usage check could not run for {activity}: {exc}"
        ) from exc
    finally:
        # Under CONN_MAX_AGE = 0 the worker thread would keep its connection open.
        close_old_connections()


def observe_new_sites() -> bool:
    """True while the enforce setting is off: calls that pass ``observe=`` only log."""
    return not getattr(settings, "SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES", False)
