from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.utils import timezone

from .base import SandboxNotFoundError
from .e2b import (
    configured_e2b_lease_ttl,
    effective_e2b_lease_ttl,
    get_sandbox_lease_expiry,
    record_sandbox_lease_expiry,
)
from .factory import get_sandbox_provider

logger = structlog.get_logger(__name__)

DEFAULT_ORPHAN_GRACE_SECONDS = 600
DEFAULT_ORPHAN_MAX_DELETES = 100


def is_futureagi_managed_sandbox(metadata: Mapping[str, Any] | None) -> bool:
    """Return True when provider metadata carries a FutureAGI ownership tag."""
    if not isinstance(metadata, Mapping):
        return False
    return any(
        isinstance(key, str) and key.startswith("futureagi.") for key in metadata
    )


def renew_active_sandbox_lease(
    provider: Any,
    sandbox: Any,
    ttl_seconds: int | None = None,
    *,
    sandbox_lease_expires_at: datetime | None = None,
    renew_margin_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Best-effort bounded lease renewal during active sandbox polling (fail-open).

    Uses the sandbox's own provider lease expiry (never the attempt's overall
    run deadline). Skips renewal while remaining sandbox lease exceeds the
    renewal margin (default: half of target lease TTL) so frequent polls are
    throttled and longer leases are never shortened. Renews immediately when the
    sandbox lease expiry is unknown or within the renewal margin.
    """
    if provider is None or sandbox is None:
        return False
    if not getattr(provider, "supports_lease_renewal", True):
        return False
    renew_fn = getattr(provider, "renew_ttl", None)
    if not callable(renew_fn):
        return False
    lease_ttl = (
        effective_e2b_lease_ttl(int(ttl_seconds))
        if ttl_seconds is not None and ttl_seconds > 0
        else configured_e2b_lease_ttl()
    )
    margin = (
        max(1, min(lease_ttl, int(renew_margin_seconds)))
        if renew_margin_seconds is not None
        else max(1, lease_ttl // 2)
    )
    current = now if now is not None else timezone.now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    sandbox_id = str(getattr(sandbox, "id", "") or "")
    known_expiry = (
        sandbox_lease_expires_at
        if sandbox_lease_expires_at is not None
        else (get_sandbox_lease_expiry(sandbox_id) if sandbox_id else None)
    )
    if known_expiry is not None:
        exp = (
            known_expiry.replace(tzinfo=UTC)
            if known_expiry.tzinfo is None
            else known_expiry
        )
        remaining = (exp - current).total_seconds()
        if remaining >= lease_ttl or remaining > margin:
            return False
    try:
        renew_fn(sandbox, lease_ttl)
    except Exception:  # noqa: BLE001 - transient lease renewal error must not abort a healthy run
        logger.warning(
            "hosted_sandbox_lease_renew_failed",
            sandbox_id=sandbox_id,
            lease_ttl_seconds=lease_ttl,
        )
        return False
    if sandbox_id:
        record_sandbox_lease_expiry(
            sandbox_id, current + timedelta(seconds=lease_ttl), now=current
        )
    return True


def collect_active_provider_refs() -> set[str]:
    """Collect provider_ref IDs referenced by any live attempt, lease, RL session, or slot."""
    from simulate.models.hosted_harness import (
        HostedHarnessAttempt,
        HostedHarnessConversationLease,
    )
    from simulate.models.rl_session import RlSession
    from simulate.models.sandbox_slot import SandboxSlot

    active_attempt_states = (
        HostedHarnessAttempt.State.REGISTERED,
        HostedHarnessAttempt.State.PROVISIONING,
        HostedHarnessAttempt.State.RUNNING,
        HostedHarnessAttempt.State.FINALIZING,
        HostedHarnessAttempt.State.CLEANING_UP,
    )
    active_lease_states = (
        HostedHarnessConversationLease.State.STARTING,
        HostedHarnessConversationLease.State.ACTIVE,
        HostedHarnessConversationLease.State.DRAINING,
    )
    active_slot_states = (
        SandboxSlot.State.WAITING,
        SandboxSlot.State.ACQUIRING,
        SandboxSlot.State.ACTIVE,
    )

    refs: set[str] = set()
    for qs in (
        HostedHarnessAttempt.no_workspace_objects.filter(
            state__in=active_attempt_states,
            provider_ref__isnull=False,
        )
        .exclude(provider_ref="")
        .values_list("provider_ref", flat=True),
        HostedHarnessConversationLease.no_workspace_objects.filter(
            state__in=active_lease_states,
        )
        .exclude(provider_ref="")
        .values_list("provider_ref", flat=True),
        RlSession.no_workspace_objects.filter(
            sandbox_deleted_at__isnull=True,
        )
        .exclude(provider_ref="")
        .values_list("provider_ref", flat=True),
        SandboxSlot.no_workspace_objects.filter(
            state__in=active_slot_states,
        )
        .exclude(provider_ref="")
        .values_list("provider_ref", flat=True),
    ):
        for ref in qs:
            if ref:
                refs.add(str(ref))
    for runtime_meta in (
        HostedHarnessAttempt.no_workspace_objects.filter(
            state__in=active_attempt_states,
            sandbox_runtime__has_key="container_agent_sandbox_id",
        ).values_list("sandbox_runtime", flat=True)
    ):
        if isinstance(runtime_meta, Mapping):
            companion_ref = str(
                runtime_meta.get("container_agent_sandbox_id") or ""
            ).strip()
            if companion_ref:
                refs.add(companion_ref)
    return refs


def reconcile_orphaned_sandboxes(
    *,
    provider: Any = None,
    grace_seconds: int = DEFAULT_ORPHAN_GRACE_SECONDS,
    dry_run: bool = False,
    now: datetime | None = None,
    max_deletes: int = DEFAULT_ORPHAN_MAX_DELETES,
    active_refs: Collection[str] | None = None,
) -> dict[str, int]:
    """Delete stale, FutureAGI-tagged provider sandboxes not referenced by any active DB row."""
    counts = {
        "listed": 0,
        "orphaned": 0,
        "deleted": 0,
        "skipped_active": 0,
        "skipped_grace": 0,
        "skipped_untagged": 0,
        "errors": 0,
    }
    target_provider = provider if provider is not None else get_sandbox_provider()
    list_fn = getattr(target_provider, "list_sandboxes", None)
    if not callable(list_fn):
        return counts
    try:
        sandboxes = list(list_fn() or [])
    except Exception:  # noqa: BLE001 - fail-open on provider list errors
        logger.warning("hosted_sandbox_orphan_list_failed", exc_info=True)
        counts["errors"] += 1
        return counts

    counts["listed"] = len(sandboxes)
    if not sandboxes:
        return counts

    known_active = (
        {str(ref) for ref in active_refs if ref}
        if active_refs is not None
        else collect_active_provider_refs()
    )
    current = now if now is not None else timezone.now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    grace = timedelta(seconds=max(0, int(grace_seconds)))

    for summary in sandboxes:
        sandbox_id = str(getattr(summary, "id", "") or "")
        if not sandbox_id:
            continue
        metadata = getattr(summary, "metadata", None)
        if not is_futureagi_managed_sandbox(metadata):
            counts["skipped_untagged"] += 1
            continue
        if sandbox_id in known_active:
            counts["skipped_active"] += 1
            continue
        started_at = getattr(summary, "started_at", None)
        if not isinstance(started_at, datetime):
            counts["skipped_grace"] += 1
            continue
        started_utc = (
            started_at.replace(tzinfo=UTC) if started_at.tzinfo is None else started_at
        )
        if (current - started_utc) < grace:
            counts["skipped_grace"] += 1
            continue

        counts["orphaned"] += 1
        if dry_run or counts["deleted"] >= max(0, int(max_deletes)):
            continue
        try:
            handle = target_provider.get(sandbox_id, request_timeout=15)
            if target_provider.delete(handle, timeout=30, wait=False):
                counts["deleted"] += 1
        except SandboxNotFoundError:
            release_slot = getattr(target_provider, "release_slot", None)
            if callable(release_slot):
                release_slot(sandbox_id)
            counts["deleted"] += 1
        except Exception:  # noqa: BLE001 - fail-open per sandbox
            logger.warning(
                "hosted_sandbox_orphan_delete_failed",
                sandbox_id=sandbox_id,
                exc_info=True,
            )
            counts["errors"] += 1
    return counts
