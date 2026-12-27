"""Whether the nightly retention jobs delete data or only count what they would delete.

Deleted data does not come back, so an update never begins to delete by itself. A person
who runs the installation turns it on with ``RETENTION_DELETES_DATA``, after a look at
``python manage.py retention_report``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar

import structlog
from django.apps import apps
from django.conf import settings
from django.db import (
    DEFAULT_DB_ALIAS,
    OperationalError,
    connections,
    transaction,
)
from django.db.models import Count, Min, Q

logger = structlog.get_logger(__name__)

# A count reads whole ranges of large tables. It is given up before it is a burden.
COUNT_LIMIT_MS = 60_000
_QUERY_CANCELED = "57014"

T = TypeVar("T")


def runs_cloud() -> bool:
    return apps.is_installed("ee.cloud.control_plane")


def retention_deletes(*, entered: bool = False) -> bool:
    """Whether expired data may be deleted for good.

    ``entered``: somebody typed these days into the gateway settings and saved them. On a
    server of one's own that is the word of the people who run it, so such days delete
    there while the switch is not set. On Cloud a customer types them.
    """
    switch: bool | None = settings.RETENTION_DELETES_DATA
    if switch is not None:
        return switch
    return entered and not runs_cloud()


@dataclass(frozen=True)
class Expired:
    """What a job finds past the ``days`` of one organization."""

    organization_id: str
    data: str
    days: int
    # None when the count was given up.
    rows: int | None
    oldest: datetime | None
    # Beside ``rows``: hidden from the customer already. No job deletes these.
    hidden: int | None


def in_time(items: Iterable[T]) -> Iterator[T]:
    """``items`` for a count of many short statements, until they take too long
    together. ``within_limit`` then gives the count up."""
    end = time.monotonic() + COUNT_LIMIT_MS / 1000
    for item in items:
        if time.monotonic() > end:
            raise TimeoutError
        yield item


def within_limit(count: Callable[[], T], using: str = DEFAULT_DB_ALIAS) -> T | None:
    """``count()``, or None when one of its statements, or a loop of it that goes
    through ``in_time``, takes too long."""
    try:
        with transaction.atomic(using=using):
            with connections[using].cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = %s", [COUNT_LIMIT_MS])
            return count()
    except TimeoutError:
        return None
    except OperationalError as exc:
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code != _QUERY_CANCELED:
            raise
        return None


def count_expired(model: Any, condition: Q, date: Any) -> dict[str, Any]:
    """``rows``, ``hidden`` and ``oldest`` (by ``date``) of the rows that match."""
    found = model._base_manager.filter(condition).order_by()
    can_be_hidden = any(field.name == "deleted" for field in model._meta.fields)
    shown = Q(deleted=False) if can_be_hidden else ~Q(pk=None)
    counted: dict[str, Any] | None = within_limit(
        lambda: found.aggregate(
            rows=Count("pk", filter=shown),
            hidden=Count("pk", filter=~shown),
            oldest=Min(date, filter=shown),
        ),
        found.db,
    )
    return counted or {"rows": None, "hidden": None, "oldest": None}


def log_would_delete(expired: Expired) -> None:
    """The nightly record of what was counted in place of a deletion."""
    if expired.rows == 0:
        return
    logger.info(
        "retention_would_delete",
        org_id=expired.organization_id,
        data=expired.data,
        days=expired.days,
        rows=expired.rows,
        oldest=expired.oldest.isoformat() if expired.oldest else None,
        already_hidden=expired.hidden,
    )
