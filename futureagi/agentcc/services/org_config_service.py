"""Shared active org-config creation for gateway and policy mutations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max

from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.services.config_push import validate_org_config
from agentcc.services.gateway_runtime import hosted_profile_from_env
from agentcc.services.guardrail_sync import lock_org_config_writer
from agentcc.services.managed_models_default import (
    UNPUSHED_FIRST_CONFIG_DESCRIPTION,
    initial_managed_models,
)
from tfc.capabilities import service as capability_service
from tfc.ee_loader import is_cloud_env
from tfc.licensing.types import DeploymentLocation

if TYPE_CHECKING:
    from accounts.models.organization import Organization


def _is_self_hosted_deployment() -> bool:
    """Return True only for self-hosted (non-cloud, non-hosted) deployments."""
    if hosted_profile_from_env():
        return False
    if is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", None)):
        return False
    return (
        capability_service.get_deployment_location() == DeploymentLocation.SELF_HOSTED
    )


def get_or_create_org_config(org):
    with transaction.atomic():
        lock_org_config_writer(org)
        config = (
            AgentccOrgConfig.no_workspace_objects.select_for_update()
            .filter(organization=org, is_active=True, deleted=False)
            .first()
        )
        if config is None:
            latest = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, deleted=False
            ).aggregate(Max("version"))["version__max"]
            try:
                # A savepoint, so losing the race leaves the caller's
                # transaction usable.
                with transaction.atomic():
                    managed = initial_managed_models(org)
                    config = AgentccOrgConfig.no_workspace_objects.create(
                        organization=org,
                        version=(latest or 0) + 1,
                        is_active=True,
                        cost_tracking=default_cost_tracking_config(),
                        managed_models=managed,
                        change_description=(
                            UNPUSHED_FIRST_CONFIG_DESCRIPTION
                            if latest is None and managed.get("enabled")
                            else ""
                        ),
                    )
            except IntegrityError:
                # A concurrent request created the active config first.
                config = (
                    AgentccOrgConfig.no_workspace_objects.select_for_update()
                    .filter(organization=org, is_active=True, deleted=False)
                    .first()
                )
                if config is None:
                    raise
        normalized = normalize_cost_tracking_config(config.cost_tracking)
        if normalized != config.cost_tracking:
            config.cost_tracking = normalized
            config.save(update_fields=["cost_tracking", "updated_at"])
        return config


def seed_selfhost_mcp_default(org: Organization | None) -> bool:
    """Seed an initial active AgentccOrgConfig with ``mcp.enabled=True`` for fresh self-host orgs.

    No-op on cloud or hosted-profile deployments, when ``org`` is ``None``, or
    when the organization already has any non-deleted ``AgentccOrgConfig`` row
    (preserving explicit operator disables). Validates and persists the seeded
    version without making an outbound gateway call; the gateway pulls active
    org configs via its bulk sync endpoint.
    """
    if org is None or not _is_self_hosted_deployment():
        return False

    with transaction.atomic():
        lock_org_config_writer(org)
        if AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, deleted=False
        ).exists():
            return False
        try:
            with transaction.atomic():
                candidate = AgentccOrgConfig(
                    organization=org,
                    version=1,
                    is_active=True,
                    cost_tracking=default_cost_tracking_config(),
                    mcp={"enabled": True},
                    change_description="Seed self-hosted MCP default",
                )
                validate_org_config(candidate)
                candidate.save()
        except IntegrityError:
            return False

    return True
