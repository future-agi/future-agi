"""Retention enforcement for gateway request logs.

Combines each organization's saved Data Retention policy (`gateway_logs`) with
its gateway privacy TTL (`AgentccOrgConfig.privacy.retention.request_log_days`),
applying the stricter window whenever both are configured. A TTL saved on v1.68,
which never applied it, waits until it is changed (`enforced_privacy`). This job
expires no log of an organization that chose neither: a window that comes from its
billing plan counts only while `ee.usage` says plan windows are enforced. On Cloud the
separate `retention-soft-delete` job of `ee.cloud` applies plan windows to the
same rows whatever that says.

Expired rows are marked deleted, never removed. They leave the log pages, but
what they cost stays in the sums a budget is checked against, whichever job
marked them (`spend_request_logs`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.db.models import Exists, OuterRef, Q, QuerySet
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


# The last gateway migration of the first release that applies the TTL.
TTL_ENFORCED_SINCE_MIGRATION = ("prism", "0057_agentccapikey_version_guard")


def enforced_privacy(org_id: Any, privacy: Any) -> Any:
    """``privacy`` for whatever expires request logs: empty while its TTL is an old one.

    v1.68 stored ``request_log_days`` and kept every log. So that the upgrade hides
    none, a TTL from then counts only once a version saved since holds another one;
    a save of other settings just copies it. In doubt it does not count.
    """
    days = extract_privacy_request_log_days(privacy)
    if days is None:
        return privacy

    from agentcc.models import AgentccOrgConfig
    from tfc.utils.upgrade_time import migration_applied_at

    upgraded_at = migration_applied_at(*TTL_ENFORCED_SINCE_MIGRATION)
    if upgraded_at is not None:
        versions = AgentccOrgConfig._base_manager.filter(organization_id=org_id)
        old = versions.filter(created_at__lt=upgraded_at)
        # In force at the upgrade: the version saved or restored last, unless that
        # one was deleted since.
        last = old.filter(deleted=False).order_by("-updated_at").values("pk")[:1]
        before = old.filter(Q(pk__in=last) | Q(deleted=True))
        since = versions.filter(created_at__gte=upgraded_at)
        if days not in _ttls(before) or _ttls(since) - {days}:
            return privacy
    logger.info(
        "gateway_log_ttl_from_before_upgrade_not_applied",
        org_id=str(org_id),
        request_log_days=days,
    )
    return {}


def _ttls(versions: QuerySet[Any]) -> set[int | None]:
    return {
        extract_privacy_request_log_days(privacy)
        for privacy in versions.values_list("privacy", flat=True)
    }


def _policy_row_effective_days(row: Any, *, now: datetime) -> int | None:
    """The window the org chose on a saved policy row, or None if it chose none."""
    from ee.usage.services.retention_policy import chosen_window_days

    return chosen_window_days(row, now)


def _plan_windows_enforced() -> bool:
    try:
        from ee.usage.services.retention_policy import plan_windows_enforced
    except ImportError:
        return False
    return plan_windows_enforced()


def resolve_org_gateway_log_policy_days(
    org_id: str,
    *,
    now: datetime | None = None,
    policy_row: Any = None,
) -> int | None:
    """Return the organization's saved ``gateway_logs`` retention window in days.

    Exactly as saved; while plan windows are enforced, clamped to the plan (or
    the contract's window when nothing is saved). A failed plan lookup leaves the
    saved window as it is.
    """
    current_time = now or timezone.now()
    if _plan_windows_enforced():
        try:
            from ee.usage.services.retention_policy import get_effective_retention_days

            effective = _positive_int(
                get_effective_retention_days(str(org_id), "gateway_logs", strict=True)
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
        .only("data_type", "retention_days", "pending_days", "pending_effective_at")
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
        from ee.usage.services.retention_policy import (
            resolve_entitlement_retention_days,
        )
    except ImportError:
        return None
    return _positive_int(resolve_entitlement_retention_days(org_id, "gateway_logs"))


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

    The stricter (shorter) of the organization retention policy (``gateway_logs``)
    and ``AgentccOrgConfig.privacy.retention.request_log_days`` wins. The plan's
    window (``retention_gateway_logs_days``) competes only while plan windows are
    enforced. None: nothing expires.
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


def _mark_expired(
    rows: QuerySet[Any], clock: str, cutoff: datetime, batch_size: int
) -> int:
    """Mark the live rows whose ``clock`` is before ``cutoff`` deleted, in batches.

    Each batch resumes at the last ``clock`` value read, so rows marked before are
    not read again within a run. A marked row is never selected again, so the loop
    ends and a second run changes nothing.
    """
    live = rows.filter(deleted=False)
    expired = live.filter(**{f"{clock}__lt": cutoff}).order_by(clock)
    page = expired
    marked = 0
    while True:
        batch = list(page.values_list("pk", clock)[:batch_size])
        if batch:
            marked_at = timezone.now()
            marked += live.filter(pk__in=[pk for pk, _ in batch]).update(
                deleted=True, deleted_at=marked_at, updated_at=marked_at
            )
        if len(batch) < batch_size:
            return marked
        page = expired.filter(**{f"{clock}__gte": batch[-1][1]})


def _delete_expired_request_logs_for_org(
    org_id: str,
    cutoff: datetime,
    *,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> int:
    """Mark the org's request logs before ``cutoff`` deleted; no row is removed."""
    from agentcc.models import AgentccRequestLog

    logs = AgentccRequestLog._base_manager.filter(organization_id=org_id)
    return _mark_expired(logs, "started_at", cutoff, batch_size) + _mark_expired(
        logs.filter(started_at__isnull=True), "created_at", cutoff, batch_size
    )


def spend_request_logs() -> QuerySet[Any]:
    """Every org's request logs for a sum of money: live and expired ones.

    An expired log leaves the log pages, whichever job marked it deleted, but
    what it cost was spent and must not leave a budget that counted it. The other
    deleted rows are duplicates: the gateway resends a batch it timed out on, and
    each resend used to be stored. A request's rows share its id and start time.
    It counts once: by its live row, else by its oldest one.
    """
    from agentcc.models import AgentccRequestLog

    rows = AgentccRequestLog._base_manager
    # The start time lets the (organization, started_at) index find these rows:
    # the index on request ids covers only live ones.
    counted_instead = rows.filter(
        organization_id=OuterRef("organization_id"),
        request_id=OuterRef("request_id"),
        started_at=OuterRef("started_at"),
    ).filter(
        Q(deleted=False)
        | Q(created_at__lt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), id__lt=OuterRef("id"))
    )
    return rows.filter(
        Q(deleted=False) | Q(request_id="") | Q(~Exists(counted_instead))
    )


def purge_expired_request_logs(
    *,
    now: datetime | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> dict[str, dict[str, int]]:
    """Mark gateway request logs past each org's retention window deleted.

    Considers every organization that has either an ``AgentccOrgConfig`` or an
    active ``OrganizationRetentionPolicy`` for ``gateway_logs``. An organization
    that chose no window in either loses no log here, unless plan windows are
    enforced.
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
        privacy_by_org[str(cfg.organization_id)] = enforced_privacy(
            cfg.organization_id, cfg.privacy
        )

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
            "data_type",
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


# --- Per-org request record retention and budget floor helpers ---

PURGE_BATCH_SIZE = 5000
AUDIT_ACTION_RETENTION_PURGE = "agentcc.retention_purge"


class RetentionPurgeError(Exception):
    """The purge failed for at least one org; every other org was purged."""


@dataclass(frozen=True)
class RetentionPolicy:
    request_log_days: int | None
    attempt_days: int | None

    @property
    def is_set(self) -> bool:
        return self.request_log_days is not None or self.attempt_days is not None


def _days(value: Any) -> int | None:
    """A TTL in whole days, or None for anything that is not a positive whole
    number. JSON Schema's ``integer`` accepts 30.0, so a whole float counts."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return int(value)


def retention_policy(privacy: Any) -> RetentionPolicy:
    """The retention TTLs of an org config's ``privacy`` section."""
    retention = privacy.get("retention") if isinstance(privacy, dict) else None
    if not isinstance(retention, dict):
        return RetentionPolicy(None, None)
    log_days = _days(retention.get("request_log_days"))
    attempt_days = _days(retention.get("attempt_days"))
    return RetentionPolicy(log_days, attempt_days or log_days)


def _stricter_days(first: int | None, second: int | None) -> int | None:
    candidates = [d for d in (first, second) if d is not None]
    return min(candidates) if candidates else None


def _saved_gateway_retention_days(org_id: Any) -> int | None:
    """Return the org's saved OrganizationRetentionPolicy window for gateway_logs, if any."""
    try:
        return resolve_org_gateway_log_policy_days(str(org_id))
    except Exception:  # noqa: BLE001 - optional ee.usage policy lookup
        return None


def purge_expired_request_records(
    *, now: datetime | None = None, batch_size: int = PURGE_BATCH_SIZE
) -> dict[str, dict[str, int]]:
    """Mark expired gateway request records deleted for every org with a window.

    Continues past an org that errors and raises ``RetentionPurgeError`` at the
    end if any org failed.
    """
    from accounts.models.audit_log import AuditScope
    from agentcc.models.org_config import AgentccOrgConfig
    from tfc.utils.audit import log_audit

    current_time = now or timezone.now()
    configs = (
        AgentccOrgConfig.no_workspace_objects.filter(is_active=True, deleted=False)
        .select_related("organization")
        .order_by("organization_id")
    )
    purged: dict[str, dict[str, int]] = {}
    failed_orgs: list[str] = []
    for cfg in configs:
        org = cfg.organization
        policy = retention_policy(enforced_privacy(org.pk, cfg.privacy))
        saved_days = _saved_gateway_retention_days(org.pk)
        effective_log_days = _stricter_days(policy.request_log_days, saved_days)
        effective_attempt_days = _stricter_days(policy.attempt_days, saved_days)
        effective = RetentionPolicy(effective_log_days, effective_attempt_days)
        if not effective.is_set:
            continue
        try:
            counts = purge_org_request_records(
                org, effective, now=current_time, batch_size=batch_size
            )
            purged[str(org.pk)] = counts
            if any(counts.values()):
                log_audit(
                    organization=org,
                    action=AUDIT_ACTION_RETENTION_PURGE,
                    scope=AuditScope.ORGANIZATION,
                    target_id=str(org.pk),
                    metadata={
                        "request_log_days": effective.request_log_days,
                        "attempt_days": effective.attempt_days,
                        **counts,
                    },
                    actor=None,
                )
        except Exception:  # noqa: BLE001 - isolate per-org failures
            logger.exception("agentcc_retention_purge_failed", org_id=str(org.pk))
            failed_orgs.append(str(org.pk))
    if failed_orgs:
        raise RetentionPurgeError(
            f"Retention purge failed for {len(failed_orgs)} org(s)"
        )
    return purged


def purge_org_request_records(
    org: Any,
    policy: RetentionPolicy,
    *,
    now: datetime | None = None,
    batch_size: int = PURGE_BATCH_SIZE,
) -> dict[str, int]:
    """Mark one org's expired request logs, outcomes and attempts deleted."""
    from agentcc import models as agentcc_models

    current_time = now or timezone.now()
    counts = {"logs": 0, "outcomes": 0, "attempts": 0}
    outcome_model = getattr(agentcc_models, "AgentccRequestOutcome", None)
    attempt_model = getattr(agentcc_models, "AgentccRequestAttempt", None)

    if policy.request_log_days is not None:
        cutoff = current_time - timedelta(days=policy.request_log_days)
        counts["logs"] = _delete_expired_request_logs_for_org(
            org.pk, cutoff, batch_size=batch_size
        )
        if outcome_model is not None:
            outcomes = outcome_model._base_manager.filter(organization=org)
            counts["outcomes"] = _mark_expired(
                outcomes, "occurred_at", cutoff, batch_size
            )
    if policy.attempt_days is not None and attempt_model is not None:
        cutoff = current_time - timedelta(days=policy.attempt_days)
        attempts = attempt_model._base_manager.filter(organization=org)
        counts["attempts"] = _mark_expired(attempts, "created_at", cutoff, batch_size)
    return counts


_BUDGET_PERIOD_FLOOR_DAYS: dict[str, int | None] = {
    "daily": 1,
    "weekly": 7,
    "monthly": 31,
    "total": None,
}
_BUDGET_PERIOD_ORDER = ("daily", "weekly", "monthly", "total")


def longest_budget_period(budgets: Any) -> str | None:
    """Return the longest effective budget period across configured levels, or None."""
    from agentcc.services.budget_periods import effective_budget_periods

    periods = set(effective_budget_periods(budgets).values())
    if not periods:
        return None
    for period in reversed(_BUDGET_PERIOD_ORDER):
        if period in periods:
            return period
    return None


def retention_floor_days(budgets: Any) -> int | None:
    """Minimum request-log retention TTL (days) required by ``budgets``.

    Maps the longest budget period to its minimum TTL: daily=1, weekly=7,
    monthly=31, total=None (TTL must stay unset). Returns 0 when no budgets
    are configured.
    """
    longest = longest_budget_period(budgets)
    if longest is None:
        return 0
    return _BUDGET_PERIOD_FLOOR_DAYS[longest]
