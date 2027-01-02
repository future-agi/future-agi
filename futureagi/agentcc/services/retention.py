"""Retention enforcement for gateway request logs.

Combines each organization's saved Data Retention policy (`gateway_logs`) with
its gateway privacy TTL (`AgentccOrgConfig.privacy.retention.request_log_days`),
applying the stricter window whenever both are configured. The saved policy counts
only on installs that enforce it; the privacy TTL counts everywhere, once somebody
saved it since records are deleted by it (`AgentccSavedLogRetention`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.db import connection, transaction
from django.db.models import Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from tfc.retention_switch import (
    Expired,
    count_expired,
    log_would_delete,
    retention_deletes,
    runs_cloud,
)

logger = structlog.get_logger(__name__)

_DEFAULT_BATCH_SIZE = 5000
_LEDGER_UPSERT_CHUNK_SIZE = 500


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


def _saved_log_retention(org_id: Any) -> Any:
    from agentcc.models import AgentccSavedLogRetention

    return AgentccSavedLogRetention.objects.filter(organization_id=org_id).first()


def _still_entered(entered: int | None, saved: int | None) -> int | None:
    """``entered`` when a save allows a deletion that far. A larger number deletes
    less than the one that was saved, so it counts too."""
    if entered is None or saved is None or entered < saved:
        return None
    return entered


def entered_log_days(org_id: Any, privacy: Any) -> int | None:
    """The entered days that gateway logs are deleted by, or None.

    A value from before the update deletes nothing until somebody saves it again.
    """
    entered = extract_privacy_request_log_days(privacy)
    if entered is None:
        return None
    saved = _saved_log_retention(org_id)
    return _still_entered(entered, saved.request_log_days if saved else None)


def deleting_log_days(org_id: Any, privacy: Any) -> int | None:
    """The entered days by which this installation deletes gateway logs now, or None."""
    return (
        entered_log_days(org_id, privacy) if retention_deletes(entered=True) else None
    )


# The names under which a request or a stored section can hold each keep time.
_ENTERED_NAMES = {
    "request_log_days": ("request_log_days", "requestLogDays"),
    "attempt_days": ("attempt_days", "attemptDays"),
}


def _entered_days(privacy: Any) -> dict[str, int | None]:
    """Each keep time that a privacy section holds."""
    held = privacy.get("retention") if isinstance(privacy, Mapping) else None
    held = held if isinstance(held, Mapping) else {}
    attempts = held.get("attempt_days")
    if attempts is None:
        attempts = held.get("attemptDays")
    return {
        "request_log_days": extract_privacy_request_log_days(privacy),
        "attempt_days": _days(attempts),
    }


def _named_days(sent: Any) -> dict[str, dict[str, Any]]:
    """For each keep time the names that ``sent`` holds it under, with the values."""
    if not isinstance(sent, Mapping):
        return {field: {} for field in _ENTERED_NAMES}
    held = sent.get("retention")
    held = held if isinstance(held, Mapping) else {}
    named = {
        field: {name: held[name] for name in names if name in held}
        for field, names in _ENTERED_NAMES.items()
    }
    # The request log days can stand beside the retention, too.
    for name in _ENTERED_NAMES["request_log_days"]:
        if name in sent and name not in held:
            named["request_log_days"][name] = sent[name]
    return named


def without_cleared_days(sent: Any, privacy: Any) -> Any:
    """``privacy``, the section to be stored, without the days that ``sent`` clears.

    A null clears the days under both their names, whichever of them is stored. When
    the same request sends a number under the other name, the number is meant.
    """
    if not isinstance(privacy, Mapping):
        return privacy
    kept = dict(privacy)
    if isinstance(kept.get("retention"), Mapping):
        kept["retention"] = dict(kept["retention"])
    for field, values in _named_days(sent).items():
        if not values:
            continue
        numbers = {name for name, value in values.items() if value is not None}
        for name in _ENTERED_NAMES[field]:
            if name in numbers:
                continue
            if isinstance(kept.get("retention"), dict):
                kept["retention"].pop(name, None)
            if field == "request_log_days":
                kept.pop(name, None)
    return kept


def save_entered_retention(
    org: Any, sent: Any, stored: Any, user: Any = None, *, before: Any = None
) -> None:
    """Remember the keep times that somebody saves, so that records are deleted by them.

    ``sent`` is the privacy section as the request holds it: only a number in it counts,
    and with ``before`` only one that differs from the number there. ``stored`` is the
    section of the version that is active now. Days that it does not have are forgotten.

    Call it in the transaction of the save, after the version was checked and stored. A
    version that is restored names no days (``sent`` None), so it starts no deletion.
    """
    from agentcc.models import AgentccSavedLogRetention

    row = _saved_log_retention(org.pk)
    was = _entered_days(before)
    named = _named_days(sent)
    days: dict[str, int | None] = {}
    saved_now = False
    for field, entered in _entered_days(stored).items():
        counts = (
            entered is not None
            and entered != was[field]
            and any(value is not None for value in named[field].values())
        )
        saved_now |= counts
        remembered = entered if counts else getattr(row, field, None)
        days[field] = None if entered is None else remembered
    if all(value is None for value in days.values()):
        if row is not None:
            row.delete()
    elif saved_now or any(
        getattr(row, field) != value for field, value in days.items()
    ):
        AgentccSavedLogRetention.objects.update_or_create(
            organization=org,
            defaults={
                **days,
                "saved_by": user if getattr(user, "is_authenticated", False) else None,
            },
        )


def log_retention_state(org: Any, privacy: Any) -> dict[str, Any]:
    """What the settings page says beside the days: whether logs are deleted by them,
    and when the oldest log is from. The page follows the same deletion switch as the
    nightly job, so an unset Cloud switch does not claim that rows are being hidden."""
    from agentcc.models import AgentccRequestLog

    oldest = (
        AgentccRequestLog.no_workspace_objects.filter(
            organization=org, started_at__isnull=False
        )
        .order_by("started_at")
        .values_list("started_at", flat=True)
        .first()
    )
    return {
        "days": extract_privacy_request_log_days(privacy),
        "deletes": entered_log_days(org.pk, privacy) is not None
        and retention_deletes(entered=True),
        "oldest_log_at": oldest.isoformat() if oldest is not None else None,
    }


def resolve_org_gateway_log_policy_days(org_id: str) -> int | None:
    """Return the ``gateway_logs`` window this install enforces for the organization, in days.

    ``None`` when there is none, and when saved windows are not enforced here. The
    stored row must not be read instead while plan windows are enforced: it can hold
    days that nobody chose, and logs it deletes are gone for good. For the same
    reason a plan or a contract that cannot be read raises when plan windows are
    enforced; when plan windows are off, only an explicit chosen saved window counts
    outside Cloud, and on Cloud the row never makes logs go earlier (``None``
    without agreed contract days, else ``max(agreed, effective)``).
    """
    try:
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
        from ee.usage.services.retention_policy import (
            _call_with_strict,
            _days_are_in_force,
            _is_chosen_gateway_log_window,
            _max_allowed_days,
            _resolve_active_contract_retention_days,
            _resolve_plan_config_for_org_id,
            chosen_window_days,
            get_effective_retention_days,
            plan_windows_enforced,
            saved_retention_is_enforced,
        )
    except ImportError:
        return None
    if plan_windows_enforced():
        return _positive_int(
            get_effective_retention_days(str(org_id), "gateway_logs", strict=True)
        )
    if not saved_retention_is_enforced():
        return None
    row = (
        OrganizationRetentionPolicy.objects.filter(
            organization_id=org_id,
            data_type="gateway_logs",
            deleted=False,
        )
        .only(
            "data_type",
            "retention_days",
            "pending_days",
            "pending_effective_at",
            "days_saved_at",
        )
        .first()
    )
    if row is None or not _days_are_in_force(row):
        return None
    now = timezone.now()
    shortened = bool(
        row.pending_days is not None
        and row.pending_effective_at is not None
        and row.pending_effective_at <= now
    )
    effective = chosen_window_days(row, now)
    if effective is None:
        return None
    plan_cfg = _call_with_strict(
        _resolve_plan_config_for_org_id, str(org_id), row=row, strict=True
    )
    if runs_cloud():
        if plan_cfg is not None:
            effective = min(effective, _max_allowed_days(plan_cfg))
        agreed = _call_with_strict(
            _resolve_active_contract_retention_days,
            str(org_id),
            "gateway_logs",
            plan_cfg=plan_cfg,
            strict=True,
        )
        return None if agreed is None else _positive_int(max(agreed, effective))
    if plan_cfg is None or not _is_chosen_gateway_log_window(
        str(org_id), effective, plan_cfg, shortened=shortened, strict=True
    ):
        return None
    return _positive_int(effective)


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
    entitlement_days: int | None | object = _UNSET_ENTITLEMENT,
) -> int | None:
    """Return the effective gateway request-log retention window in days.

    The stricter (shorter) of the organization retention policy (``gateway_logs``)
    and ``AgentccOrgConfig.privacy.retention.request_log_days`` wins. The plan's
    window (``retention_gateway_logs_days``) competes only while plan windows are
    enforced. None: nothing expires.
    """
    privacy_days = entered_log_days(org_id, privacy)
    org_policy_days = resolve_org_gateway_log_policy_days(str(org_id))
    ent_days = (
        _entitlement_gateway_log_days(str(org_id))
        if entitlement_days is _UNSET_ENTITLEMENT
        else _positive_int(entitlement_days)
    )
    candidates = [
        d for d in (org_policy_days, ent_days, privacy_days) if d is not None and d > 0
    ]
    return min(candidates) if candidates else None


def request_log_expired(org: Any, started_at: datetime | None) -> bool:
    """Whether the purge deletes, or has deleted, a log of ``org`` this old."""
    from agentcc.models import AgentccOrgConfig

    if started_at is None or not retention_deletes(entered=True):
        return False
    config = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .only("privacy")
        .first()
    )
    privacy = config.privacy if config else None
    if not retention_deletes():
        days = entered_log_days(org.pk, privacy)
        return days is not None and started_at < timezone.now() - timedelta(days=days)
    try:
        days = resolve_org_gateway_log_retention_days(str(org.pk), privacy=privacy)
    except Exception:  # noqa: BLE001 - kept until its days are known
        logger.warning(
            "gateway_log_retention_lookup_failed", org_id=str(org.pk), exc_info=True
        )
        # The shortest of all days counts, so the entered ones hold whatever the plan is.
        days = entered_log_days(org.pk, privacy)
    return days is not None and started_at < timezone.now() - timedelta(days=days)


def add_to_spend_ledger(request_log: Any) -> None:
    """Add the spend of a request whose log is deleted to ``AgentccSpendLedger``."""
    with transaction.atomic():
        _rollup_locked_request_log_rows(
            [tuple(getattr(request_log, field) for field in _LEDGER_SOURCE_FIELDS)]
        )


# The request log fields that _rollup_locked_request_log_rows reads, in order.
_LEDGER_SOURCE_FIELDS = (
    "pk",
    "organization_id",
    "started_at",
    "deleted",
    "cache_hit",
    "api_key_id",
    "metadata",
    "user_id",
    "model",
    "cost",
)


def _rollup_locked_request_log_rows(locked_rows: list[tuple[Any, ...]]) -> None:
    """Upsert billable spend from locked expired logs into ``AgentccSpendLedger``.

    Caller MUST hold an active ``transaction.atomic()`` covering both this
    upsert and the deletion of the locked ``AgentccRequestLog`` rows so spend is
    neither lost nor double-counted across crashes or concurrent purge runs.
    """
    from agentcc.models import AgentccSpendLedger

    totals: dict[tuple[Any, ...], list[Any]] = {}
    for (
        _pk,
        org_id,
        started_at,
        deleted,
        cache_hit,
        raw_api_key_id,
        metadata,
        raw_user_id,
        raw_model,
        raw_cost,
    ) in locked_rows:
        if deleted or cache_hit or started_at is None or raw_cost is None:
            continue
        cost = Decimal(raw_cost)
        if cost <= 0:
            continue
        spend_date = (
            started_at.astimezone(UTC).date()
            if started_at.tzinfo is not None
            else started_at.date()
        )
        api_key_id = str(raw_api_key_id or "")[:255]
        raw_key_name = (
            metadata.get("auth_key_name") if isinstance(metadata, Mapping) else None
        )
        key_name = (
            raw_key_name[:255] if isinstance(raw_key_name, str) and raw_key_name else ""
        )
        user_id = str(raw_user_id or "")[:255]
        model = str(raw_model or "")[:255]
        key = (org_id, spend_date, api_key_id, key_name, user_id, model)
        acc = totals.get(key)
        if acc is None:
            totals[key] = [cost, 1]
        else:
            acc[0] += cost
            acc[1] += 1

    if not totals:
        return

    table = AgentccSpendLedger._meta.db_table
    now = timezone.now()
    columns = (
        "id, created_at, updated_at, deleted, organization_id, spend_date, "
        "api_key_id, key_name, user_id, model, request_count, cost"
    )
    items = list(totals.items())
    with connection.cursor() as cursor:
        for offset in range(0, len(items), _LEDGER_UPSERT_CHUNK_SIZE):
            chunk = items[offset : offset + _LEDGER_UPSERT_CHUNK_SIZE]
            placeholders: list[str] = []
            params: list[Any] = []
            for (
                org_id,
                spend_date,
                api_key_id,
                key_name,
                user_id,
                model,
            ), (cost_total, req_count) in chunk:
                placeholders.append("(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
                params.extend(
                    [
                        uuid.uuid4(),
                        now,
                        now,
                        False,
                        org_id,
                        spend_date,
                        api_key_id,
                        key_name,
                        user_id,
                        model,
                        req_count,
                        cost_total,
                    ]
                )
            sql = (
                f"INSERT INTO {table} AS t ({columns}) VALUES {', '.join(placeholders)} "  # noqa: S608 - table and columns are internal constants
                "ON CONFLICT (organization_id, spend_date, api_key_id, key_name, user_id, model) "
                "DO UPDATE SET "
                "request_count = t.request_count + EXCLUDED.request_count, "
                "cost = t.cost + EXCLUDED.cost, "
                "updated_at = EXCLUDED.updated_at"
            )
            cursor.execute(sql, params)


def _rollup_and_delete_request_log_batch(batch_ids: list[Any], *, manager: Any) -> int:
    """Roll up billable spend from expired request logs and delete them atomically."""
    if not batch_ids:
        return 0
    from agentcc.models import AgentccRequestLog

    with transaction.atomic():
        # Lock only rows still present, without sorting (ORDER BY would scan
        # retained logs and breaks retention ordering guarantees).
        locked_rows = list(
            AgentccRequestLog._base_manager.select_for_update(skip_locked=True)
            .filter(pk__in=batch_ids)
            .order_by()
            .values_list(*_LEDGER_SOURCE_FIELDS)
        )
        if not locked_rows:
            return 0
        locked_pks = [row[0] for row in locked_rows]
        _rollup_locked_request_log_rows(locked_rows)
        _, per_model = manager.filter(pk__in=locked_pks).only("pk").delete()
        return int(per_model.get(AgentccRequestLog._meta.label, 0))


def _expired_request_logs(org_id: str, cutoff: datetime) -> Q:
    return Q(organization_id=org_id) & (
        Q(started_at__lt=cutoff) | Q(started_at__isnull=True, created_at__lt=cutoff)
    )


def _count_expired_request_logs(
    org_id: str, days: int, *, now: datetime
) -> Iterator[Expired]:
    from agentcc.models import AgentccRequestLog, AgentccRequestOutcome

    cutoff = now - timedelta(days=days)
    for data, model, condition, date in (
        (
            "gateway_logs",
            AgentccRequestLog,
            _expired_request_logs(org_id, cutoff),
            Coalesce("started_at", "created_at"),
        ),
        (
            "gateway_outcomes",
            AgentccRequestOutcome,
            Q(organization_id=org_id, occurred_at__lt=cutoff),
            "occurred_at",
        ),
    ):
        yield Expired(org_id, data, days, **count_expired(model, condition, date))


def _delete_expired_request_logs_for_org(
    org_id: str,
    cutoff: datetime,
    *,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> int:
    from agentcc.models import AgentccRequestLog, AgentccRequestOutcome

    manager = (
        getattr(AgentccRequestLog, "no_workspace_objects", None)
        or AgentccRequestLog.objects
    )
    # Unordered, as in _purge: newest first would read every log that is kept
    # before the first expired one, for each batch.
    expired_qs = manager.filter(_expired_request_logs(org_id, cutoff)).order_by()
    deleted_total = 0
    while True:
        batch_ids = list(expired_qs.values_list("id", flat=True)[:batch_size])
        if not batch_ids:
            break
        deleted_count = _rollup_and_delete_request_log_batch(batch_ids, manager=manager)
        deleted_total += deleted_count
        if deleted_count == 0 or len(batch_ids) < batch_size:
            break
    # An outcome event ages out with the request log it describes. The count
    # returned stays the request logs alone.
    _purge(
        AgentccRequestOutcome,
        Q(organization_id=org_id, occurred_at__lt=cutoff),
        batch_size,
    )
    return deleted_total


def spend_request_logs() -> QuerySet[Any]:
    """Every org's live request logs for a sum of money.

    Expired logs are rolled up into ``AgentccSpendLedger`` before deletion, so
    sums of money read live rows from ``AgentccRequestLog`` alongside the ledger
    and unstored metric buckets.
    """
    from agentcc.models import AgentccRequestLog

    return AgentccRequestLog._base_manager.filter(deleted=False)


def log_days_entered_by(org_id: str) -> int | None:
    """The days that somebody saved in the gateway settings of the organization."""
    from agentcc.models import AgentccOrgConfig

    config = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=org_id, deleted=False, is_active=True
    ).first()
    return entered_log_days(org_id, config.privacy) if config is not None else None


@dataclass(frozen=True)
class _LogWindow:
    """``days``: how long the logs of an organization are kept."""

    days: int
    # By these the job deletes. None, or more than ``days``: it counts the rest.
    deletes_after: int | None


def _log_windows(failed_orgs: set[str]) -> Iterator[tuple[str, _LogWindow]]:
    """Each organization with a window. One whose plan cannot be read is added to
    ``failed_orgs``, and has only the days that it entered itself."""
    from agentcc.models import AgentccOrgConfig

    config_manager = (
        getattr(AgentccOrgConfig, "no_workspace_objects", None)
        or AgentccOrgConfig.objects
    )
    privacy_by_org: dict[str, Any] = {}
    for cfg in config_manager.filter(deleted=False, is_active=True).only(
        "organization_id", "privacy"
    ):
        privacy_by_org[str(cfg.organization_id)] = cfg.privacy

    policy_org_ids: set[str] = set()
    entitlement_by_org: dict[str, int] = {}
    try:
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
        from ee.usage.services.data_retention_enforcement import (
            plan_entitlement_retention_days_by_org,
        )

        policy_org_ids = {
            str(org_id)
            for org_id in OrganizationRetentionPolicy.objects.filter(
                data_type="gateway_logs",
                deleted=False,
            ).values_list("organization_id", flat=True)
        }
        entitlement_by_org = plan_entitlement_retention_days_by_org(
            "gateway_logs", failed=failed_orgs
        )
    except ImportError:
        pass

    for org_id in sorted(
        set(privacy_by_org) | policy_org_ids | set(entitlement_by_org)
    ):
        privacy = privacy_by_org.get(org_id)
        effective_days: int | None = None
        plan_is_known = org_id not in failed_orgs
        if plan_is_known:
            try:
                effective_days = resolve_org_gateway_log_retention_days(
                    org_id,
                    privacy=privacy,
                    entitlement_days=entitlement_by_org.get(org_id),
                )
            except Exception:  # noqa: BLE001 - isolate per-org failures
                logger.exception("gateway_log_retention_lookup_failed", org_id=org_id)
                failed_orgs.add(org_id)
                plan_is_known = False
        try:
            if not plan_is_known:
                effective_days = entered_log_days(org_id, privacy)
            if effective_days is None:
                continue
            yield (
                org_id,
                _LogWindow(
                    effective_days,
                    effective_days
                    if retention_deletes()
                    else deleting_log_days(org_id, privacy),
                ),
            )
        except Exception:  # noqa: BLE001 - isolate per-org failures
            logger.exception("gateway_log_retention_failed", org_id=org_id)
            failed_orgs.add(org_id)


def expired_request_logs(failed_orgs: set[str]) -> Iterator[Expired]:
    """What the nightly job finds past the days of each organization. Deletes nothing."""
    now = timezone.now()
    for org_id, window in _log_windows(failed_orgs):
        yield from _count_expired_request_logs(org_id, window.days, now=now)


def purge_expired_request_logs(
    *,
    now: datetime | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
) -> dict[str, dict[str, int]]:
    """Delete gateway request logs past each org's effective retention window.

    Considers every organization that has either an ``AgentccOrgConfig`` or an
    active ``OrganizationRetentionPolicy`` for ``gateway_logs``. When the plan of one
    cannot be read, only the days that it entered itself are applied: the shortest of
    all days counts, so they hold whatever the plan is. One that fails does not stop the
    others, and ``RetentionPurgeError`` is raised at the end.

    While ``retention_deletes`` says no, expired logs are counted and logged instead.
    """
    current_time = now or timezone.now()
    failed_orgs: set[str] = set()
    results: dict[str, dict[str, int]] = {}
    for org_id, window in _log_windows(failed_orgs):
        try:
            if window.deletes_after is not None:
                cutoff = current_time - timedelta(days=window.deletes_after)
                deleted = _delete_expired_request_logs_for_org(
                    org_id, cutoff, batch_size=batch_size
                )
                results[org_id] = {"request_logs": deleted}
            if window.deletes_after != window.days:
                for expired in _count_expired_request_logs(
                    org_id, window.days, now=current_time
                ):
                    log_would_delete(expired)
        except Exception:  # noqa: BLE001 - isolate per-org failures
            logger.exception("gateway_log_retention_failed", org_id=org_id)
            failed_orgs.add(org_id)
    _raise_if_any_failed(failed_orgs)
    return results


# --- Per-org request record retention and budget floor helpers ---

PURGE_BATCH_SIZE = 5000
AUDIT_ACTION_RETENTION_PURGE = "agentcc.retention_purge"


class RetentionPurgeError(Exception):
    """The purge failed for at least one org; every other org was purged."""


def _raise_if_any_failed(failed_orgs: Collection[str]) -> None:
    if failed_orgs:
        raise RetentionPurgeError(
            f"Retention purge failed for {len(failed_orgs)} org(s)"
        )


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


def entered_retention(org_id: Any, privacy: Any) -> RetentionPolicy:
    """The entered TTLs that records are deleted by, see ``entered_log_days``."""
    entered = retention_policy(privacy)
    if not entered.is_set:
        return entered
    saved = _saved_log_retention(org_id)
    log_days = _still_entered(
        entered.request_log_days, saved.request_log_days if saved else None
    )
    retention = privacy["retention"]
    if _days(retention.get("attempt_days")) is None:
        return RetentionPolicy(log_days, log_days)
    return RetentionPolicy(
        log_days,
        _still_entered(entered.attempt_days, saved.attempt_days if saved else None),
    )


def _stricter_days(first: int | None, second: int | None) -> int | None:
    candidates = [d for d in (first, second) if d is not None]
    return min(candidates) if candidates else None


def purge_expired_request_records(
    *, now: datetime | None = None, batch_size: int = PURGE_BATCH_SIZE
) -> dict[str, dict[str, int]]:
    """Purge expired gateway request records for every org with a retention window.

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
    failed_orgs: set[str] = set()
    for cfg in configs:
        org = cfg.organization
        if not retention_deletes(entered=True):
            continue
        saved_days: int | None = None
        try:
            if retention_deletes():
                saved_days = resolve_org_gateway_log_policy_days(str(org.pk))
        except Exception:  # noqa: BLE001 - the entered days hold whatever the plan is
            logger.exception("gateway_log_retention_lookup_failed", org_id=str(org.pk))
            failed_orgs.add(str(org.pk))
        try:
            policy = entered_retention(cfg.organization_id, cfg.privacy)
            effective = RetentionPolicy(
                _stricter_days(policy.request_log_days, saved_days),
                _stricter_days(policy.attempt_days, saved_days),
            )
            if not effective.is_set:
                continue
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
            failed_orgs.add(str(org.pk))
    _raise_if_any_failed(failed_orgs)
    return purged


def purge_org_request_records(
    org: Any,
    policy: RetentionPolicy,
    *,
    now: datetime | None = None,
    batch_size: int = PURGE_BATCH_SIZE,
) -> dict[str, int]:
    """Purge one organization's expired request logs, outcomes and attempts."""
    from agentcc import models as agentcc_models

    current_time = now or timezone.now()
    counts = {"logs": 0, "outcomes": 0, "attempts": 0}
    request_log_model = agentcc_models.AgentccRequestLog
    outcome_model = getattr(agentcc_models, "AgentccRequestOutcome", None)
    attempt_model = getattr(agentcc_models, "AgentccRequestAttempt", None)

    if policy.request_log_days is not None:
        cutoff = current_time - timedelta(days=policy.request_log_days)
        counts["logs"] = _purge_request_logs(
            request_log_model,
            Q(organization=org)
            & (
                Q(started_at__lt=cutoff)
                | Q(started_at__isnull=True, created_at__lt=cutoff)
            ),
            batch_size,
        )
        if outcome_model is not None:
            counts["outcomes"] = _purge(
                outcome_model,
                Q(organization=org, occurred_at__lt=cutoff),
                batch_size,
            )
    if policy.attempt_days is not None and attempt_model is not None:
        cutoff = current_time - timedelta(days=policy.attempt_days)
        counts["attempts"] = _purge(
            attempt_model,
            Q(organization=org, created_at__lt=cutoff),
            batch_size,
        )
    return counts


def _purge_request_logs(model: Any, condition: Q, batch_size: int) -> int:
    """Roll up billable spend and delete expired request logs batch by batch."""
    deleted = 0
    rows = model._base_manager.filter(condition).order_by()
    while True:
        pks = list(rows.values_list("pk", flat=True)[:batch_size])
        if not pks:
            return deleted
        batch_deleted = _rollup_and_delete_request_log_batch(
            pks, manager=model._base_manager
        )
        deleted += batch_deleted
        if batch_deleted == 0 or len(pks) < batch_size:
            return deleted


def _purge(model: Any, condition: Q, batch_size: int) -> int:
    """Delete the rows matching condition, batch_size primary keys at a time.

    The base manager sees soft-deleted rows too, and the default ordering is
    dropped so each batch is an index range read, not a sort.
    """
    deleted = 0
    rows = model._base_manager.filter(condition).order_by()
    while True:
        pks = list(rows.values_list("pk", flat=True)[:batch_size])
        if not pks:
            return deleted
        deleted += _delete_batch(model, pks)
        if len(pks) < batch_size:
            return deleted


def _delete_batch(model: Any, pks: list[Any]) -> int:
    """Delete one batch of model rows; returns how many of them went."""
    _, per_model = model._base_manager.filter(pk__in=pks).only("pk").delete()
    return int(per_model.get(model._meta.label, 0))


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
