"""Compatibility alias for the optional cloud data-retention tasks.

Cloud deployments retain the module alias so patches through either the legacy
or canonical path affect the same module globals. Open/self-hosted builds do
not ship ``ee.cloud``; they import safely and expose unavailable task
sentinels so callers can report that deletion is not running.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

import structlog

logger = structlog.get_logger(__name__)

RETENTION_DELETION_AVAILABLE = False
soft_delete_expired_data: Callable[[], dict[str, dict[str, int]]] | None = None
hard_delete_expired_data: Callable[[], dict[str, int]] | None = None

try:
    from ee.cloud.tasks import retention as _retention
except ModuleNotFoundError as exc:
    if exc.name not in {
        "ee.cloud",
        "ee.cloud.tasks",
        "ee.cloud.tasks.retention",
    }:
        raise
    _retention = None

if _retention is not None:
    sys.modules[__name__] = _retention
else:
    logger.warning(
        "retention_tasks_unavailable",
        dependency="ee.cloud.tasks.retention",
        detail=(
            "Optional cloud retention package is not installed; scheduled trace "
            "and plan-window retention deletion will not run. Other daily jobs "
            "apply the retention windows an organization chose for eval results, "
            "simulation recordings and gateway logs."
        ),
    )

__all__ = [
    "RETENTION_DELETION_AVAILABLE",
    "hard_delete_expired_data",
    "soft_delete_expired_data",
]
