"""Startup check for per-process LocMemCache in multi-process deployments."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from tfc.ee_loader import is_cloud_env

LOCMEM_BACKEND = "django.core.cache.backends.locmem.LocMemCache"
_MULTI_PROCESS_ROLES = frozenset({"worker", "beat", "temporal-worker"})
_WEB_ROLES = frozenset({"", "backend", "web"})


def _parse_granian_workers(env: Mapping[str, str]) -> int:
    raw = (env.get("GRANIAN_WORKERS") or "").strip()
    if not raw:
        return 1
    try:
        return int(raw)
    except ValueError:
        return 1


def _is_multi_process_install(
    env: Mapping[str, str], cloud_deployment: str
) -> str | None:
    """Return a short reason string if this process runs in a multi-process install."""
    role = (env.get("SERVICE_TYPE") or "").strip().lower()
    if role in _MULTI_PROCESS_ROLES:
        return f"SERVICE_TYPE={role}"
    if role not in _WEB_ROLES:
        # One-shot roles (bootstrap, migrate, etc.) log nothing.
        return None
    if is_cloud_env(cloud_deployment):
        return f"CLOUD_DEPLOYMENT={str(cloud_deployment).strip()}"
    workers = _parse_granian_workers(env)
    if workers > 1:
        return f"GRANIAN_WORKERS={workers}"
    return None


def check_default_cache_setting(
    caches: Mapping[str, Mapping[str, Any]],
    cloud_deployment: str,
    logger: Any,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Log one startup warning when default cache is LocMemCache across processes.

    Returns True when the configuration is shared or single-process, and False
    when a warning is logged. Never raises: startup never stops.
    """
    default_cache = (caches or {}).get("default") or {}
    if default_cache.get("BACKEND") != LOCMEM_BACKEND:
        return True

    environ = os.environ if env is None else env
    reason = _is_multi_process_install(environ, cloud_deployment)
    if reason is None:
        return True

    logger.warning(
        "default_cache_locmem_multiprocess",
        reason=reason,
        detail=(
            "Default Django cache is per-process LocMemCache in a multi-process "
            "deployment; cache-backed state (prompt run results, rate limits, "
            "OAuth and sign-in state) is not shared between processes. Unset "
            "DJANGO_CACHE_BACKEND to use the shared Redis cache."
        ),
    )
    return False
