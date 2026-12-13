"""Compatibility alias for the cloud data-retention tasks.

When ``ee.cloud.tasks.retention`` is installed (cloud deployments), aliasing
the module instead of copying exports ensures patches through either the legacy
or canonical path affect the same module globals.

In OSS / self-hosted builds without the optional ``ee.cloud`` package, importing
this module remains safe (no unguarded ``ModuleNotFoundError``), logs a warning
that scheduled retention deletion will not run, and exposes ``None`` callables
so Temporal schedule wrappers skip cleanly.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

import structlog

logger = structlog.get_logger(__name__)

RETENTION_DELETION_AVAILABLE: bool = False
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
            "Optional cloud retention package is not installed; "
            "scheduled retention deletion will not run."
        ),
    )

__all__ = [
    "RETENTION_DELETION_AVAILABLE",
    "hard_delete_expired_data",
    "soft_delete_expired_data",
]
