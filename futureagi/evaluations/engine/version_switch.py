"""Rollout switch for building evaluators from their saved version."""

from collections.abc import Callable
from typing import Any, TypeVar

from django.conf import settings

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"
_T = TypeVar("_T")


def build_from_version_enabled() -> bool:
    """Return whether evaluators build from their resolved saved version."""
    return getattr(settings, SETTING_NAME, 0) == 1


def resolve_version_for_tracking(
    lookup: Callable[[], _T],
    *,
    path: str,
    pinned: bool = False,
    log_failure: bool = True,
    on_failure: Callable[[], None] | None = None,
    **log_context: Any,
) -> _T | None:
    """Run a version lookup used for tracking/stamping.

    When building from saved versions is enabled, or the metric is ``pinned``,
    failures propagate loudly so a run never falls back to the live row
    silently. Otherwise they log ``version_tracking_failed``, call
    ``on_failure`` and return ``None`` so the run continues without a version
    stamp. ``log_failure=False`` is for a row whose batch already logged it.
    """
    if pinned or build_from_version_enabled():
        return lookup()
    try:
        return lookup()
    except Exception:  # noqa: BLE001 - version stamp is best-effort while switch is off
        if on_failure is not None:
            on_failure()
        if log_failure:
            import structlog

            structlog.get_logger(__name__).warning(
                "version_tracking_failed",
                path=path,
                exc_info=True,
                **log_context,
            )
        return None


def log_eval_version_switch_state(log=None) -> bool:
    """Emit one startup log line recording the rollout switch state."""
    import structlog

    enabled = build_from_version_enabled()
    target_log = log if log is not None else structlog.get_logger(__name__)
    target_log.info(
        "eval_build_from_version_startup",
        setting=SETTING_NAME,
        enabled=enabled,
        state="on" if enabled else "off",
    )
    return enabled
