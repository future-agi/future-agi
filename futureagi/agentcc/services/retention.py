"""Retention enforcement for gateway request logs.

Combines each organization's saved Data Retention policy (`gateway_logs`) with
its gateway privacy TTL (`AgentccOrgConfig.privacy.retention.request_log_days`),
applying the stricter window whenever both are configured.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.db.models import Q
from django.utils import timezone

logger = structlog.get_logger(__name__)

_DEFAULT_BATCH_SIZE = 5000


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def extract_privacy_request_log_days(privacy: Any) -> int | None:
    """Return positive ``privacy.retention.request_log_days`` (or camelCase alias), if set."""
    if not isinstance(privacy, Mapping):
        return None
    retention = privacy.get("retention")
    if isinstance(retention, Mapping):
        raw = retention.get("request_log_days")
        if raw is None:
            raw = retention.get("requestLogDays")
        parsed = _positive_int(raw)
        if parsed is not None:
            return parsed
    return _positive_int(
        privacy.get("request_log_days") or privacy.get("requestLogDays")
    )


def _policy_row_effective_days(row: Any, *, now: datetime) -> int | None:
    pending_days = getattr(row, "pending_days", None)
    pending_effective_at = getattr(row, "pending_effective_at", None)
    if (
        pending_days is not None
        and pending_effective_at is not None
        and pending_effective_at <= now
    ):
        return _positive_int(pending_days)
    return _positive_int(getattr(row, "retention_days", None))


def resolve_org_gateway_log_policy_days(
    org_id: str,
    *,
    now: datetime | None = None,
    policy_row: Any = None,
) -> int | None:
    """Return the organization's saved ``gateway_logs`` retention policy window in days."""
    current_time = now or timezone.now()
    try:
        from ee.usage.services.retention_policy import get_effective_retention_days

        effective = _positive_int(
            get_effective_retention_days(str(org_id), "gateway_logs")
        )
        if effective is not None:
            return effective
    except Exception:  # noqa: BLE001 - optional ee.usage policy lookup
        logger.debug(
            "gateway_log_effective_retention_lookup_skipped", org_id=str(org_id)
        )

    if policy_row is not None:
        return _policy_row_effective_days(policy_row, now=current_time)

    try:
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
    except ImportError:
        return None

    row = (
        OrganizationRetentionPolicy.objects.filter(
            organization_id=org_id,
            data_type="gateway_logs",
            deleted=False,
        )
        .only("retention_days", "pending_days", "pending_effective_at")
        .first()
    )
    if row is None:
        return None
    return _policy_row_effective_days(row, now=current_time)


def _entitlement_gateway_log_days(org_id: str) -> int | None:
    try:
        import uuid

        uuid.UUID(str(org_id))
    except (ValueError, TypeError):
        return None
    try:
        from ee.usage.models.usage import PlanEntitlement
    except ImportError:
        return None
    val = (
        PlanEntitlement.objects.filter(
            organization_id=org_id,
            feature="retention_gateway_logs_days",
            deleted=False,
        )
        .values_list("value_int", flat=True)
        .first()
    )
    return _positive_int(val)


_UNSET_ENTITLEMENT = object()


def resolve_org_gateway_log_retention_days(
    org_id: str,
    *,
    privacy: Any = None,
    now: datetime | None = None,
    policy_row: Any = None,
    entitlement_days: int | None | object = _UNSET_ENTITLEMENT,
) -> int | None:
    """Return the effective gateway request-log retention window in days.

    The stricter (shorter) of the organization retention policy (``gateway_logs``),
    Cloud ``PlanEntitlement`` (``retention_gateway_logs_days``), and
    ``AgentccOrgConfig.privacy.retention.request_log_days`` wins.
    """
    privacy_days = extract_privacy_request_log_days(privacy)
    org_policy_days = resolve_org_gateway_log_policy_days(
        str(org_id), now=now, policy_row=policy_row
    )
    ent_days = (
        _entitlement_gateway_log_days(str(org_id))
        if entitlement_days is _UNSET_ENTITLEMENT
        else _positive_int(entitlement_days)
    )
    candidates = [
        d for d in (org_policy_days, ent_days, privacy_days) if d is not None and d > 0
    ]
    return min(candidates) if candidates else None


def _delete_expired_request_logs_for_org(
    org_id: str,
    cutoff: datetime,
    *,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> int:
    from agentcc.models import AgentccRequestLog

    manager = (
        getattr(AgentccRequestLog, "no_workspace_objects", None)
        or AgentccRequestLog.objects
    )
    expired_qs = manager.filter(organization_id=org_id).filter(
        Q(started_at__lt=cutoff) | Q(started_at__isnull=True, created_at__lt=cutoff)
    )
    deleted_total = 0
    while True:
        batch_ids = list(expired_qs.values_list("id", flat=True)[:batch_size])
        if not batch_ids:
            break
        deleted_count, _ = manager.filter(id__in=batch_ids).delete()
        deleted_total += int(deleted_count)
        if len(batch_ids) < batch_size:
            break
    return deleted_total


def purge_expired_request_logs(
    *,
    now: datetime | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> dict[str, dict[str, int]]:
    """Delete gateway request logs past each org's effective retention window.

    Considers every organization that has either an ``AgentccOrgConfig`` or an
    active ``OrganizationRetentionPolicy`` for ``gateway_logs``.
    """
    from agentcc.models import AgentccOrgConfig

    current_time = now or timezone.now()
    config_manager = (
        getattr(AgentccOrgConfig, "no_workspace_objects", None)
        or AgentccOrgConfig.objects
    )
    privacy_by_org: dict[str, Any] = {}
    for cfg in config_manager.filter(deleted=False, is_active=True).only(
        "organization_id", "privacy"
    ):
        privacy_by_org[str(cfg.organization_id)] = cfg.privacy

    policy_by_org: dict[str, Any] = {}
    entitlement_by_org: dict[str, int] = {}
    try:
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
        from ee.usage.services.data_retention_enforcement import (
            plan_entitlement_retention_days_by_org,
        )

        for row in OrganizationRetentionPolicy.objects.filter(
            data_type="gateway_logs",
            deleted=False,
        ).only(
            "organization_id",
            "retention_days",
            "pending_days",
            "pending_effective_at",
        ):
            policy_by_org[str(row.organization_id)] = row
        entitlement_by_org = plan_entitlement_retention_days_by_org("gateway_logs")
    except ImportError:
        pass

    org_ids = sorted(set(privacy_by_org) | set(policy_by_org) | set(entitlement_by_org))
    results: dict[str, dict[str, int]] = {}
    for org_id in org_ids:
        effective_days = resolve_org_gateway_log_retention_days(
            org_id,
            privacy=privacy_by_org.get(org_id),
            now=current_time,
            policy_row=policy_by_org.get(org_id),
            entitlement_days=entitlement_by_org.get(org_id),
        )
        if effective_days is None:
            continue
        cutoff = current_time - timedelta(days=effective_days)
        deleted = _delete_expired_request_logs_for_org(
            org_id, cutoff, batch_size=batch_size
        )
        results[org_id] = {"request_logs": deleted}
    return results
