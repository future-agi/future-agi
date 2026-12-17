from __future__ import annotations

import inspect
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import F, Q
from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessJob, SandboxSlot
from simulate.services.sandbox_limits import (
    default_org_hosted_job_limit,
    effective_platform_limit,
    max_wait_seconds,
    pre_resolve_org_limits,
    wait_poll_bounds,
)

logger = structlog.get_logger(__name__)

_ADMISSION_LOCK_KEY = "simulate.sandbox_admission"
WAIT_STALENESS_SECONDS = 300
ACQUIRING_LEASE_SECONDS = 75
SLOT_HEARTBEAT_INTERVAL_SECONDS = 25
DEAD_ACTIVE_STALE_SECONDS = 85
DEAD_IDLE_SESSION_PROBE_SECONDS = 300
ORPHAN_ACTIVE_GRACE_SECONDS = 60
_WORKER_HEARTBEAT_MIN_WRITE_SECONDS = 25
_RECONCILE_PROVIDER_MAX_PROBES = 10
_RECONCILE_PROVIDER_DEADLINE_SECONDS = 15.0
_RECONCILE_PROVIDER_MAX_CONSECUTIVE_ERRORS = 2
_PROVIDER_COOLDOWN_KEY = "sandbox:provider_cooldown_until"
_PROVIDER_COOLDOWN_MAX_SECONDS = 10.0
_LEASE_MARGIN_SECONDS = 60
_PRUNE_AGE_DAYS = 7
_PRUNE_BATCH = 1000
CAPACITY_WAIT_FROM_KEY = "capacity_wait_from"
CAPACITY_WAIT_FROM_RETRY = "retry_wait"

_LIVE_SLOT_STATES = (SandboxSlot.State.ACQUIRING, SandboxSlot.State.ACTIVE)
_PENDING_SLOT_STATES = (SandboxSlot.State.WAITING, SandboxSlot.State.ACQUIRING)
_WORKER_BOUND_KINDS = (
    SandboxSlot.Kind.AGENT_READING,
    SandboxSlot.Kind.SOURCE_HELPER,
)
_POLLED_REMOTE_KINDS = (
    SandboxSlot.Kind.HOSTED_JOB,
    SandboxSlot.Kind.AGENT_FIX,
)
_IDLE_REMOTE_KINDS = (
    SandboxSlot.Kind.CHAT,
    SandboxSlot.Kind.RL_SESSION,
)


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
    qs = SandboxSlot.no_workspace_objects.filter(
        state__in=_LIVE_SLOT_STATES,
        lease_expires_at__isnull=False,
        lease_expires_at__lte=now,
    )
    if not qs.exists():
        return 0
    return qs.update(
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


def _waiter_heartbeat(row: SandboxSlot) -> datetime:
    """When the waiter was last known to be alive, or is next due to poll.

    A waiter the provider told to back off does not poll until its retry time, so
    a long Retry-After is a poll gap, not a dead worker: the retry time counts as
    the latest sign of life when it is later than the heartbeat.
    """
    heartbeat = row.wait_heartbeat_at or row.enqueued_at
    if row.retry_after_at is not None and row.retry_after_at > heartbeat:
        return row.retry_after_at
    return heartbeat


def _waiter_is_live(row: SandboxSlot, now: datetime) -> bool:
    """A waiter whose workflow still polls. The one rule for every waiting check."""
    cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    return _waiter_heartbeat(row) >= cutoff


def _fresh_waiting_q(now: datetime) -> Q:
    """SQL form of _waiter_is_live."""
    cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    return (
        Q(wait_heartbeat_at__gte=cutoff)
        | Q(wait_heartbeat_at__isnull=True, enqueued_at__gte=cutoff)
        | Q(retry_after_at__gte=cutoff)
    )


def _carried_wait(owner_key: str) -> tuple[datetime | None, datetime | None]:
    """The place a job keeps when its admission lease lapsed before it launched.

    A hosted job admitted but not yet launched can lose its ACQUIRING row to the
    75 s lease when the launch queue lags. Its next poll then finds no pending row.
    Carry (enqueued_at, max_wait_alerted_at) from the job's newest released row
    only when that row is a lease_expired one that never held a sandbox and no
    later row of the job has run. There is no time window: launch-queue lag has
    no bound, and "newest row only" already stops an old lapse reaching back.
    """
    prior = (
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=owner_key,
            state=SandboxSlot.State.RELEASED,
        )
        .order_by(F("released_at").desc(nulls_last=True), "-id")
        .first()
    )
    if (
        prior is None
        or prior.release_reason != "lease_expired"
        or prior.provider_ref
        or SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=owner_key,
            state=SandboxSlot.State.ACTIVE,
            created_at__gt=prior.created_at,
        ).exists()
    ):
        return None, None
    return prior.enqueued_at, prior.max_wait_alerted_at


def pre_resolve_waiting_org_limits(
    *, extra_org_id: UUID | str | None = None
) -> dict[UUID, int]:
    """Read waiting org IDs and resolve their plan limits before taking the advisory lock."""
    waiting_org_ids: list[UUID | str | None] = list(
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            state=SandboxSlot.State.WAITING,
        )
        .filter(_fresh_waiting_q(timezone.now()))
        .values_list("organization_id", flat=True)
        .distinct()
    )
    if extra_org_id is not None:
        waiting_org_ids.append(extra_org_id)
    return pre_resolve_org_limits(waiting_org_ids, strict_org_id=extra_org_id)


def _active_waiting_hosted_slots(
    now: datetime, *, include_stale: bool = False
) -> list[SandboxSlot]:
    """WAITING hosted rows in queue order.

    A row whose workflow stopped polling is left out of admission ranking, and
    kept in the queue summaries (include_stale), so one dead row cannot take
    the free slot while the position people see does not go blank in an outage.
    """
    qs = SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        state=SandboxSlot.State.WAITING,
    )
    if not include_stale:
        qs = qs.filter(_fresh_waiting_q(now))
    return list(qs.order_by("enqueued_at", "id"))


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
    create_timeout_seconds: int = ACQUIRING_LEASE_SECONDS,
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
                seconds=min(int(create_timeout_seconds), ACQUIRING_LEASE_SECONDS)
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

        carried_enqueued_at, carried_max_wait_alerted_at = (
            _carried_wait(owner_key) if existing_pending is None else (None, None)
        )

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
                        else carried_enqueued_at or now
                    ),
                    slot_id=virtual_id,
                    wait_reason="",
                    retry_after_at=(
                        existing_pending.retry_after_at
                        if existing_pending is not None
                        else None
                    ),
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
                seconds=min(int(create_timeout_seconds), ACQUIRING_LEASE_SECONDS)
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
                    enqueued_at=carried_enqueued_at or now,
                    max_wait_alerted_at=carried_max_wait_alerted_at,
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
                enqueued_at=carried_enqueued_at or now,
                max_wait_alerted_at=carried_max_wait_alerted_at,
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
    lease_seconds: int = ACQUIRING_LEASE_SECONDS,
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


def refresh_acquiring_lease(
    slot_id: UUID | str | None, *, ttl_seconds: int = ACQUIRING_LEASE_SECONDS
) -> bool:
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


def touch_active_slot_heartbeat(slot_id: UUID | str | None) -> bool:
    if not slot_id:
        return False
    now = timezone.now()
    updated = SandboxSlot.no_workspace_objects.filter(
        id=slot_id,
        state=SandboxSlot.State.ACTIVE,
    ).update(
        worker_heartbeat_at=now,
        updated_at=now,
    )
    return updated > 0


def touch_active_slot_heartbeat_by_provider_ref(
    provider_ref: str | None,
    *,
    min_interval_seconds: int = _WORKER_HEARTBEAT_MIN_WRITE_SECONDS,
) -> int:
    if not provider_ref:
        return 0
    now = timezone.now()
    qs = SandboxSlot.no_workspace_objects.filter(
        provider_ref=provider_ref,
        state=SandboxSlot.State.ACTIVE,
    )
    if min_interval_seconds > 0:
        cutoff = now - timedelta(seconds=min_interval_seconds)
        qs = qs.filter(
            Q(worker_heartbeat_at__isnull=True) | Q(worker_heartbeat_at__lte=cutoff)
        )
    return qs.update(worker_heartbeat_at=now, updated_at=now)


@contextmanager
def slot_lease_heartbeat(
    slot_id_or_getter: UUID | str | None | Callable[[], UUID | str | None],
    *,
    acquiring: bool = True,
    lease_seconds: int = ACQUIRING_LEASE_SECONDS,
    interval_seconds: float = SLOT_HEARTBEAT_INTERVAL_SECONDS,
    on_lost: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Renew an acquiring lease or active worker heartbeat on a background daemon thread."""
    getter: Callable[[], UUID | str | None] = (
        slot_id_or_getter
        if callable(slot_id_or_getter)
        else (lambda: slot_id_or_getter)
    )
    stop_event = threading.Event()

    def _run() -> None:
        try:
            while not stop_event.wait(interval_seconds):
                current_id = getter()
                if not current_id:
                    continue
                try:
                    close_old_connections()
                    if acquiring:
                        alive = refresh_acquiring_lease(
                            current_id, ttl_seconds=lease_seconds
                        )
                        if not alive:
                            if getter() != current_id:
                                continue
                            if on_lost is not None:
                                on_lost()
                            return
                    else:
                        touch_active_slot_heartbeat(current_id)
                except Exception:
                    logger.warning(
                        "sandbox_slot_heartbeat_tick_failed",
                        slot_id=str(current_id),
                        acquiring=acquiring,
                        exc_info=True,
                    )
        finally:
            connections.close_all()

    thread = threading.Thread(
        target=_run,
        name="sandbox-slot-heartbeat",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop_event.set()
        thread.join(timeout=2.0)


def get_slot_wait_metadata(
    slot_id: UUID | str | None,
) -> tuple[datetime | None, datetime | None]:
    if not slot_id:
        return None, None
    row = (
        SandboxSlot._base_manager.filter(id=slot_id)
        .values("enqueued_at", "max_wait_alerted_at")
        .first()
    )
    if row is None:
        return None, None
    return row["enqueued_at"], row["max_wait_alerted_at"]


def is_slot_superseded(
    slot_id: UUID | str | None,
    *,
    prior: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a slot has been explicitly released or superseded after lease expiry."""
    if not slot_id:
        return False
    row: Mapping[str, Any] | None = prior
    if row is None:
        row = (
            SandboxSlot._base_manager.filter(id=slot_id)
            .values("state", "release_reason", "kind", "owner_id", "created_at")
            .first()
        )
    if row is None or row["state"] != SandboxSlot.State.RELEASED:
        return False
    if row["release_reason"] != "lease_expired":
        return True

    sibling_filter = Q(
        state__in=(
            SandboxSlot.State.WAITING,
            SandboxSlot.State.ACQUIRING,
            SandboxSlot.State.ACTIVE,
        )
    )
    if row.get("created_at") is not None:
        sibling_filter |= Q(created_at__gt=row["created_at"])
    if (
        SandboxSlot._base_manager.filter(
            kind=row["kind"],
            owner_id=row["owner_id"],
        )
        .filter(sibling_filter)
        .exclude(id=slot_id)
        .exists()
    ):
        return True

    if row["kind"] == SandboxSlot.Kind.HOSTED_JOB:
        from simulate.services.hosted_harness import TERMINAL_JOB_STATES

        job = (
            HostedHarnessJob._base_manager.filter(id=row["owner_id"])
            .values("deleted", "state", "cancel_requested_at")
            .first()
        )
        if (
            job is None
            or job["deleted"]
            or job["state"] in TERMINAL_JOB_STATES
            or job["state"] == HostedHarnessJob.State.CLEANING_UP
            or job["cancel_requested_at"] is not None
        ):
            return True
    return False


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
            acquired_at=now,
            worker_heartbeat_at=now,
            lease_expires_at=lease_exp,
            updated_at=now,
        )
        if updated > 0:
            return True

    # If a slow create() outlived the ACQUIRING lease, keep the live sandbox counted
    # only while the job/slot has not been explicitly released or superseded.
    with transaction.atomic():
        acquire_admission_advisory_lock()
        if SandboxSlot.no_workspace_objects.filter(
            provider_ref=provider_ref, state=SandboxSlot.State.ACTIVE
        ).update(worker_heartbeat_at=now, lease_expires_at=lease_exp, updated_at=now):
            return True

        if slot_id:
            prior = (
                SandboxSlot._base_manager.filter(id=slot_id)
                .values(
                    "state",
                    "release_reason",
                    "kind",
                    "owner_id",
                    "organization_id",
                    "is_fix_check_run",
                    "created_at",
                )
                .first()
            )
            if prior is not None:
                if (
                    prior["state"] == SandboxSlot.State.RELEASED
                    and prior["release_reason"] != "lease_expired"
                ):
                    logger.warning(
                        "sandbox_slot_activate_refused_released",
                        slot_id=str(slot_id),
                        release_reason=prior["release_reason"],
                        provider_ref=provider_ref,
                    )
                    return False
                if prior["state"] == SandboxSlot.State.RELEASED and is_slot_superseded(
                    slot_id, prior=prior
                ):
                    logger.warning(
                        "sandbox_slot_activate_refused_superseded",
                        slot_id=str(slot_id),
                        release_reason=prior["release_reason"],
                        owner_id=prior["owner_id"],
                        provider_ref=provider_ref,
                    )
                    return False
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
            worker_heartbeat_at=now,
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
        worker_heartbeat_at=now,
        lease_expires_at=now
        + timedelta(seconds=int(ttl_seconds) + _LEASE_MARGIN_SECONDS),
        updated_at=now,
    )


def defer_slot_for_rate_limit(
    slot_id: UUID | str | None,
    *,
    job: HostedHarnessJob | None = None,
    retry_after_seconds: float = 5.0,
    preserve_enqueued_at: datetime | None = None,
    preserve_max_wait_alerted_at: datetime | None = None,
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
        if not updated and slot_id:
            prior = (
                SandboxSlot._base_manager.filter(id=slot_id)
                .values("state", "release_reason", "kind", "owner_id", "created_at")
                .first()
            )
            if (
                prior is not None
                and prior["state"] == SandboxSlot.State.RELEASED
                and prior["release_reason"] != "lease_expired"
            ):
                logger.warning(
                    "sandbox_slot_defer_refused_released",
                    slot_id=str(slot_id),
                    release_reason=prior["release_reason"],
                )
                return
            if prior is not None and is_slot_superseded(slot_id, prior=prior):
                logger.warning(
                    "sandbox_slot_defer_refused_superseded",
                    slot_id=str(slot_id),
                    owner_id=str(locked.id)
                    if locked is not None
                    else prior["owner_id"],
                )
                return
            if (
                locked is not None
                and SandboxSlot.no_workspace_objects.filter(
                    kind=SandboxSlot.Kind.HOSTED_JOB,
                    owner_id=str(locked.id),
                    state__in=(
                        SandboxSlot.State.WAITING,
                        SandboxSlot.State.ACQUIRING,
                        SandboxSlot.State.ACTIVE,
                    ),
                )
                .exclude(id=slot_id)
                .exists()
            ):
                logger.warning(
                    "sandbox_slot_defer_refused_superseded",
                    slot_id=str(slot_id),
                    owner_id=str(locked.id),
                )
                return
        if not updated and locked is not None:
            shared_fields = {
                "organization_id": locked.organization_id,
                "is_fix_check_run": _job_is_fix_check_run(locked),
                "state": SandboxSlot.State.WAITING,
                "wait_reason": SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED,
                "wait_heartbeat_at": now,
                "retry_after_at": now + timedelta(seconds=delay),
                "acquired_at": None,
                "lease_expires_at": None,
            }
            # A caller that passes its own place keeps it; look the lapse up only
            # when it does not, and not under the advisory lock for nothing.
            carried_enqueued_at, carried_max_wait_alerted_at = (
                _carried_wait(str(locked.id))
                if preserve_enqueued_at is None
                else (None, None)
            )
            SandboxSlot.no_workspace_objects.update_or_create(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=str(locked.id),
                state__in=_PENDING_SLOT_STATES,
                defaults=shared_fields,
                create_defaults={
                    **shared_fields,
                    "enqueued_at": preserve_enqueued_at or carried_enqueued_at or now,
                    "max_wait_alerted_at": preserve_max_wait_alerted_at
                    or carried_max_wait_alerted_at,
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


def release_slot(
    slot_id: UUID | str | None,
    *,
    reason: str = "released",
    fence_expired: bool = False,
    allow_active: bool = True,
) -> int:
    if not slot_id:
        return 0
    now = timezone.now()
    clipped_reason = reason[:64]
    states = (
        (
            SandboxSlot.State.WAITING,
            SandboxSlot.State.ACQUIRING,
            SandboxSlot.State.ACTIVE,
        )
        if allow_active
        else (
            SandboxSlot.State.WAITING,
            SandboxSlot.State.ACQUIRING,
        )
    )
    updated = SandboxSlot.no_workspace_objects.filter(
        id=slot_id,
        state__in=states,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=clipped_reason,
        updated_at=now,
    )
    if updated or not fence_expired:
        return updated
    return SandboxSlot.no_workspace_objects.filter(
        id=slot_id,
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
    ).update(
        release_reason=clipped_reason,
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


def fence_lapsed_slots(kind: str, owner_id: str, *, reason: str) -> int:
    """Close the lease_expired rows of one job so a later attempt cannot inherit them.

    A lapsed row hands its place to the same job's next poll (_carried_wait). That
    is right while the job is still on the attempt that lapsed. Once the job is
    canceled or put back in the queue for a retry under the same id, the old place
    belongs to the old attempt: rewrite the reason so the next row starts from now.
    """
    return SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        owner_id=owner_id,
        state=SandboxSlot.State.RELEASED,
        release_reason="lease_expired",
    ).update(release_reason=reason[:64], updated_at=timezone.now())


def fence_lapsed_hosted_job_slots(job_id: UUID | str, *, reason: str = "retry") -> int:
    """fence_lapsed_slots for a hosted job: the one line a retry path adds."""
    return fence_lapsed_slots(SandboxSlot.Kind.HOSTED_JOB, str(job_id), reason=reason)


def release_pending_slots(kind: str, owner_id: str, *, reason: str = "released") -> int:
    now = timezone.now()
    released = SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        owner_id=owner_id,
        state__in=_PENDING_SLOT_STATES,
    ).update(
        state=SandboxSlot.State.RELEASED,
        released_at=now,
        release_reason=reason[:64],
        updated_at=now,
    )
    # Whoever releases what a job still holds is ending that attempt: its lapsed
    # row must not carry the old place into whatever the job does next.
    fence_lapsed_slots(kind, owner_id, reason=reason)
    return released


def release_slot_by_provider_ref(
    provider_ref: str | None, *, reason: str = "deleted"
) -> int:
    if not provider_ref:
        return 0
    qs = SandboxSlot.no_workspace_objects.filter(
        provider_ref=provider_ref,
        state__in=_LIVE_SLOT_STATES,
    )
    if not qs.exists():
        return 0
    now = timezone.now()
    return qs.update(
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
    qs = SandboxSlot.no_workspace_objects.filter(
        kind=kind,
        state=SandboxSlot.State.WAITING,
    ).filter(_fresh_waiting_q(now))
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
    waiting_rows = _active_waiting_hosted_slots(now, include_stale=True)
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

    max_wait_s = max_wait_seconds()
    out: dict[str, dict[str, Any]] = {}
    for owner_id, row in target_rows.items():
        reason = row.wait_reason or SandboxSlot.WaitReason.PLATFORM_CAPACITY
        pos = _scoped_position(
            owner_id, row.organization_id, reason, eligible_queue, org_queues
        )
        waited_s = max(0.0, (now - row.enqueued_at).total_seconds())
        out[owner_id] = {
            "state": HostedHarnessJob.State.WAITING_FOR_CAPACITY,
            "position": pos,
            "reason": reason,
            "queued_at": row.enqueued_at.isoformat(),
            "max_wait_seconds": max_wait_s,
            "wait_exceeded": waited_s >= max_wait_s,
        }
    return out


def _reconcile_provider() -> Any | None:
    from simulate.services.hosted_sandbox import (
        SandboxProviderConfigurationError,
        SandboxProviderUnavailableError,
        get_sandbox_provider,
    )

    try:
        return get_sandbox_provider()
    except (SandboxProviderConfigurationError, SandboxProviderUnavailableError):
        return None
    except Exception:
        logger.warning("sandbox_reconcile_provider_init_failed", exc_info=True)
        return None


def _provider_get_fail_fast(
    client: Any, provider_ref: str, *, request_timeout: int = 10
) -> Any:
    try:
        params = inspect.signature(client.get).parameters
    except (TypeError, ValueError):
        return client.get(provider_ref, request_timeout=request_timeout)
    if "fail_fast_429" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    ):
        return client.get(
            provider_ref, request_timeout=request_timeout, fail_fast_429=True
        )
    return client.get(provider_ref, request_timeout=request_timeout)


def delete_provider_sandbox_confirm_gone(client: Any, provider_ref: str) -> bool:
    """Fail-closed provider deletion matching hosted_harness_gateway._delete_and_record."""
    from simulate.services.hosted_sandbox import (
        SandboxCapacityError,
        SandboxNotFoundError,
    )

    try:
        sandbox = _provider_get_fail_fast(client, provider_ref, request_timeout=10)
    except SandboxNotFoundError:
        return True
    except SandboxCapacityError:
        raise

    try:
        absent = client.delete(sandbox, timeout=15, wait=True)
    except SandboxNotFoundError:
        return True
    except SandboxCapacityError:
        raise
    if absent:
        return True
    try:
        _provider_get_fail_fast(client, provider_ref, request_timeout=10)
    except SandboxNotFoundError:
        return True
    except SandboxCapacityError:
        raise
    return False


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
    from simulate.services.hosted_sandbox import (
        SandboxCapacityError,
        SandboxNotFoundError,
    )
    from simulate.services.sandbox_alerts import (
        evaluate_stale_waiter_alerts,
        evaluate_waiting_queue_alerts,
    )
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
        "reaped_dead_workers": 0,
        "reaped_dead_owners": 0,
        "reconciled_dead_sandboxes": 0,
        "alerts_max_wait": 0,
        "alerts_queue_length": 0,
        "alerts_oldest_wait": 0,
        "alerts_stale_waiting": 0,
        "redispatched_design_readings": 0,
        "pruned": 0,
    }

    # Phase 1 (DB only): Expire stale ACQUIRING and provider-TTL-expired ACTIVE leases.
    counts["expired"] = _expire_stale_leases(now)

    # Phase 2 (DB only): Release slots confirmed deleted or owned by terminal/canceled jobs.
    active_slots = list(
        SandboxSlot.no_workspace_objects.filter(state=SandboxSlot.State.ACTIVE)
    )
    remaining_active: list[SandboxSlot] = []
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
            # agent_fix_sandbox.release() already releases the slot by provider_ref
            # once deletion succeeds; a lingering provider_ref must be verified by
            # Phase 4 Pass 1 so unverified_sandbox_id orphans are actually deleted.
            confirmed = (
                not slot.provider_ref
                and AgentFixRun.no_workspace_objects.filter(
                    id=slot.owner_id,
                    sandbox_ref="",
                )
                .exclude(state__in=AgentFixRun.ACTIVE_STATES)
                .exists()
            )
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
        else:
            remaining_active.append(slot)

    acquiring_slots = list(
        SandboxSlot.no_workspace_objects.filter(
            state=SandboxSlot.State.ACQUIRING,
            provider_ref="",
        )
    )
    live_acquiring_count = 0
    for slot in acquiring_slots:
        released = 0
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
                released = release_slot(slot.id, reason="reconciled_terminal")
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
                released = release_slot(slot.id, reason="reconciled_terminal")
        counts["reconciled_acquiring"] += released
        if not released:
            live_acquiring_count += 1

    waiting_slots = list(
        SandboxSlot.no_workspace_objects.filter(state=SandboxSlot.State.WAITING)
    )
    stale_cutoff = now - timedelta(seconds=WAIT_STALENESS_SECONDS)
    design_env_ids: set[str] = set()
    live_waiting_hosted: list[SandboxSlot] = []
    stale_waiting_hosted: list[SandboxSlot] = []
    for slot in waiting_slots:
        if slot.kind == SandboxSlot.Kind.HOSTED_JOB:
            waiting_job = (
                HostedHarnessJob._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "cancel_requested_at")
                .first()
            )
            if (
                waiting_job is None
                or waiting_job["deleted"]
                or waiting_job["state"] in TERMINAL_JOB_STATES
                or waiting_job["cancel_requested_at"] is not None
            ):
                counts["reconciled_waiting"] += release_slot(slot.id, reason="canceled")
            elif _waiter_is_live(slot, now):
                live_waiting_hosted.append(slot)
            else:
                stale_waiting_hosted.append(slot)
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
                design_env_ids.add(parts[1])

    # Phase 3 (DB + single bounded Slack summary, BEFORE any provider RPCs):
    # Evaluate deduplicated wait-time and queue-depth alerts even during provider outages.
    alert_counts = evaluate_waiting_queue_alerts(
        live_waiting_hosted,
        now=now,
        active_slots=len(remaining_active),
        acquiring_slots=live_acquiring_count,
        platform_limit=effective_platform_limit(),
    )
    counts.update(alert_counts)
    counts.update(
        evaluate_stale_waiter_alerts(
            stale_waiting_hosted,
            now=now,
            stale_after_seconds=WAIT_STALENESS_SECONDS,
        )
    )

    # Phase 4 (Priority-ordered bounded provider passes):
    # Pass 1 (dead worker-bound & dead/orphaned owners) -> Pass 2a (HOSTED_JOB/AGENT_FIX)
    # -> Pass 2b (idle CHAT/RL_SESSION >= 300s).
    stale_active_cutoff = now - timedelta(seconds=DEAD_ACTIVE_STALE_SECONDS)
    idle_probe_cutoff = now - timedelta(seconds=DEAD_IDLE_SESSION_PROBE_SECONDS)
    orphan_cutoff = now - timedelta(seconds=ORPHAN_ACTIVE_GRACE_SECONDS)

    def _hb_key(slot: SandboxSlot) -> tuple[datetime, UUID]:
        return (
            slot.worker_heartbeat_at or slot.acquired_at or slot.enqueued_at,
            slot.id,
        )

    pass1_reap: list[tuple[SandboxSlot, str, str]] = []
    pass2a_probe: list[SandboxSlot] = []
    pass2b_probe: list[SandboxSlot] = []

    for slot in sorted(remaining_active, key=_hb_key):
        if not slot.provider_ref:
            continue
        hb = slot.worker_heartbeat_at or slot.acquired_at or slot.enqueued_at
        if slot.kind in _WORKER_BOUND_KINDS:
            if hb <= stale_active_cutoff:
                pass1_reap.append((slot, "dead_worker_reaped", "reaped_dead_workers"))
            continue

        if slot.kind == SandboxSlot.Kind.HOSTED_JOB:
            has_attempt = HostedHarnessAttempt.no_workspace_objects.filter(
                provider_ref=slot.provider_ref
            ).exists()
            if (
                not has_attempt
                and slot.acquired_at is not None
                and slot.acquired_at <= orphan_cutoff
                and hb <= orphan_cutoff
            ):
                pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            job = (
                HostedHarnessJob._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "terminal_at")
                .first()
            )
            if job is None or job["deleted"]:
                pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            if (
                job["state"] in TERMINAL_JOB_STATES
                and job["terminal_at"] is not None
                and job["terminal_at"] <= orphan_cutoff
                and hb <= stale_active_cutoff
            ):
                pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            if hb <= stale_active_cutoff:
                pass2a_probe.append(slot)
            continue

        if slot.kind == SandboxSlot.Kind.AGENT_FIX:
            fix_run = (
                AgentFixRun._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "sandbox_ref")
                .first()
            )
            is_terminal = (
                fix_run is None
                or fix_run["deleted"]
                or fix_run["state"] not in AgentFixRun.ACTIVE_STATES
            )
            is_orphan = fix_run is not None and (
                (
                    bool(fix_run["sandbox_ref"])
                    and fix_run["sandbox_ref"] != slot.provider_ref
                )
                or (
                    not fix_run["sandbox_ref"]
                    and slot.acquired_at is not None
                    and slot.acquired_at <= orphan_cutoff
                )
            )
            if is_terminal or is_orphan:
                cutoff = orphan_cutoff if is_orphan else stale_active_cutoff
                if hb <= cutoff:
                    pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            if hb <= stale_active_cutoff:
                pass2a_probe.append(slot)
            continue

        if slot.kind == SandboxSlot.Kind.RL_SESSION:
            rl_session = (
                RlSession._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state", "provider_ref", "sandbox_deleted_at")
                .first()
            )
            is_terminal = (
                rl_session is None
                or rl_session["deleted"]
                or rl_session["state"]
                in (
                    RlSession.State.FAILED,
                    RlSession.State.CLOSED,
                    RlSession.State.EXPIRED,
                )
            )
            is_orphan = rl_session is not None and (
                rl_session["sandbox_deleted_at"] is not None
                or (
                    bool(rl_session["provider_ref"])
                    and rl_session["provider_ref"] != slot.provider_ref
                )
                or (
                    not rl_session["provider_ref"]
                    and slot.acquired_at is not None
                    and slot.acquired_at <= orphan_cutoff
                )
            )
            if is_terminal or is_orphan:
                cutoff = orphan_cutoff if is_orphan else stale_active_cutoff
                if hb <= cutoff:
                    pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            if hb <= idle_probe_cutoff:
                pass2b_probe.append(slot)
            continue

        if slot.kind == SandboxSlot.Kind.CHAT:
            conv = (
                HostedHarnessConversation._base_manager.filter(id=slot.owner_id)
                .values("deleted", "state")
                .first()
            )
            if (
                conv is None
                or conv["deleted"]
                or conv["state"] == HostedHarnessConversation.State.RETIRED
            ):
                if hb <= stale_active_cutoff:
                    pass1_reap.append((slot, "dead_owner_reaped", "reaped_dead_owners"))
                continue
            if hb <= idle_probe_cutoff:
                pass2b_probe.append(slot)

    if pass1_reap or pass2a_probe or pass2b_probe:
        provider = _reconcile_provider()
        if provider is not None:
            probes_used = 0
            consecutive_errors = 0
            deadline = time.monotonic() + _RECONCILE_PROVIDER_DEADLINE_SECONDS
            aborted = False

            for slot, release_reason, count_key in pass1_reap:
                if (
                    aborted
                    or probes_used >= _RECONCILE_PROVIDER_MAX_PROBES
                    or time.monotonic() >= deadline
                ):
                    break
                probes_used += 1
                try:
                    absent = delete_provider_sandbox_confirm_gone(
                        provider, slot.provider_ref
                    )
                    consecutive_errors = 0
                except SandboxCapacityError:
                    aborted = True
                    break
                except Exception:
                    consecutive_errors += 1
                    logger.warning(
                        "sandbox_reconcile_reap_failed",
                        slot_id=str(slot.id),
                        kind=slot.kind,
                        provider_ref=slot.provider_ref,
                        exc_info=True,
                    )
                    if consecutive_errors >= _RECONCILE_PROVIDER_MAX_CONSECUTIVE_ERRORS:
                        aborted = True
                    continue
                if absent:
                    counts[count_key] += release_slot(slot.id, reason=release_reason)
                    if (
                        slot.kind == SandboxSlot.Kind.HOSTED_JOB
                        and release_reason == "dead_owner_reaped"
                    ):
                        HostedHarnessAttempt.no_workspace_objects.filter(
                            provider_ref=slot.provider_ref,
                            cleanup_verified_at__isnull=True,
                        ).update(cleanup_verified_at=now, updated_at=now)

            for slot in (*pass2a_probe, *pass2b_probe):
                if (
                    aborted
                    or probes_used >= _RECONCILE_PROVIDER_MAX_PROBES
                    or time.monotonic() >= deadline
                ):
                    break
                probes_used += 1
                try:
                    _provider_get_fail_fast(
                        provider, slot.provider_ref, request_timeout=10
                    )
                    consecutive_errors = 0
                except SandboxNotFoundError:
                    consecutive_errors = 0
                    counts["reconciled_dead_sandboxes"] += release_slot(
                        slot.id, reason="dead_sandbox_reconciled"
                    )
                except SandboxCapacityError:
                    aborted = True
                    break
                except Exception:
                    consecutive_errors += 1
                    logger.warning(
                        "sandbox_reconcile_probe_failed",
                        slot_id=str(slot.id),
                        kind=slot.kind,
                        provider_ref=slot.provider_ref,
                        exc_info=True,
                    )
                    if consecutive_errors >= _RECONCILE_PROVIDER_MAX_CONSECUTIVE_ERRORS:
                        aborted = True
                else:
                    touch_active_slot_heartbeat(slot.id)
                    logger.info(
                        "sandbox_slot_probe_still_alive",
                        slot_id=str(slot.id),
                        kind=slot.kind,
                        provider_ref=slot.provider_ref,
                    )

    # Phase 5: Re-dispatch deferred design readings whose prior workflow ended cleanly.
    hard_cap = timedelta(seconds=DESIGN_READING_DEADLINE_SECONDS * 4)
    for env_id in design_env_ids:
        design_job = HostedHarnessJob.no_workspace_objects.filter(
            id=env_id, state=HostedHarnessJob.State.RECEIVED
        ).first()
        review = stored_review(design_job) if design_job is not None else None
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

    # Phase 6: Hard-delete old RELEASED rows in bounded batches.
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
