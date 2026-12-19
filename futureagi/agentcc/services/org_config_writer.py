"""Transactional org-config version writer for MCP credential updates.

Locks the organization row (``FOR NO KEY UPDATE``), copies the active
``AgentccOrgConfig`` version, applies an updater callback, validates against
the gateway contract, activates the new version, and pushes it to the gateway
while collecting sync receipts.
"""

import copy
import uuid
from collections.abc import Callable
from typing import TypedDict

from django.db import transaction
from django.db.models import Max

from accounts.models import Organization, User
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.services import config_push
from agentcc.services.config_sync_receipts import collect_sync_warnings

CONFIG_SECTIONS = (
    "guardrails",
    "routing",
    "cache",
    "rate_limiting",
    "budgets",
    "cost_tracking",
    "ip_acl",
    "alerting",
    "privacy",
    "tool_policy",
    "mcp",
    "a2a",
    "audit",
    "model_database",
    "model_map",
)

GATEWAY_SYNC_FAILED = "gateway_sync_failed"
GATEWAY_SYNC_FAILED_MESSAGE = (
    "Config saved but gateway sync failed. A gateway connected to this app "
    "retries fetching saved configs during its periodic sync."
)

ConfigWarning = TypedDict(
    "ConfigWarning",
    {
        "code": str,
        "from": bool,
        "to": bool,
        "message": str,
        "param": str,
        "operation": str,
    },
    total=False,
)

Push = Callable[[AgentccOrgConfig], bool]
Updater = Callable[[AgentccOrgConfig], None]


def lock_org(org_id: uuid.UUID | str) -> None:
    """Serialize org-config writers for ``org_id`` using FOR NO KEY UPDATE."""
    Organization.objects.select_for_update(no_key=True).only("pk").get(pk=org_id)


def is_gateway_synced(warnings: list[ConfigWarning]) -> bool:
    """Return True when no warning indicates a failed gateway sync."""
    return all(warning.get("code") != GATEWAY_SYNC_FAILED for warning in warnings)


def _copy_of(active: AgentccOrgConfig | None, org: Organization) -> AgentccOrgConfig:
    if active is None:
        config = AgentccOrgConfig(
            organization=org,
            cost_tracking=default_cost_tracking_config(),
        )
        config.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]
        return config
    sections = {
        section: copy.deepcopy(getattr(active, section)) for section in CONFIG_SECTIONS
    }
    sections["cost_tracking"] = normalize_cost_tracking_config(
        sections["cost_tracking"]
    )
    config = AgentccOrgConfig(organization=org, **sections)
    config.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]
    return config


def write_config_version_with(
    org: Organization,
    updater: Updater,
    *,
    description: str = "",
    user: User | None = None,
    push: Push | None = None,
) -> tuple[AgentccOrgConfig, list[ConfigWarning]]:
    """Write, validate, activate, and push a new ``AgentccOrgConfig`` version.

    Acquires ``lock_org(org.pk)`` inside an atomic block so concurrent writers
    for the same org serialize cleanly. Raises ``config_push.OrgConfigRejected``
    if the updated config fails gateway contract validation.
    """
    warnings: list[ConfigWarning] = []
    with transaction.atomic():
        lock_org(org.pk)
        active = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            )
            .order_by("-version")
            .first()
        )
        new_config = _copy_of(active, org)
        updater(new_config)
        config_push.validate_org_config(new_config)
        max_version = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, deleted=False
            ).aggregate(top=Max("version"))["top"]
            or 0
        )
        new_config.version = max_version + 1
        new_config.is_active = True
        new_config.created_by = user
        new_config.change_description = description
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        ).update(is_active=False)
        with collect_sync_warnings() as sync_warnings:
            new_config.save()
            push_fn = push or (
                lambda cfg: config_push.push_org_config(str(org.pk), cfg)
            )
            if not push_fn(new_config):
                warnings.append(
                    {
                        "code": GATEWAY_SYNC_FAILED,
                        "message": GATEWAY_SYNC_FAILED_MESSAGE,
                    }
                )
        warnings.extend(sync_warnings)
    return new_config, warnings
