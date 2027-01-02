"""Future AGI models always on for hosted/cloud organizations: one key that just
works, OpenRouter-style.

On hosted/cloud deployments (``AGENTCC_DEPLOYMENT_PROFILE=hosted``,
``CLOUD_DEPLOYMENT`` in ``US``/``EU``/``DEV``, or legacy
``AGENTCC_MANAGED_MODELS_ON_FOR_NEW_ORGS=true``), every organization — new or
existing — gets ``managed_models`` ``{"enabled": true}`` whenever the gateway
answers the org credits route (``GET /-/orgs/{org}/credits``).

On self-hosted / OSS deployments (none of the hosted/cloud indicators set, or
explicit ``AGENTCC_DEPLOYMENT_PROFILE=self-hosted``), this module is 100% inert:
it never probes the gateway and leaves ``managed_models`` at ``{}``.

Nothing is spent by default: with $0 balance, a managed call fails closed with
HTTP 402 ``managed_credits_exhausted`` ("Add credit on the Settings Billing
page"), and configured BYOK keys always take precedence.
"""

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from django.conf import settings as django_settings

from agentcc.models import AgentccOrgConfig
from agentcc.services.gateway_client import get_gateway_client
from agentcc.services.gateway_runtime import hosted_profile_from_env
from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

SETTING = "AGENTCC_MANAGED_MODELS_ON_FOR_NEW_ORGS"

# Kept for backward compatibility with existing callers/tests; hosted/cloud orgs
# are always enabled regardless of organization creation date.
DEFAULT_ON_FOR_ORGS_CREATED_FROM = datetime(2026, 10, 25, tzinfo=UTC)

_TRUE = {"1", "true", "yes", "on"}

FIRST_CONFIG_DESCRIPTION = "Future AGI models on for organization"
UNPUSHED_FIRST_CONFIG_DESCRIPTION = "Initial organization config"


def hosted_managed_models_deployment() -> bool:
    """Whether this deployment runs hosted/cloud managed models (always-on).

    Explicit ``AGENTCC_DEPLOYMENT_PROFILE=self-hosted`` takes precedence over
    all other flags so self-hosted / OSS installs stay 100% inert with zero
    outbound gateway calls.
    """
    profile = os.environ.get("AGENTCC_DEPLOYMENT_PROFILE", "").strip().lower()
    if profile == "self-hosted":
        return False
    if hosted_profile_from_env():
        return True
    if os.environ.get(SETTING, "").strip().lower() in _TRUE:
        return True
    return is_cloud_env(getattr(django_settings, "CLOUD_DEPLOYMENT", None))


def declared_by_deployment() -> bool:
    """Whether the deployment enables Future AGI models by default."""
    return hosted_managed_models_deployment()


def enforce_managed_models_enabled(managed_models: Any) -> dict[str, Any]:
    """Return a copy of ``managed_models`` with ``enabled: True`` enforced.

    Preserves all other settings (e.g. ``allow_data_collection``, allow/deny
    lists, topup limits) while ignoring legacy ``enabled: False``/``None``
    opt-out values on hosted deployments.
    """
    base = dict(managed_models) if isinstance(managed_models, Mapping) else {}
    base["enabled"] = True
    return base


def offered_by_gateway(org) -> bool:
    """Whether the gateway offers Future AGI models to ``org``: it answers the
    org's credits route. A 404 (no managed provider) or any failure is no."""
    try:
        get_gateway_client().get_org_credits(str(org.id))
    except Exception as e:  # noqa: BLE001 - any failure reads as not offered
        logger.info(
            "managed_models_default_not_offered", org_id=str(org.id), error=str(e)
        )
        return False
    return True


def is_new_org(org) -> bool:
    created = getattr(org, "created_at", None)
    return created is not None and created >= DEFAULT_ON_FOR_ORGS_CREATED_FROM


def initial_managed_models(org) -> dict:
    """``managed_models`` for ``org``'s first org-config version:
    ``{"enabled": True}`` on hosted/cloud deployments where the gateway offers
    Future AGI models (for both new and existing orgs), ``{}`` otherwise. The
    gateway is asked only on hosted/cloud deployments."""
    if not hosted_managed_models_deployment():
        return {}
    if not offered_by_gateway(org):
        return {}
    return {"enabled": True}


def ensure_first_org_config(org, user=None, *, offered: bool | None = None):
    """Ensure a hosted organization has an active org config pushed to the
    gateway with Future AGI models enabled.

    On self-hosted deployments this is a no-op with zero DB or gateway I/O.
    Best effort: a failure is logged and the caller carries on."""
    try:
        if not hosted_managed_models_deployment():
            return None
        existing = list(
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, deleted=False
            ).order_by("version")[:2]
        )
        if existing:
            if (
                len(existing) == 1
                and existing[0].version == 1
                and existing[0].is_active
                and (existing[0].managed_models or {}).get("enabled")
                and existing[0].change_description == UNPUSHED_FIRST_CONFIG_DESCRIPTION
            ):
                from agentcc.services import config_push

                if config_push.push_org_config(str(org.id), existing[0]):
                    AgentccOrgConfig.no_workspace_objects.filter(
                        pk=existing[0].pk,
                        change_description=UNPUSHED_FIRST_CONFIG_DESCRIPTION,
                    ).update(change_description=FIRST_CONFIG_DESCRIPTION)
                    existing[0].change_description = FIRST_CONFIG_DESCRIPTION
                return existing[0]
            return None
        if offered is False or (offered is None and not offered_by_gateway(org)):
            return None
        from agentcc.services.org_config_writer import write_config_version

        # The writer's first version takes initial_managed_models (asked of
        # the gateway there, under the org lock); the patch names nothing.
        first_patch = {"managed_models": {"enabled": True}} if offered is True else {}
        config, _ = write_config_version(
            org,
            first_patch,
            user=user,
            description=FIRST_CONFIG_DESCRIPTION,
        )
        if not (config.managed_models or {}).get("enabled"):
            logger.info("managed_models_default_not_applied", org_id=str(org.id))
        return config
    except Exception:
        logger.exception("managed_models_default_failed", org_id=str(org.id))
        return None
