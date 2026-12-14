"""Compatibility alias for the cloud data-retention tasks.

Aliasing the module instead of copying exports ensures patches through either
the legacy or canonical path affect the same module globals. When the private
``ee.cloud`` package is not installed (for example in open/self-hosted builds),
degrade explicitly with a warning instead of failing with an unhandled import
error.
"""

from __future__ import annotations

import sys
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

RETENTION_TASKS_AVAILABLE: bool = False
soft_delete_expired_data: Any = None
hard_delete_expired_data: Any = None


def _is_missing_ee_cloud(exc: ModuleNotFoundError) -> bool:
    missing = exc.name or ""
    return missing == "ee.cloud" or missing.startswith("ee.cloud.")


try:
    from ee.cloud.tasks import retention as _retention
except ModuleNotFoundError as exc:
    if not _is_missing_ee_cloud(exc):
        raise
    logger.warning(
        "retention_tasks_unavailable",
        missing_module=exc.name,
        detail=(
            "ee.cloud.tasks.retention is not installed; automatic retention "
            "deletion did not run and will remain disabled until ee-billing-v2 "
            "is mounted at futureagi/ee/cloud."
        ),
    )
else:
    RETENTION_TASKS_AVAILABLE = True
    sys.modules[__name__] = _retention
