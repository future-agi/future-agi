from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessJob, SandboxSlot
from simulate.services.sandbox_limits import (
    default_org_hosted_job_limit,
    effective_platform_limit,
    pre_resolve_org_limits,
    wait_poll_bounds,
)

logger = structlog.get_logger(__name__)

_ADMISSION_LOCK_KEY = "simulate.sandbox_admission"
WAIT_STALENESS_SECONDS = 300
_PROVIDER_COOLDOWN_KEY = "sandbox:provider_cooldown_until"
_PROVIDER_COOLDOWN_MAX_SECONDS = 10.0
_LEASE_MARGIN_SECONDS = 60
_PRUNE_AGE_DAYS = 7
_PRUNE_BATCH = 1000
CAPACITY_WAIT_FROM_KEY = "capacity_wait_from"
CAPACITY_WAIT_FROM_RETRY = "retry_wait"

_LIVE_SLOT_STATES = (SandboxSlot.State.ACQUIRING, SandboxSlot.State.ACTIVE)
_PENDING_SLOT_STATES = (SandboxSlot.State.WAITING, SandboxSlot.State.ACQUIRING)


class SandboxCapacityDeferred(Exception):
    def __init__(
        self,
        message: str = "sandbox capacity temporarily unavailable",
        *,
        retry_after_seconds: float = 5.0,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = float(retry_after_seconds)


class AgentReadingCapacityDeferred(Exception):
    def __init__(
        self,
        message: str = "agent reading deferred until sandbox capacity frees",
        *,
        retry_after_seconds: float = 15.0,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = float(retry_after_seconds)


@dataclass(frozen=True)
class HostedSlotDecision:
    admitted: bool
    slot_id: str | None = None
    canceled: bool = False
    settled: bool = False
    attempt_id: str | None = None
    wait_reason: str = ""
    queue_position: int | None = None
    retry_after_seconds: float = 0.0


@dataclass(frozen=True)
class _WaitCandidate:
    owner_id: str
    organization_id: UUID | None
    is_fix_check_run: bool
    enqueued_at: datetime
    slot_id: UUID
    wait_reason: str
    retry_after_at: datetime | None


def acquire_admission_advisory_lock() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [_ADMISSION_LOCK_KEY],
        )


def _expire_stale_leases(now: datetime) -> int:
    return SandboxSlot.no_workspace_objects.filter(
        state__in=_LIVE_SLOT_STATES,
        lease_expires_at__isnull=False,
        lease_expires_at__lte=now,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason="lease_expired",
        updated_at=now,
    )


def clear_provider_cooldown() -> None:
    try:
        cache.delete(_PROVIDER_COOLDOWN_KEY)
    except Exception:
        logger.warning("sandbox_provider_cooldown_clear_failed", exc_info=True)


def set_provider_cooldown(seconds: float) -> None:
    clamped = max(1.0, min(float(seconds), _PROVIDER_COOLDOWN_MAX_SECONDS))
    until = (timezone.now() + timedelta(seconds=clamped)).timestamp()
    try:
        cache.set(_PROVIDER_COOLDOWN_KEY, until, timeout=int(clamped) + 5)
    except Exception:
        logger.warning("sandbox_provider_cooldown_write_failed", exc_info=True)


def provider_cooldown_remaining(now: datetime | None = None) -> float:
    now = now or timezone.now()
    try:
        raw = cache.get(_PROVIDER_COOLDOWN_KEY)
    except Exception:
        logger.warning("sandbox_provider_cooldown_read_failed", exc_info=True)
        return 0.0
    if raw is None:
        return 0.0
    try:
        remaining = float(raw) - now.timestamp()
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(remaining, _PROVIDER_COOLDOWN_MAX_SECONDS))


def pre_resolve_waiting_org_limits(
    *, extra_org_id: UUID | str | None = None
) -> dict[UUID, int]:
    """Read waiting org IDs and resolve their plan limits before taking the advisory lock."""
    cutoff = timezone.now() - timedelta(seconds=WAIT_STALENESS_SECONDS)
    waiting_org_ids = list(
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            state=SandboxSlot.State.WAITING,
        )
        .filter(
            Q(wait_heartbeat_at__gte=cutoff)
            | Q(wait_heartbeat_at__isnull=True, enqueued_at__gte=cutoff)
        )
        .values_list("organization_id", flat=True)
        .distinct()
    )
    if extra_org_id is not None:
        waiting_org_ids.append(extra_org_id)
    return pre_resolve_org_limits(waiting_org_ids, strict_org_id=extra_org_id)


def _active_waiting_hosted_slots(now: datetime) -> list[SandboxSlot]:
    cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    return list(
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            state=SandboxSlot.State.WAITING,
        )
        .filter(
            Q(wait_heartbeat_at__gte=cutoff)
            | Q(wait_heartbeat_at__isnull=True, enqueued_at__gte=cutoff)
        )
        .order_by("enqueued_at", "id")
    )


def _live_slot_counts(
    now: datetime, *, exclude_slot_id: UUID | None = None
) -> tuple[int, dict[UUID, int], int]:
    qs = SandboxSlot.no_workspace_objects.filter(state__in=_LIVE_SLOT_STATES).filter(
        Q(lease_expires_at__isnull=True) | Q(lease_expires_at__gt=now)
    )
    if exclude_slot_id is not None:
        qs = qs.exclude(id=exclude_slot_id)
    rows = list(qs.values_list("kind", "organization_id"))
    u_platform = len(rows)
    org_hosted: dict[UUID, int] = defaultdict(int)
    active_hosted = 0
    for kind, org_id in rows:
        if kind == SandboxSlot.Kind.HOSTED_JOB:
            active_hosted += 1
            if org_id is not None:
                org_hosted[org_id] += 1
    return u_platform, dict(org_hosted), active_hosted


def rank_waiting_candidates(
    candidates: Iterable[_WaitCandidate],
    org_active_counts: dict[UUID, int],
    org_limits: dict[UUID, int],
) -> tuple[list[_WaitCandidate], dict[UUID | None, list[_WaitCandidate]]]:
    """Pure fair multi-org ordering shared by admission and live queue position reads."""
    fallback_limit = min(default_org_hosted_job_limit(), effective_platform_limit())
    by_org: dict[UUID | None, list[_WaitCandidate]] = defaultdict(list)
    for item in candidates:
        by_org[item.organization_id].append(item)

    org_queues: dict[UUID | None, list[_WaitCandidate]] = {}
    eligible_scored: list[tuple[int, datetime, UUID, _WaitCandidate]] = []

    for org_id, items in by_org.items():
        ordered = sorted(
            items,
            key=lambda c: (not c.is_fix_check_run, c.enqueued_at, c.slot_id),
        )
        org_queues[org_id] = ordered
        active = org_active_counts.get(org_id, 0) if org_id is not None else 0
        limit = (
            org_limits.get(org_id, fallback_limit)
            if org_id is not None
            else fallback_limit
        )
        for rank_in_org, item in enumerate(ordered):
            if active + rank_in_org < limit:
                eligible_scored.append(
                    (active + rank_in_org, item.enqueued_at, item.slot_id, item)
                )

    eligible_scored.sort(key=lambda t: (t[0], t[1], t[2]))
    eligible_queue = [t[3] for t in eligible_scored]
    return eligible_queue, org_queues


def _scoped_position(
    owner_id: str,
    organization_id: UUID | None,
    wait_reason: str,
    eligible_queue: list[_WaitCandidate],
    org_queues: dict[UUID | None, list[_WaitCandidate]],
) -> int:
    if wait_reason == SandboxSlot.WaitReason.ORG_CAPACITY:
        for idx, item in enumerate(org_queues.get(organization_id, ()), start=1):
            if item.owner_id == owner_id:
                return idx
    for idx, item in enumerate(eligible_queue, start=1):
        if item.owner_id == owner_id:
            return idx
    for idx, item in enumerate(org_queues.get(organization_id, ()), start=1):
        if item.owner_id == owner_id:
            return idx
    return 1


def _adaptive_poll_seconds(position: int, min_floor: float = 0.0) -> float:
    lo, hi = wait_poll_bounds()
    base = float(lo if position <= 5 else hi)
    return max(base, float(min_floor))


def _job_is_fix_check_run(job: HostedHarnessJob) -> bool:
    return bool(getattr(job, "fix_run_id", None))


def try_acquire_hosted_job_slot(
    job_id: UUID | str,
    *,
    create_timeout_seconds: int = 300,
) -> HostedSlotDecision:
    from simulate.services.hosted_harness import (
        TERMINAL_JOB_STATES,
        _settle_delivered_retry,
    )

    job_org_id = (
        HostedHarnessJob._base_manager.filter(id=job_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    org_limits = pre_resolve_waiting_org_limits(extra_org_id=job_org_id)

    now = timezone.now()
    platform_limit = effective_platform_limit()
    owner_key = str(job_id)

    with transaction.atomic():
        job = (
            HostedHarnessJob._base_manager.select_for_update().filter(id=job_id).first()
        )
        if (
            job is None
            or job.deleted
            or job.state in TERMINAL_JOB_STATES
            or job.cancel_requested_at is not None
        ):
            acquire_admission_advisory_lock()
            SandboxSlot.no_workspace_objects.filter(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=owner_key,
                state__in=_PENDING_SLOT_STATES,
            ).update(
                state=SandboxSlot.State.RELEASED,
                released_at=now,
                release_reason="canceled",
                updated_at=now,
            )
            return HostedSlotDecision(admitted=False, canceled=True)

        acquire_admission_advisory_lock()
        _expire_stale_leases(now)

        existing_pending = SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=owner_key,
            state__in=_PENDING_SLOT_STATES,
        ).first()

        # Reuse an already-ACQUIRING slot for this job if it is still live.
        if (
            existing_pending is not None
            and existing_pending.state == SandboxSlot.State.ACQUIRING
            and (
                existing_pending.lease_expires_at is None
                or existing_pending.lease_expires_at > now
            )
        ):
            existing_pending.acquired_at = now
            existing_pending.lease_expires_at = now + timedelta(
                seconds=create_timeout_seconds + _LEASE_MARGIN_SECONDS
            )
            existing_pending.save(
                update_fields=["acquired_at", "lease_expires_at", "updated_at"]
            )
            if job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY:
                job.state = HostedHarnessJob.State.ADMITTED
                job.current_stage = "admitted"
                job.save(update_fields=["state", "current_stage", "updated_at"])
            return HostedSlotDecision(admitted=True, slot_id=str(existing_pending.id))

        u_platform, org_active_counts, _ = _live_slot_counts(now)
        org_limit = org_limits.get(
            job.organization_id, min(default_org_hosted_job_limit(), platform_limit)
        )
        u_org = org_active_counts.get(job.organization_id, 0)
        free_platform_slots = max(0, platform_limit - u_platform)

        cooldown = provider_cooldown_remaining(now)
        slot_retry_wait = 0.0
        if (
            existing_pending is not None
            and existing_pending.retry_after_at is not None
            and existing_pending.retry_after_at > now
        ):
            slot_retry_wait = (existing_pending.retry_after_at - now).total_seconds()
        rate_limited = cooldown > 0.0 or slot_retry_wait > 0.0

        waiting_rows = _active_waiting_hosted_slots(now)
        candidates: list[_WaitCandidate] = []
        seen_self = False
        for row in waiting_rows:
            if row.owner_id == owner_key:
                seen_self = True
            candidates.append(
                _WaitCandidate(
                    owner_id=row.owner_id,
                    organization_id=row.organization_id,
                    is_fix_check_run=row.is_fix_check_run,
                    enqueued_at=row.enqueued_at,
                    slot_id=row.id,
                    wait_reason=row.wait_reason,
                    retry_after_at=row.retry_after_at,
                )
            )
        if not seen_self:
            virtual_id = existing_pending.id if existing_pending is not None else job.id
            candidates.append(
                _WaitCandidate(
                    owner_id=owner_key,
                    organization_id=job.organization_id,
                    is_fix_check_run=_job_is_fix_check_run(job),
                    enqueued_at=(
                        existing_pending.enqueued_at
                        if existing_pending is not None
                        else now
                    ),
                    slot_id=virtual_id,
                    wait_reason="",
                    retry_after_at=None,
                )
            )

        eligible_queue, org_queues = rank_waiting_candidates(
            candidates, org_active_counts, org_limits
        )
        ready_eligible = [
            c
            for c in eligible_queue
            if c.retry_after_at is None or c.retry_after_at <= now
        ]
        ready_top_owners = {c.owner_id for c in ready_eligible[:free_platform_slots]}

        if (
            not rate_limited
            and free_platform_slots > 0
            and u_org < org_limit
            and owner_key in ready_top_owners
        ):
            lease_exp = now + timedelta(
                seconds=create_timeout_seconds + _LEASE_MARGIN_SECONDS
            )
            if existing_pending is not None:
                existing_pending.state = SandboxSlot.State.ACQUIRING
                existing_pending.wait_reason = SandboxSlot.WaitReason.NONE
                existing_pending.retry_after_at = None
                existing_pending.acquired_at = now
                existing_pending.lease_expires_at = lease_exp
                existing_pending.save(
                    update_fields=[
                        "state",
                        "wait_reason",
                        "retry_after_at",
                        "acquired_at",
                        "lease_expires_at",
                        "updated_at",
                    ]
                )
                slot = existing_pending
            else:
                slot = SandboxSlot.no_workspace_objects.create(
                    organization_id=job.organization_id,
                    kind=SandboxSlot.Kind.HOSTED_JOB,
                    owner_id=owner_key,
                    is_fix_check_run=_job_is_fix_check_run(job),
                    state=SandboxSlot.State.ACQUIRING,
                    enqueued_at=now,
                    acquired_at=now,
                    lease_expires_at=lease_exp,
                )
            if job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY:
                job.state = HostedHarnessJob.State.ADMITTED
                job.current_stage = "admitted"
                job.save(update_fields=["state", "current_stage", "updated_at"])
            return HostedSlotDecision(admitted=True, slot_id=str(slot.id))

        # Before parking a RETRY_WAIT job in WAITING_FOR_CAPACITY, settle it if every
        # call already delivered its result so we create zero sandboxes.
        mark_retry_wait_origin = False
        if job.state == HostedHarnessJob.State.RETRY_WAIT:
            previous = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .filter(job=job, attempt_number=job.current_attempt_number)
                .first()
                if job.current_attempt_number
                else None
            )
            settled = _settle_delivered_retry(job, previous)
            if settled is not None:
                if existing_pending is not None:
                    existing_pending.state = SandboxSlot.State.RELEASED
                    existing_pending.released_at = now
                    existing_pending.release_reason = "retry_settled"
                    existing_pending.save(
                        update_fields=[
                            "state",
                            "released_at",
                            "release_reason",
                            "updated_at",
                        ]
                    )
                return HostedSlotDecision(
                    admitted=False, settled=True, attempt_id=str(settled.id)
                )
            mark_retry_wait_origin = True

        if rate_limited:
            wait_reason = SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED
        elif u_org >= org_limit and org_limit < platform_limit:
            wait_reason = SandboxSlot.WaitReason.ORG_CAPACITY
        else:
            wait_reason = SandboxSlot.WaitReason.PLATFORM_CAPACITY

        if existing_pending is not None:
            existing_pending.state = SandboxSlot.State.WAITING
            existing_pending.wait_reason = wait_reason
            existing_pending.wait_heartbeat_at = now
            existing_pending.save(
                update_fields=[
                    "state",
                    "wait_reason",
                    "wait_heartbeat_at",
                    "updated_at",
                ]
            )
            slot = existing_pending
        else:
            slot = SandboxSlot.no_workspace_objects.create(
                organization_id=job.organization_id,
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=owner_key,
                is_fix_check_run=_job_is_fix_check_run(job),
                state=SandboxSlot.State.WAITING,
                wait_reason=wait_reason,
                enqueued_at=now,
                wait_heartbeat_at=now,
            )

        if job.state in {
            HostedHarnessJob.State.RECEIVED,
            HostedHarnessJob.State.QUEUED,
            HostedHarnessJob.State.ADMITTED,
            HostedHarnessJob.State.RETRY_WAIT,
            HostedHarnessJob.State.WAITING_FOR_CAPACITY,
        }:
            update_fields = ["state", "current_stage", "updated_at"]
            if mark_retry_wait_origin:
                payload = dict(job.payload or {})
                metadata = dict(payload.get("metadata") or {})
                metadata[CAPACITY_WAIT_FROM_KEY] = CAPACITY_WAIT_FROM_RETRY
                payload["metadata"] = metadata
                job.payload = payload
                update_fields.append("payload")
            job.state = HostedHarnessJob.State.WAITING_FOR_CAPACITY
            job.current_stage = HostedHarnessJob.State.WAITING_FOR_CAPACITY
            job.save(update_fields=update_fields)

        pos = _scoped_position(
            owner_key, job.organization_id, wait_reason, eligible_queue, org_queues
        )
        poll_delay = _adaptive_poll_seconds(
            pos, min_floor=max(cooldown, slot_retry_wait)
        )
        return HostedSlotDecision(
            admitted=False,
            slot_id=str(slot.id),
            wait_reason=wait_reason,
            queue_position=pos,
            retry_after_seconds=poll_delay,
        )


def acquire_platform_slot(
    kind: str,
    owner_id: str,
    *,
    organization_id: UUID | None = None,
    lease_seconds: int = 360,
    max_kind_concurrent: int | None = None,
    caller_enqueued_at: datetime | None = None,
    pre_resolved_org_limits: dict[UUID, int] | None = None,
    is_fix_check_run: bool = False,
) -> SandboxSlot | None:
    """Acquire a shared platform slot for any non-hosted sandbox kind (or inline fallback)."""
    org_limits = (
        pre_resolved_org_limits
        if pre_resolved_org_limits is not None
        else pre_resolve_waiting_org_limits()
    )
    now = timezone.now()
    caller_ts = caller_enqueued_at or now
    platform_limit = effective_platform_limit()
    fallback_org_limit = min(default_org_hosted_job_limit(), platform_limit)

    with transaction.atomic():
        acquire_admission_advisory_lock()
        _expire_stale_leases(now)

        if provider_cooldown_remaining(now) > 0.0:
            return None

        existing_pending = SandboxSlot.no_workspace_objects.filter(
            kind=kind,
            owner_id=owner_id,
            state__in=_PENDING_SLOT_STATES,
        ).first()

        # Reuse an existing live ACQUIRING slot for the same (kind, owner_id) across retries.
        if (
            existing_pending is not None
            and existing_pending.state == SandboxSlot.State.ACQUIRING
            and (
                existing_pending.lease_expires_at is None
                or existing_pending.lease_expires_at > now
            )
        ):
            existing_pending.acquired_at = now
            existing_pending.lease_expires_at = now + timedelta(seconds=lease_seconds)
            existing_pending.save(
                update_fields=["acquired_at", "lease_expires_at", "updated_at"]
            )
            return existing_pending

        exclude_id = existing_pending.id if existing_pending is not None else None
        u_platform, org_active_counts, active_hosted = _live_slot_counts(
            now, exclude_slot_id=exclude_id
        )
        free_platform_slots = platform_limit - u_platform
        if free_platform_slots <= 0:
            return None

        if max_kind_concurrent is not None:
            kind_live_qs = SandboxSlot.no_workspace_objects.filter(
                kind=kind,
                state__in=_LIVE_SLOT_STATES,
            ).filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__gt=now))
            if exclude_id is not None:
                kind_live_qs = kind_live_qs.exclude(id=exclude_id)
            if kind_live_qs.count() >= max_kind_concurrent:
                return None

        # Non-hosted callers yield so polling hosted jobs are never starved.
        if kind != SandboxSlot.Kind.HOSTED_JOB:
            waiting_hosted = _active_waiting_hosted_slots(now)
            ready_hosted_count = 0
            oldest_ready_enqueued: datetime | None = None
            for w in waiting_hosted:
                if w.retry_after_at is not None and w.retry_after_at > now:
                    continue
                w_org_active = (
                    org_active_counts.get(w.organization_id, 0)
                    if w.organization_id is not None
                    else 0
                )
                w_org_limit = (
                    org_limits.get(w.organization_id, fallback_org_limit)
                    if w.organization_id is not None
                    else fallback_org_limit
                )
                if w_org_active < w_org_limit:
                    ready_hosted_count += 1
                    if (
                        oldest_ready_enqueued is None
                        or w.enqueued_at < oldest_ready_enqueued
                    ):
                        oldest_ready_enqueued = w.enqueued_at

            if ready_hosted_count >= free_platform_slots:
                hosted_floor = max(1, platform_limit // 2)
                if active_hosted < hosted_floor:
                    return None
                if (
                    oldest_ready_enqueued is not None
                    and oldest_ready_enqueued < caller_ts
                ):
                    return None

        lease_exp = now + timedelta(seconds=lease_seconds)
        if existing_pending is not None:
            existing_pending.state = SandboxSlot.State.ACQUIRING
            existing_pending.organization_id = organization_id
            existing_pending.wait_reason = SandboxSlot.WaitReason.NONE
            existing_pending.retry_after_at = None
            existing_pending.acquired_at = now
            existing_pending.lease_expires_at = lease_exp
            existing_pending.save(
                update_fields=[
                    "state",
                    "organization_id",
                    "wait_reason",
                    "retry_after_at",
                    "acquired_at",
                    "lease_expires_at",
                    "updated_at",
                ]
            )
            return existing_pending

        return SandboxSlot.no_workspace_objects.create(
            organization_id=organization_id,
            kind=kind,
            owner_id=owner_id,
            is_fix_check_run=is_fix_check_run,
            state=SandboxSlot.State.ACQUIRING,
            enqueued_at=caller_ts,
            acquired_at=now,
            lease_expires_at=lease_exp,
        )


def refresh_acquiring_lease(slot_id: UUID | str | None, *, ttl_seconds: int) -> bool:
    if not slot_id:
        return False
    now = timezone.now()
    updated = SandboxSlot.no_workspace_objects.filter(
        id=slot_id,
        state=SandboxSlot.State.ACQUIRING,
    ).update(
        lease_expires_at=now + timedelta(seconds=ttl_seconds),
        updated_at=now,
    )
    return updated > 0


def activate_slot(
    slot_id: UUID | str | None,
    *,
    provider_ref: str,
    ttl_seconds: int,
    kind: str | None = None,
    owner_id: str | None = None,
    organization_id: UUID | None = None,
    is_fix_check_run: bool = False,
) -> bool:
    if not provider_ref:
        return False
    now = timezone.now()
    lease_exp = now + timedelta(seconds=int(ttl_seconds) + _LEASE_MARGIN_SECONDS)
    if slot_id:
        updated = SandboxSlot.no_workspace_objects.filter(
            id=slot_id,
            state=SandboxSlot.State.ACQUIRING,
        ).update(
            state=SandboxSlot.State.ACTIVE,
            provider_ref=provider_ref,
            lease_expires_at=lease_exp,
            updated_at=now,
        )
        if updated > 0:
            return True

    # If a slow create() outlived the ACQUIRING lease, keep the live sandbox counted.
    if SandboxSlot.no_workspace_objects.filter(
        provider_ref=provider_ref, state=SandboxSlot.State.ACTIVE
    ).update(lease_expires_at=lease_exp, updated_at=now):
        return True

    if (kind is None or owner_id is None) and slot_id:
        prior = (
            SandboxSlot._base_manager.filter(id=slot_id)
            .values("kind", "owner_id", "organization_id", "is_fix_check_run")
            .first()
        )
        if prior is not None:
            kind = kind or prior["kind"]
            owner_id = owner_id or prior["owner_id"]
            organization_id = (
                organization_id
                if organization_id is not None
                else prior["organization_id"]
            )
            is_fix_check_run = is_fix_check_run or bool(prior["is_fix_check_run"])

    if not kind or not owner_id:
        logger.warning(
            "sandbox_slot_activate_fallback_missing_metadata",
            slot_id=str(slot_id) if slot_id else None,
            provider_ref=provider_ref,
        )
        return False

    logger.warning(
        "sandbox_slot_activate_fallback_insert",
        slot_id=str(slot_id) if slot_id else None,
        provider_ref=provider_ref,
        kind=kind,
        owner_id=owner_id,
    )
    SandboxSlot.no_workspace_objects.create(
        organization_id=organization_id,
        kind=kind,
        owner_id=owner_id,
        is_fix_check_run=is_fix_check_run,
        provider_ref=provider_ref,
        state=SandboxSlot.State.ACTIVE,
        enqueued_at=now,
        acquired_at=now,
        lease_expires_at=lease_exp,
    )
    return True


def renew_slot_lease(provider_ref: str | None, ttl_seconds: int) -> int:
    if not provider_ref:
        return 0
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        provider_ref=provider_ref,
        state=SandboxSlot.State.ACTIVE,
    ).update(
        lease_expires_at=now
        + timedelta(seconds=int(ttl_seconds) + _LEASE_MARGIN_SECONDS),
        updated_at=now,
    )


def defer_slot_for_rate_limit(
    slot_id: UUID | str | None,
    *,
    job: HostedHarnessJob | None = None,
    retry_after_seconds: float = 5.0,
) -> None:
    from simulate.services.hosted_harness import TERMINAL_JOB_STATES

    now = timezone.now()
    delay = max(1.0, float(retry_after_seconds))
    set_provider_cooldown(min(delay, _PROVIDER_COOLDOWN_MAX_SECONDS))
    with transaction.atomic():
        locked: HostedHarnessJob | None = None
        if job is not None:
            # Lock HostedHarnessJob before the admission advisory lock to match
            # try_acquire_hosted_job_slot and request_cancellation (avoids AB-BA deadlock).
            locked = (
                HostedHarnessJob._base_manager.select_for_update()
                .filter(id=job.id)
                .first()
            )
        acquire_admission_advisory_lock()

        if job is not None and (
            locked is None
            or locked.deleted
            or locked.state in TERMINAL_JOB_STATES
            or locked.cancel_requested_at is not None
        ):
            if slot_id:
                release_slot(slot_id, reason="canceled")
            SandboxSlot.no_workspace_objects.filter(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=str(job.id),
                state__in=_PENDING_SLOT_STATES,
            ).update(
                state=SandboxSlot.State.RELEASED,
                released_at=now,
                release_reason="canceled",
                updated_at=now,
            )
            return

        updated = 0
        if slot_id:
            updated = SandboxSlot.no_workspace_objects.filter(
                id=slot_id,
                state__in=_PENDING_SLOT_STATES,
            ).update(
                state=SandboxSlot.State.WAITING,
                wait_reason=SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED,
                wait_heartbeat_at=now,
                retry_after_at=now + timedelta(seconds=delay),
                acquired_at=None,
                lease_expires_at=None,
                updated_at=now,
            )
        if not updated and locked is not None:
            SandboxSlot.no_workspace_objects.update_or_create(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=str(locked.id),
                state__in=_PENDING_SLOT_STATES,
                defaults={
                    "organization_id": locked.organization_id,
                    "is_fix_check_run": _job_is_fix_check_run(locked),
                    "state": SandboxSlot.State.WAITING,
                    "wait_reason": SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED,
                    "wait_heartbeat_at": now,
                    "retry_after_at": now + timedelta(seconds=delay),
                    "acquired_at": None,
                    "lease_expires_at": None,
                },
            )
        if (
            locked is not None
            and not locked.deleted
            and locked.cancel_requested_at is None
            and locked.state
            in {
                HostedHarnessJob.State.RECEIVED,
                HostedHarnessJob.State.QUEUED,
                HostedHarnessJob.State.ADMITTED,
                HostedHarnessJob.State.RETRY_WAIT,
                HostedHarnessJob.State.WAITING_FOR_CAPACITY,
            }
        ):
            update_fields = ["state", "current_stage", "updated_at"]
            if locked.state == HostedHarnessJob.State.RETRY_WAIT:
                payload = dict(locked.payload or {})
                metadata = dict(payload.get("metadata") or {})
                metadata[CAPACITY_WAIT_FROM_KEY] = CAPACITY_WAIT_FROM_RETRY
                payload["metadata"] = metadata
                locked.payload = payload
                update_fields.append("payload")
            locked.state = HostedHarnessJob.State.WAITING_FOR_CAPACITY
            locked.current_stage = HostedHarnessJob.State.WAITING_FOR_CAPACITY
            locked.save(update_fields=update_fields)


def release_slot(slot_id: UUID | str | None, *, reason: str = "released") -> int:
    if not slot_id:
        return 0
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        id=slot_id,
        state__in=(
            SandboxSlot.State.WAITING,
            SandboxSlot.State.ACQUIRING,
            SandboxSlot.State.ACTIVE,
        ),
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )


def release_acquiring_slot(
    kind: str, owner_id: str, *, reason: str = "released"
) -> int:
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        owner_id=owner_id,
        state=SandboxSlot.State.ACQUIRING,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )


def release_pending_slots(kind: str, owner_id: str, *, reason: str = "released") -> int:
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        owner_id=owner_id,
        state__in=_PENDING_SLOT_STATES,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )


def release_slot_by_provider_ref(
    provider_ref: str | None, *, reason: str = "deleted"
) -> int:
    if not provider_ref:
        return 0
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        provider_ref=provider_ref,
        state__in=_LIVE_SLOT_STATES,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )


def upsert_waiting_slot(
    kind: str,
    owner_id: str,
    *,
    organization_id: UUID | None = None,
    wait_reason: str = SandboxSlot.WaitReason.PLATFORM_CAPACITY,
    retry_after_seconds: float | None = None,
) -> SandboxSlot:
    now = timezone.now()
    retry_after_at = (
        now + timedelta(seconds=max(1.0, float(retry_after_seconds)))
        if retry_after_seconds is not None
        else None
    )
    with transaction.atomic():
        acquire_admission_advisory_lock()
        existing = SandboxSlot.no_workspace_objects.filter(
            kind=kind,
            owner_id=owner_id,
            state__in=_PENDING_SLOT_STATES,
        ).first()
        if existing is not None:
            existing.state = SandboxSlot.State.WAITING
            existing.wait_reason = wait_reason
            existing.wait_heartbeat_at = now
            existing.retry_after_at = retry_after_at
            existing.acquired_at = None
            existing.lease_expires_at = None
            existing.save(
                update_fields=[
                    "state",
                    "wait_reason",
                    "wait_heartbeat_at",
                    "retry_after_at",
                    "acquired_at",
                    "lease_expires_at",
                    "updated_at",
                ]
            )
            return existing
        return SandboxSlot.no_workspace_objects.create(
            organization_id=organization_id,
            kind=kind,
            owner_id=owner_id,
            state=SandboxSlot.State.WAITING,
            wait_reason=wait_reason,
            enqueued_at=now,
            wait_heartbeat_at=now,
            retry_after_at=retry_after_at,
        )


def has_fresh_waiting_slot(
    kind: str,
    *,
    owner_id: str | None = None,
    owner_id_prefix: str | None = None,
    now: datetime | None = None,
) -> bool:
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    qs = SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        state=SandboxSlot.State.WAITING,
    ).filter(
        Q(wait_heartbeat_at__gte=cutoff)
        | Q(wait_heartbeat_at__isnull=True, enqueued_at__gte=cutoff)
    )
    if owner_id is not None:
        qs = qs.filter(owner_id=owner_id)
    elif owner_id_prefix is not None:
        qs = qs.filter(owner_id__startswith=owner_id_prefix)
    else:
        return False
    return qs.exists()


def release_waiting_slots_by_prefix(
    kind: str, owner_id_prefix: str, *, reason: str = "released"
) -> int:
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        owner_id__startswith=owner_id_prefix,
        state=SandboxSlot.State.WAITING,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )


def get_waiting_slot_enqueued_at(kind: str, owner_id: str) -> datetime | None:
    return (
        SandboxSlot.no_workspace_objects.filter(
            kind=kind,
            owner_id=owner_id,
            state=SandboxSlot.State.WAITING,
        )
        .values_list("enqueued_at", flat=True)
        .first()
    )


def batch_capacity_queue_summaries(
    job_ids: Iterable[UUID | str],
) -> dict[str, dict[str, Any]]:
    ids = {str(j) for j in job_ids if j is not None}
    if not ids:
        return {}
    now = timezone.now()
    waiting_rows = _active_waiting_hosted_slots(now)
    target_rows = {row.owner_id: row for row in waiting_rows if row.owner_id in ids}
    if not target_rows:
        return {}

    org_limits = pre_resolve_org_limits(row.organization_id for row in waiting_rows)
    _, org_active_counts, _ = _live_slot_counts(now)
    candidates = [
        _WaitCandidate(
            owner_id=row.owner_id,
            organization_id=row.organization_id,
            is_fix_check_run=row.is_fix_check_run,
            enqueued_at=row.enqueued_at,
            slot_id=row.id,
            wait_reason=row.wait_reason,
            retry_after_at=row.retry_after_at,
        )
        for row in waiting_rows
    ]
    eligible_queue, org_queues = rank_waiting_candidates(
        candidates, org_active_counts, org_limits
    )

    out: dict[str, dict[str, Any]] = {}
    for owner_id, row in target_rows.items():
        reason = row.wait_reason or SandboxSlot.WaitReason.PLATFORM_CAPACITY
        pos = _scoped_position(
            owner_id, row.organization_id, reason, eligible_queue, org_queues
        )
        out[owner_id] = {
            "state": HostedHarnessJob.State.WAITING_FOR_CAPACITY,
            "position": pos,
            "reason": reason,
            "queued_at": row.enqueued_at.isoformat(),
        }
    return out


def get_capacity_queue_summary(job: HostedHarnessJob | None) -> dict[str, Any] | None:
    if job is None or job.state != HostedHarnessJob.State.WAITING_FOR_CAPACITY:
        return None
    return batch_capacity_queue_summaries([job.id]).get(str(job.id))


def reconcile_sandbox_slots() -> dict[str, int]:
    from django.utils.dateparse import parse_datetime

    from simulate.models import (
        AgentFixRun,
        HostedHarnessConversation,
        HostedHarnessConversationLease,
        RlSession,
    )
    from simulate.services.harness_design_review import (
        READING as DESIGN_READING,
    )
    from simulate.services.harness_design_review import (
        stored_review,
    )
    from simulate.services.hosted_harness import TERMINAL_JOB_STATES
    from simulate.tasks.harness_agent_versions import (
        DESIGN_READING_DEADLINE_SECONDS,
        schedule_design_reading,
    )

    now = timezone.now()
    counts = {
        "expired": 0,
        "reconciled_active": 0,
        "reconciled_acquiring": 0,
        "reconciled_waiting": 0,
        "redispatched_design_readings": 0,
        "pruned": 0,
    }

    counts["expired"] = _expire_stale_leases(now)

    # 1. Reconcile ACTIVE slots whose owning sandbox is confirmed deleted.
    active_slots = list(
        SandboxSlot.no_workspace_objects.filter(state=SandboxSlot.State.ACTIVE)
    )
    for slot in active_slots:
        confirmed = False
        if slot.kind == SandboxSlot.Kind.HOSTED_JOB and slot.provider_ref:
            confirmed = HostedHarnessAttempt.no_workspace_objects.filter(
                provider_ref=slot.provider_ref,
                cleanup_verified_at__isnull=False,
            ).exists()
        elif slot.kind == SandboxSlot.Kind.RL_SESSION and slot.provider_ref:
            confirmed = RlSession.no_workspace_objects.filter(
                provider_ref=slot.provider_ref,
                sandbox_deleted_at__isnull=False,
            ).exists()
        elif slot.kind == SandboxSlot.Kind.AGENT_FIX:
            confirmed = AgentFixRun.no_workspace_objects.filter(
                id=slot.owner_id,
                state__in=(
                    AgentFixRun.State.COMPLETED,
                    AgentFixRun.State.FAILED,
                    AgentFixRun.State.STOPPED,
                ),
                sandbox_ref="",
            ).exists()
        elif slot.kind == SandboxSlot.Kind.CHAT and slot.provider_ref:
            # Only RELEASED proves confirmed deletion; EXPIRED can leave a live sandbox.
            confirmed = HostedHarnessConversationLease.no_workspace_objects.filter(
                provider_ref=slot.provider_ref,
                state=HostedHarnessConversationLease.State.RELEASED,
            ).exists()
        if confirmed:
            counts["reconciled_active"] += release_slot(
                slot.id, reason="reconciled_deleted"
            )

    # 2. Reconcile unactivated ACQUIRING slots for terminal/deleted jobs or RL sessions.
    acquiring_slots = list(
        SandboxSlot.no_workspace_objects.filter(
            state=SandboxSlot.State.ACQUIRING,
            provider_ref="",
        )
    )
    for slot in acquiring_slots:
        if slot.kind == SandboxSlot.Kind.HOSTED_JOB:
            job = (
                HostedHarnessJob._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "terminal_at")
                .first()
            )
            if (
                job is None
                or job["deleted"]
                or job["state"] in TERMINAL_JOB_STATES
                or job["terminal_at"] is not None
            ):
                counts["reconciled_acquiring"] += release_slot(
                    slot.id, reason="reconciled_terminal"
                )
        elif slot.kind == SandboxSlot.Kind.RL_SESSION:
            session = (
                RlSession._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "provider_ref")
                .first()
            )
            if (
                session is None
                or session["deleted"]
                or (
                    session["state"]
                    in (
                        RlSession.State.FAILED,
                        RlSession.State.CLOSED,
                        RlSession.State.EXPIRED,
                    )
                    and not session["provider_ref"]
                )
            ):
                counts["reconciled_acquiring"] += release_slot(
                    slot.id, reason="reconciled_terminal"
                )

    # 3. Reconcile WAITING slots for canceled/deleted hosted jobs and stale/closed chats.
    waiting_slots = list(
        SandboxSlot.no_workspace_objects.filter(state=SandboxSlot.State.WAITING)
    )
    stale_cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    design_env_ids: set[str] = set()
    for slot in waiting_slots:
        if slot.kind == SandboxSlot.Kind.HOSTED_JOB:
            job = (
                HostedHarnessJob._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "cancel_requested_at")
                .first()
            )
            if (
                job is None
                or job["deleted"]
                or job["state"] in TERMINAL_JOB_STATES
                or job["cancel_requested_at"] is not None
            ):
                counts["reconciled_waiting"] += release_slot(slot.id, reason="canceled")
        elif slot.kind == SandboxSlot.Kind.CHAT:
            hb = slot.wait_heartbeat_at or slot.enqueued_at
            closed = not HostedHarnessConversation.no_workspace_objects.filter(
                id=slot.owner_id
            ).exists()
            if closed or hb < stale_cutoff:
                counts["reconciled_waiting"] += release_slot(
                    slot.id, reason="stale_wait"
                )
        elif slot.kind == SandboxSlot.Kind.AGENT_READING and slot.owner_id.startswith(
            "design:"
        ):
            parts = slot.owner_id.split(":")
            hb = slot.wait_heartbeat_at or slot.enqueued_at
            if hb < stale_cutoff:
                counts["reconciled_waiting"] += release_slot(
                    slot.id, reason="stale_wait"
                )
            elif len(parts) >= 2 and (
                (slot.retry_after_at is not None and slot.retry_after_at <= now)
                or (now - hb) >= timedelta(seconds=60)
            ):
                # Re-dispatch only cleanly deferred activities ready to retry or silent ones.
                design_env_ids.add(parts[1])

    # 4. Re-dispatch deferred design readings whose prior workflow ended cleanly.
    hard_cap = timedelta(seconds=DESIGN_READING_DEADLINE_SECONDS * 4)
    for env_id in design_env_ids:
        job = HostedHarnessJob.no_workspace_objects.filter(
            id=env_id, state=HostedHarnessJob.State.RECEIVED
        ).first()
        review = stored_review(job) if job is not None else None
        if review is None or review.get("status") != DESIGN_READING:
            release_waiting_slots_by_prefix(
                SandboxSlot.Kind.AGENT_READING, f"design:{env_id}:", reason="settled"
            )
            continue
        started = parse_datetime(str(review.get("created_at") or ""))
        if started is not None and now - started >= hard_cap:
            release_waiting_slots_by_prefix(
                SandboxSlot.Kind.AGENT_READING, f"design:{env_id}:", reason="hard_cap"
            )
            continue
        try:
            schedule_design_reading(env_id)
            counts["redispatched_design_readings"] += 1
        except Exception:
            logger.exception(
                "reconcile_design_reading_redispatch_failed", environment_id=env_id
            )

    # 5. Hard-delete old RELEASED rows in bounded batches.
    prune_cutoff = now - timedelta(days=_PRUNE_AGE_DAYS)
    old_ids = list(
        SandboxSlot._base_manager.filter(
            state=SandboxSlot.State.RELEASED,
            released_at__lt=prune_cutoff,
        ).values_list("id", flat=True)[:_PRUNE_BATCH]
    )
    if old_ids:
        deleted, _ = SandboxSlot._base_manager.filter(id__in=old_ids).delete()
        counts["pruned"] = deleted

    return counts
