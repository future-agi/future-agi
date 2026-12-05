"""Rollout switch for building evaluators from their saved version."""

from django.conf import settings

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"


def build_from_version_enabled() -> bool:
    """Return whether evaluators build from their resolved saved version."""
    return getattr(settings, SETTING_NAME, 0) == 1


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
