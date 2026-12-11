"""Self-hosted opt-in policy for ApiCall evals and API dataset columns.

By default, both paths call only public addresses. A self-hosted operator can
set ``API_CALL_ALLOW_PRIVATE_URLS=true`` (or ``1`` / ``t``) to allow private
and LAN addresses (``IPClass.PRIVATE``). Managed cloud deployments always
ignore the setting, and loopback, link-local, cloud metadata, multicast, and
unspecified targets stay refused regardless.
"""

from __future__ import annotations

import os

from tfc.ee_loader import has_ee, is_cloud_env
from tfc.utils.ssrf_guard import METADATA_HOSTNAMES

ALLOW_PRIVATE_API_CALL_URLS_ENV = "API_CALL_ALLOW_PRIVATE_URLS"
_TRUTHY_VALUES = frozenset({"1", "t", "true"})


def _django_settings_cloud() -> tuple[bool, bool]:
    """Return ``(configured, is_cloud)`` from Django settings when available."""
    try:
        from django.conf import settings
    except ImportError:
        return (False, False)
    if not settings.configured:
        return (False, False)
    deployment = str(getattr(settings, "CLOUD_DEPLOYMENT", "") or "")
    return (True, is_cloud_env(deployment))


def _deployment_mode_is_cloud() -> bool:
    """Return ``DeploymentMode.is_cloud()`` when the EE package is installed."""
    if not has_ee("ee.usage"):
        return False
    try:
        from ee.usage.deployment import DeploymentMode
    except ImportError:
        return False
    return bool(DeploymentMode.is_cloud())


def is_managed_cloud_deployment() -> bool:
    """True when this process runs on a managed cloud deployment.

    Checks ``CLOUD_DEPLOYMENT`` from the environment, Django ``settings`` (when
    configured), and ``ee.usage.deployment.DeploymentMode.is_cloud()`` (when
    Django is configured and the EE deployment module is present).
    """
    if is_cloud_env():
        return True
    configured, settings_cloud = _django_settings_cloud()
    if settings_cloud:
        return True
    return configured and _deployment_mode_is_cloud()


def private_api_call_urls_allowed() -> bool:
    """Whether ApiCall evals and API dataset columns may call private addresses.

    Off by default. Enabled only when ``API_CALL_ALLOW_PRIVATE_URLS`` is set
    to a truthy value (``1``, ``t``, ``true``) on a self-hosted deployment.
    Managed cloud deployments always return ``False``.
    """
    raw = os.environ.get(ALLOW_PRIVATE_API_CALL_URLS_ENV, "").strip().lower()
    if raw not in _TRUTHY_VALUES:
        return False
    return not is_managed_cloud_deployment()


def is_always_refused_hostname(host: str) -> bool:
    """True when ``host`` names a metadata service or localhost.

    These hostnames stay refused even when private/LAN addresses are enabled.
    """
    name = host.rstrip(".").lower()
    if not name:
        return False
    if not name.isascii():
        try:
            name = name.encode("idna").decode("ascii").rstrip(".").lower()
        except UnicodeError:
            return False
    return (
        name in METADATA_HOSTNAMES
        or name == "localhost"
        or name.endswith(".localhost")
    )
