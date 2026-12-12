"""Managed-credit org configuration helpers for billing checkout."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from agentcc.contracts.gateway_admin import contract_default
from agentcc.models.org_config import AgentccOrgConfig

if TYPE_CHECKING:
    from accounts.models.organization import Organization


def _active_config(org: Organization) -> AgentccOrgConfig | None:
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()


def _managed_models(config: AgentccOrgConfig | None) -> dict[str, Any]:
    managed = config.managed_models if config is not None else None
    return managed if isinstance(managed, dict) else {}


def _min_topup_usd(config: AgentccOrgConfig | None) -> Decimal:
    topup = _managed_models(config).get("topup")
    value = topup.get("min_usd") if isinstance(topup, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        value = contract_default("ManagedTopupConfig", "min_usd")
    return Decimal(str(value))
