from __future__ import annotations

import functools
import json
import os
import re
import tempfile
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

DEFAULT_INTERVAL_HOURS = 6
VALID_INTERVAL_HOURS = frozenset({1, 2, 3, 4, 6, 8, 12, 24})
DEFAULT_JITTER_SECONDS = 30 * 60
DEFAULT_EVENT_FLUSH_SECONDS = 60
BUFFER_FLUSH_BATCH_SIZE = 10
BUFFER_RETENTION_DAYS = 30
REGISTRATION_CLAIM_TIMEOUT_SECONDS = 10 * 60
# After a failed registration attempt (last_registration_error set), no new
# attempt starts until this long after it: caps retries at 1/hour.
REGISTRATION_RETRY_SECONDS = 60 * 60


_ON_VALUES = {"1", "true", "yes", "on"}
_OFF_VALUES = {"0", "false", "no", "off"}


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip().lower()


def telemetry_is_disabled() -> bool:
    """Whether deployment telemetry is off. Opt-in by default; any off signal wins.

    Off by default when unset. Any explicit off signal (DO_NOT_TRACK other than
    "0", FUTURE_AGI_TELEMETRY_DISABLED set to a truthy value, or
    FUTURE_AGI_ANALYTICS set to anything other than an on value) keeps telemetry
    disabled. Opt in explicitly with FUTURE_AGI_ANALYTICS=true (or 1/yes/on).
    When off, nothing is sent.
    """
    do_not_track = _env("DO_NOT_TRACK")
    if bool(do_not_track) and do_not_track != "0":
        return True

    disabled_flag = _env("FUTURE_AGI_TELEMETRY_DISABLED")
    if disabled_flag in _ON_VALUES:
        return True

    analytics = _env("FUTURE_AGI_ANALYTICS")
    if analytics:
        return analytics not in _ON_VALUES

    # Default off (opt-in): even FUTURE_AGI_TELEMETRY_DISABLED=false does not
    # implicitly opt in when FUTURE_AGI_ANALYTICS is unset.
    return True


def telemetry_shares_admin_emails() -> bool:
    """Opt-in: whether registration carries emails and domains of owner/admin
    and staff/superuser accounts. Off by default unless set to 1/true/yes/on."""
    return _env("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS") in _ON_VALUES


def get_telemetry_interval_hours() -> int:
    raw_value = os.getenv(
        "FUTURE_AGI_TELEMETRY_INTERVAL_HOURS",
        str(DEFAULT_INTERVAL_HOURS),
    )
    try:
        interval = int(raw_value)
    except (TypeError, ValueError):
        interval = 0

    if interval not in VALID_INTERVAL_HOURS:
        logger.warning(
            "deployment_telemetry_invalid_interval",
            configured_value=raw_value,
            fallback_hours=DEFAULT_INTERVAL_HOURS,
        )
        return DEFAULT_INTERVAL_HOURS
    return interval


def get_telemetry_jitter_seconds() -> int:
    raw_value = os.getenv(
        "FUTURE_AGI_TELEMETRY_JITTER_SECONDS",
        str(DEFAULT_JITTER_SECONDS),
    )
    try:
        jitter_seconds = int(raw_value)
    except (TypeError, ValueError):
        jitter_seconds = -1

    if jitter_seconds < 0:
        logger.warning(
            "deployment_telemetry_invalid_jitter",
            configured_value=raw_value,
            fallback_seconds=DEFAULT_JITTER_SECONDS,
        )
        return DEFAULT_JITTER_SECONDS
    return jitter_seconds


def get_event_flush_seconds() -> int:
    raw_value = os.getenv(
        "FUTURE_AGI_TELEMETRY_EVENT_FLUSH_SECONDS",
        str(DEFAULT_EVENT_FLUSH_SECONDS),
    )
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        value = 0
    if value < 30 or value > 900:
        logger.warning(
            "deployment_telemetry_invalid_event_flush_interval",
            configured_value=raw_value,
            fallback_seconds=DEFAULT_EVENT_FLUSH_SECONDS,
        )
        return DEFAULT_EVENT_FLUSH_SECONDS
    return value


def get_telemetry_url() -> str:
    configured = (os.getenv("FUTURE_AGI_TELEMETRY_URL") or "").strip()
    if not configured:
        return "https://api.futureagi.com"
    return configured.rstrip("/")


def get_telemetry_timeout_seconds() -> float:
    raw_value = os.getenv("FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS", "5")
    try:
        timeout = float(raw_value)
    except (TypeError, ValueError):
        logger.warning(
            "deployment_telemetry_invalid_timeout",
            configured_value=raw_value,
            fallback_seconds=5.0,
        )
        return 5.0
    if timeout <= 0:
        logger.warning(
            "deployment_telemetry_invalid_timeout",
            configured_value=raw_value,
            fallback_seconds=5.0,
        )
        return 5.0
    return timeout


def get_telemetry_buffer_dir() -> Path:
    configured = os.getenv("FUTURE_AGI_TELEMETRY_BUFFER_DIR")
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / "futureagi-deployment-telemetry"


def is_cloud_deployment() -> bool:
    """True iff this process is running as the managed cloud receiver.

    A half-installed EE (loader or ``DeploymentMode`` symbol missing) returns
    False so /telemetry/ stays unmounted and a self-hosted install still
    phones home rather than silently going dark.
    """
    try:
        from tfc.ee_loader import has_ee
    except (ImportError, AttributeError):
        logger.warning("deployment_telemetry_ee_detection_failed", exc_info=True)
        return False

    if not has_ee("ee.usage"):
        return False

    try:
        from ee.usage.deployment import DeploymentMode

        return DeploymentMode.is_cloud()
    except (ImportError, AttributeError):
        logger.warning("deployment_telemetry_mode_detection_failed", exc_info=True)
        return False


def is_self_hosted_deployment() -> bool:
    return not is_cloud_deployment()


# Values that name no release. The compose files pass
# ``FUTURE_AGI_VERSION=${FUTURE_AGI_VERSION:-unknown}`` and the image tag
# defaults to ``latest``, so either can shadow a real version baked into the
# image as SERVICE_VERSION or GIT_SHA.
_PLACEHOLDER_VERSIONS = frozenset({"", "unknown", "latest"})

# Installs that run straight from a source checkout (bare metal) set none of
# the variables above. They report the last release the checkout contains,
# marked as a source build: v<release>+source. A checkout is recognized only
# at the fixed root above this package (never searched for from the working
# directory), and only when that root holds .git and the release-please
# manifest; a manifest alone is not enough. Only reached when no variable
# names a real version: images bake SERVICE_VERSION, and they copy only
# futureagi/, so neither file is there anyway.
_RELEASE_MANIFEST_NAME = ".release-please-manifest.json"
_RELEASE_PART = r"(?:0|[1-9][0-9]{0,3})"
_RELEASE_VERSION = re.compile(rf"{_RELEASE_PART}\.{_RELEASE_PART}\.{_RELEASE_PART}")
_RELEASE_MANIFEST_MAX_BYTES = 4096
_PACKAGE_PATH = ("futureagi", "tfc", "deployment_telemetry", "config.py")


def _source_checkout_root() -> Path | None:
    here = Path(__file__).resolve()
    parents = here.parents
    if len(parents) <= 3:
        return None
    root = parents[3]
    if here.relative_to(root).parts != _PACKAGE_PATH:
        return None
    return root


_SOURCE_CHECKOUT_ROOT = _source_checkout_root()


@functools.lru_cache(maxsize=4)
def _source_checkout_version(root: Path | None) -> str | None:
    if root is None:
        return None
    try:
        if not (root / ".git").exists():
            return None
        with (root / _RELEASE_MANIFEST_NAME).open("rb") as handle:
            raw = handle.read(_RELEASE_MANIFEST_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _RELEASE_MANIFEST_MAX_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    value = data.get(".") if isinstance(data, dict) else None
    if not isinstance(value, str) or not _RELEASE_VERSION.fullmatch(value):
        return None
    return f"v{value}+source"


def get_version() -> str:
    candidates = [
        (os.getenv(name) or "").strip()
        for name in ("FUTURE_AGI_VERSION", "SERVICE_VERSION", "GIT_SHA")
    ]
    for value in candidates:
        if value.lower() not in _PLACEHOLDER_VERSIONS:
            return value
    source_version = _source_checkout_version(_SOURCE_CHECKOUT_ROOT)
    if source_version:
        return source_version
    return next((value for value in candidates if value), "unknown")


# Variables CI systems set. Marking these stacks lets the receiver and
# dashboards separate automated registrations from real installs.
_CI_ENV_VARS = ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL")


_FALSE_CI_VALUES = frozenset({"0", "false", "no", "off"})


def _running_in_ci() -> bool:
    for name in _CI_ENV_VARS:
        value = (os.getenv(name) or "").strip().lower()
        if value and value not in _FALSE_CI_VALUES:
            return True
    return False


# The compose files set FUTURE_AGI_DEPLOYMENT_TYPE=docker, so these two
# explicit values describe the stack's packaging, not an operator choice, and
# must not hide a CI run. Any other explicit value still wins.
_CI_OVERRIDABLE_TYPES = frozenset({"docker", "kubernetes"})


def detect_deployment_type() -> str:
    explicit = (os.getenv("FUTURE_AGI_DEPLOYMENT_TYPE") or "").strip()
    if explicit and not (
        explicit.lower() in _CI_OVERRIDABLE_TYPES and _running_in_ci()
    ):
        return explicit
    if _running_in_ci():
        return "ci"
    if os.getenv("KUBERNETES_SERVICE_HOST"):
        return "kubernetes"
    if os.path.exists("/.dockerenv"):
        return "docker"
    return "bare_metal"
