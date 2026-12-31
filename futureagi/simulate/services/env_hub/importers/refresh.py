"""Upstream health probing, 10% blast-radius guard, tier-aware tombstoning, and eviction."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models.env_hub import EnvHubEntryStatus, EnvHubVersion
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub_upstream import (
    RELICENSE_REFUSED_REASON_PREFIX,
    cold_tier2_pins,
    has_refused_relicense_pin,
    pins_due_for_health,
    tombstoned_evictable_pins,
)
from simulate.services.env_hub.importers.contracts import (
    SHA40_RE,
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamRef,
    UpstreamSource,
)
from simulate.services.env_hub.importers.tiers import classify_tier, normalize_spdx
from simulate.services.env_hub.licenses import LicenseHosting, evaluate_licenses
from simulate.services.env_hub.publishing import (
    EnvHubPublishError,
    PublishErrorCode,
    _block_version_digests,
    unlist_hub_entry,
    yank_hub_version,
)

logger = structlog.get_logger(__name__)

DEFAULT_HEALTH_STALE_HOURS = 6
DEFAULT_MAX_TOMBSTONE_RATIO = 0.10
DEFAULT_MAX_TRANSIENT_ERROR_RATIO = 0.50
MIN_PINS_FOR_BLAST_RADIUS_GUARD = 5
MIN_PINS_FOR_TRANSIENT_GUARD = 3
DEFAULT_STALE_MATERIALIZING_MINUTES = 45


@dataclass
class HealthCheckSummary:
    """Outcome counters for one upstream health-check sweep."""

    checked: int = 0
    healthy: int = 0
    moved: int = 0
    new_pins_created: int = 0
    tombstoned: int = 0
    tier1_noticed: int = 0
    transient_errors: int = 0
    guard_tripped: bool = False
    error_code: UpstreamErrorCode | None = None
    errors: list[str] = field(default_factory=list)


@dataclass
class EvictionSummary:
    """Outcome counters for one Tier 2 hot-cache / tombstone hard-delete pass."""

    cold_tier2_identified: int = 0
    cold_tier2_pin_ids: list[str] = field(default_factory=list)
    hard_deleted: int = 0
    blocked_digests: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _pin_to_ref(pin: EnvHubUpstreamPin) -> UpstreamRef:
    return UpstreamRef(
        ecosystem=Ecosystem(pin.ecosystem),
        source_kind=SourceKind(pin.source_kind),
        repo=pin.repo,
        revision=pin.revision,
        subpath=pin.subpath,
        oci_digests=pin.oci_digests or {},
    )


def _is_relicensed_to_refused(head_result: HeadResult) -> bool:
    if head_result.status is not HeadStatus.RELICENSED:
        return False
    normalized = normalize_spdx(head_result.current_license_spdx)
    decision = evaluate_licenses(normalized)
    return decision.hosting is LicenseHosting.REFUSED


def _tombstone_reason(head_result: HeadResult) -> str:
    if head_result.status is HeadStatus.RELICENSED:
        if _is_relicensed_to_refused(head_result):
            spdx = normalize_spdx(head_result.current_license_spdx) or "unknown"
            return f"{RELICENSE_REFUSED_REASON_PREFIX}:{spdx}"[:280]
        return "upstream_relicensed"
    return "upstream_gone"


def _yank_version_if_needed(version: EnvHubVersion | None, *, reason: str) -> None:
    if (
        version is None
        or version.deleted
        or version.published_at is None
        or version.yanked_at is not None
    ):
        return
    try:
        yank_hub_version(
            version.entry,
            version_str=version.version,
            reason=reason,
        )
    except EnvHubPublishError as exc:
        if exc.code not in (
            PublishErrorCode.VERSION_YANKED,
            PublishErrorCode.VERSION_NOT_PUBLISHED,
        ):
            raise


def _apply_tombstone(
    pin: EnvHubUpstreamPin,
    head_result: HeadResult,
    *,
    now: datetime,
) -> bool:
    """Apply tier-specific tombstone semantics. Returns True if tombstoned, False for Tier 1 notice."""
    with transaction.atomic():
        locked_pin = (
            EnvHubUpstreamPin.all_objects.select_for_update(of=("self",))
            .select_related(
                "pointer_version",
                "pointer_version__entry",
                "sealed_version",
                "sealed_version__entry",
            )
            .get(pk=pin.pk)
        )
        new_health = (
            UpstreamPinHealth.RELICENSED
            if head_result.status is HeadStatus.RELICENSED
            else UpstreamPinHealth.GONE
        )
        reason = _tombstone_reason(head_result)

        if locked_pin.tier == UpstreamStorageTier.FEATURED:
            # Tier 1 stays listed & pullable: record notice only, never yank/unlist.
            locked_pin.health = new_health
            locked_pin.tombstone_reason = reason
            locked_pin.last_checked_at = now
            locked_pin.save(
                update_fields=[
                    "health",
                    "tombstone_reason",
                    "last_checked_at",
                    "updated_at",
                ]
            )
            return False

        if locked_pin.tier == UpstreamStorageTier.LONG_TAIL:
            # Tier 2: yank active versions and start tombstone retention clock.
            _yank_version_if_needed(locked_pin.sealed_version, reason=reason)
            if (
                locked_pin.pointer_version is not None
                and locked_pin.pointer_version_id != locked_pin.sealed_version_id
            ):
                _yank_version_if_needed(locked_pin.pointer_version, reason=reason)
            locked_pin.health = new_health
            locked_pin.tombstoned_at = locked_pin.tombstoned_at or now
            locked_pin.tombstone_reason = reason
            locked_pin.last_checked_at = now
            locked_pin.save(
                update_fields=[
                    "health",
                    "tombstoned_at",
                    "tombstone_reason",
                    "last_checked_at",
                    "updated_at",
                ]
            )
            return True

        # Tier 3 (BYO): unlist the hub entry and mark tombstoned_at.
        target_entry = (
            locked_pin.pointer_version.entry
            if locked_pin.pointer_version is not None
            else None
        )
        if (
            target_entry is not None
            and not target_entry.deleted
            and target_entry.status == EnvHubEntryStatus.LISTED
        ):
            try:
                unlist_hub_entry(target_entry, reason=reason)
            except EnvHubPublishError as exc:
                if exc.code != PublishErrorCode.ENTRY_ALREADY_UNLISTED:
                    raise

        locked_pin.health = new_health
        locked_pin.tombstoned_at = locked_pin.tombstoned_at or now
        locked_pin.tombstone_reason = reason
        locked_pin.last_checked_at = now
        locked_pin.save(
            update_fields=[
                "health",
                "tombstoned_at",
                "tombstone_reason",
                "last_checked_at",
                "updated_at",
            ]
        )
        return True


def _record_moved_pin(
    pin: EnvHubUpstreamPin,
    head_result: HeadResult,
    *,
    now: datetime,
) -> bool:
    """Mark `pin` as MOVED and create a `DISCOVERED` pin for a valid new SHA if not blocked."""
    with transaction.atomic():
        locked_pin = EnvHubUpstreamPin.all_objects.select_for_update(of=("self",)).get(
            pk=pin.pk
        )
        locked_pin.health = UpstreamPinHealth.MOVED
        locked_pin.last_checked_at = now
        locked_pin.save(update_fields=["health", "last_checked_at", "updated_at"])

        new_rev = head_result.current_revision
        if (
            not isinstance(new_rev, str)
            or not SHA40_RE.fullmatch(new_rev)
            or new_rev == locked_pin.revision
        ):
            return False

        if has_refused_relicense_pin(
            locked_pin.ecosystem, locked_pin.repo, locked_pin.subpath
        ):
            return False

        raw_license = (
            head_result.current_license_spdx
            if head_result.current_license_spdx is not None
            else locked_pin.upstream_license_spdx
        )
        normalized_spdx = normalize_spdx(raw_license)
        try:
            new_tier, new_decision = classify_tier(
                normalized_spdx,
                featured=locked_pin.featured,
            )
        except UpstreamIndexError as exc:
            if exc.code is UpstreamErrorCode.LICENSE_REFUSED:
                logger.warning(
                    "env_hub_upstream_moved_pin_license_refused",
                    pin_id=str(locked_pin.id),
                    repo=locked_pin.repo,
                    new_revision=new_rev,
                    license_spdx=normalized_spdx,
                )
                return False
            raise

        if new_decision.hosting is LicenseHosting.PRIVATE:
            logger.warning(
                "env_hub_upstream_moved_pin_private_license_refused",
                pin_id=str(locked_pin.id),
                repo=locked_pin.repo,
                new_revision=new_rev,
                license_spdx=normalized_spdx,
            )
            return False

        try:
            with transaction.atomic():
                _, created = EnvHubUpstreamPin.objects.get_or_create(
                    ecosystem=locked_pin.ecosystem,
                    repo=locked_pin.repo,
                    subpath=locked_pin.subpath,
                    revision=new_rev,
                    defaults={
                        "source_kind": locked_pin.source_kind,
                        "oci_digests": dict(locked_pin.oci_digests or {}),
                        "tier": int(new_tier),
                        "state": UpstreamPinState.DISCOVERED,
                        "health": UpstreamPinHealth.UNKNOWN,
                        "upstream_license_spdx": normalized_spdx[:64],
                        "featured": locked_pin.featured
                        and new_tier is StorageTier.FEATURED,
                    },
                )
            return created
        except IntegrityError:
            return False


def sweep_stale_materializing_pins(
    stale_after_minutes: int | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Move stale ``MATERIALIZING`` / ``CERTIFYING`` pins to ``FAILED`` and reconcile completed certifications."""
    from simulate.models.env_hub import EnvHubCertification
    from simulate.services.env_hub.importers.materialize import (
        reconcile_certified_version,
    )
    from simulate.services.env_hub.importers.state import (
        upstream_prepare_stale_seconds,
    )

    current_time = now if now is not None else timezone.now()
    stale_seconds = (
        int(stale_after_minutes) * 60
        if stale_after_minutes is not None
        else upstream_prepare_stale_seconds()
    )
    cutoff = current_time - timedelta(seconds=stale_seconds)

    # 1. Reconcile any CERTIFYING pin whose version already reached CERTIFIED or REJECTED.
    #    Never fail a pin whose certifying_version is still PENDING or CERTIFYING in the
    #    shared @upstream serial certification queue (queue wait can exceed the stale window).
    certifying_pins = list(
        EnvHubUpstreamPin.no_workspace_objects.select_related("certifying_version")
        .filter(state=UpstreamPinState.CERTIFYING, deleted=False)
    )
    stale_cert_reset = 0
    for cpin in certifying_pins:
        cver = cpin.certifying_version
        started_at = cpin.prepare_started_at or cpin.updated_at
        if (
            cver is not None
            and not cver.deleted
            and cver.certification_status
            in (
                EnvHubCertification.CERTIFIED.value,
                EnvHubCertification.REJECTED.value,
            )
        ):
            try:
                reconcile_certified_version(cver)
            except Exception:
                logger.warning(
                    "env_hub_upstream_sweep_reconcile_failed",
                    pin_id=str(cpin.id),
                    version_id=str(cver.pk),
                    exc_info=True,
                )
        elif (
            cver is None
            or cver.deleted
            or (
                cver.certification_status == EnvHubCertification.NONE.value
                and started_at <= cutoff
            )
        ):
            EnvHubUpstreamPin.no_workspace_objects.filter(
                pk=cpin.pk,
                state=UpstreamPinState.CERTIFYING,
            ).update(
                certifying_version=None,
                state=UpstreamPinState.FAILED,
                last_error_code="PREPARE_STALE",
                last_error_message="Preparation timed out before certification completed. Retry to start again.",
                updated_at=current_time,
            )
            stale_cert_reset += 1

    # 2. Mark pins stuck in MATERIALIZING past the stale threshold as FAILED.
    reset_count = (
        EnvHubUpstreamPin.no_workspace_objects.filter(
            state=UpstreamPinState.MATERIALIZING,
        )
        .filter(
            Q(prepare_started_at__lte=cutoff)
            | Q(prepare_started_at__isnull=True, updated_at__lte=cutoff)
        )
        .update(
            state=UpstreamPinState.FAILED,
            last_error_code="PREPARE_STALE",
            last_error_message="Preparation timed out before completing. Retry to start again.",
            updated_at=current_time,
        )
    )
    total_reset = int(reset_count) + stale_cert_reset
    if total_reset:
        logger.warning(
            "env_hub_upstream_stale_materializing_reset",
            count=total_reset,
            materializing_reset=int(reset_count),
            certifying_reset=stale_cert_reset,
            stale_after_seconds=stale_seconds,
        )
    return total_reset


def run_health_checks(
    source: UpstreamSource,
    *,
    max_tombstone_ratio: float = DEFAULT_MAX_TOMBSTONE_RATIO,
    limit: int = 100,
    stale_after: timedelta = timedelta(hours=DEFAULT_HEALTH_STALE_HOURS),
    cutoff: datetime | None = None,
    raise_on_guard: bool = False,
) -> HealthCheckSummary:
    """Probe due pins via `source.head()`, enforcing the 10% blast-radius guard before tombstoning."""
    now = timezone.now()
    effective_cutoff = cutoff if cutoff is not None else now - stale_after
    due_pins = list(pins_due_for_health(effective_cutoff, limit=limit))

    summary = HealthCheckSummary()
    healthy_pins: list[EnvHubUpstreamPin] = []
    moved_items: list[tuple[EnvHubUpstreamPin, HeadResult]] = []
    to_tombstone: list[tuple[EnvHubUpstreamPin, HeadResult]] = []

    for pin in due_pins:
        summary.checked += 1
        try:
            ref = _pin_to_ref(pin)
            head_result = source.head(ref)
        except Exception as exc:
            # Fail-safe: never tombstone on transient network or probe errors.
            summary.transient_errors += 1
            logger.warning(
                "env_hub_upstream_health_probe_transient_error",
                pin_id=str(pin.id),
                pin=str(pin),
                error=str(exc),
            )
            continue

        if head_result.status is HeadStatus.HEALTHY:
            healthy_pins.append(pin)
        elif head_result.status is HeadStatus.MOVED:
            moved_items.append((pin, head_result))
        elif head_result.status in (HeadStatus.GONE, HeadStatus.RELICENSED):
            to_tombstone.append((pin, head_result))
        elif head_result.status is HeadStatus.TRANSIENT_ERROR:
            summary.transient_errors += 1

    # Tightened Blast-Radius Guard:
    # 1) Abort if transient probe error ratio > 50% (when checked >= 3).
    # 2) Compute tombstone ratio against definitive results ONLY, AND also check
    #    against total active pins so partial failures cannot hide a mass outage.
    definitive_count = len(healthy_pins) + len(moved_items) + len(to_tombstone)
    transient_ratio = summary.transient_errors / max(summary.checked, 1)
    total_active_pins = (
        EnvHubUpstreamPin.no_workspace_objects.filter(tombstoned_at__isnull=True)
        .exclude(state__in=(UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED))
        .count()
    )

    guard_reason: str | None = None
    if (
        summary.checked >= MIN_PINS_FOR_TRANSIENT_GUARD
        and transient_ratio > DEFAULT_MAX_TRANSIENT_ERROR_RATIO
    ):
        guard_reason = (
            f"GUARD_TRIPPED: {summary.transient_errors}/{summary.checked} "
            f"({transient_ratio:.1%}) transient probe errors exceeds limit "
            f"{DEFAULT_MAX_TRANSIENT_ERROR_RATIO:.1%}."
        )
    elif to_tombstone and (
        (
            definitive_count >= MIN_PINS_FOR_BLAST_RADIUS_GUARD
            and (len(to_tombstone) / max(definitive_count, 1)) > max_tombstone_ratio
        )
        or (
            total_active_pins >= MIN_PINS_FOR_BLAST_RADIUS_GUARD
            and (len(to_tombstone) / max(total_active_pins, 1)) > max_tombstone_ratio
        )
    ):
        def_ratio = len(to_tombstone) / max(definitive_count, 1)
        active_ratio = len(to_tombstone) / max(total_active_pins, 1)
        guard_reason = (
            f"GUARD_TRIPPED: {len(to_tombstone)}/{definitive_count} definitive "
            f"({def_ratio:.1%}) and {len(to_tombstone)}/{total_active_pins} active "
            f"({active_ratio:.1%}) pins flagged for tombstone exceeds limit {max_tombstone_ratio:.1%}."
        )

    if guard_reason is not None:
        summary.guard_tripped = True
        summary.error_code = UpstreamErrorCode.GUARD_TRIPPED
        summary.errors.append(guard_reason)
        logger.error(
            "env_hub_upstream_health_guard_tripped",
            checked=summary.checked,
            definitive=definitive_count,
            total_active=total_active_pins,
            transient_errors=summary.transient_errors,
            candidates=len(to_tombstone),
            max_ratio=max_tombstone_ratio,
        )
        if raise_on_guard:
            raise UpstreamIndexError(
                UpstreamErrorCode.GUARD_TRIPPED,
                guard_reason,
                status_code=503,
            )
        return summary

    for pin in healthy_pins:
        EnvHubUpstreamPin.no_workspace_objects.filter(pk=pin.pk).update(
            health=UpstreamPinHealth.HEALTHY,
            last_checked_at=now,
            updated_at=now,
        )
        summary.healthy += 1

    for pin, head_result in moved_items:
        created_new = _record_moved_pin(pin, head_result, now=now)
        summary.moved += 1
        if created_new:
            summary.new_pins_created += 1

    for pin, head_result in to_tombstone:
        try:
            was_tombstoned = _apply_tombstone(pin, head_result, now=now)
        except Exception as exc:
            logger.warning(
                "env_hub_upstream_tombstone_failed",
                pin_id=str(pin.id),
                pin=str(pin),
                error=str(exc),
            )
            summary.errors.append(f"{pin}: {exc}")
            continue
        if was_tombstoned:
            summary.tombstoned += 1
        else:
            summary.tier1_noticed += 1

    return summary


def run_eviction(
    *,
    hot_ttl_days: int = 14,
    tombstone_delete_days: int = 30,
    limit: int = 100,
    now: datetime | None = None,
) -> EvictionSummary:
    """Identify cold Tier 2 pins for hot-cache eviction and hard-delete aged tombstoned Tier 2 pins."""
    current_time = now if now is not None else timezone.now()
    idle_cutoff = current_time - timedelta(days=hot_ttl_days)
    tombstone_cutoff = current_time - timedelta(days=tombstone_delete_days)

    summary = EvictionSummary()

    # 1. Cold Tier 2 hot-cache candidates (sealed bytes remain in object storage).
    cold_pins = list(cold_tier2_pins(idle_cutoff, limit=limit))
    summary.cold_tier2_identified = len(cold_pins)
    summary.cold_tier2_pin_ids = [str(pin.id) for pin in cold_pins]
    if cold_pins:
        logger.info(
            "env_hub_upstream_cold_tier2_identified",
            count=len(cold_pins),
            hot_ttl_days=hot_ttl_days,
        )

    # 2. Hard-delete tombstoned Tier 2 pins unused > tombstone_delete_days.
    evictable = list(tombstoned_evictable_pins(tombstone_cutoff, limit=limit))
    for pin in evictable:
        try:
            with transaction.atomic():
                locked_pin = (
                    EnvHubUpstreamPin.all_objects.select_for_update(of=("self",))
                    .select_related(
                        "sealed_version",
                        "sealed_version__environment_release",
                        "sealed_version__suite_release",
                        "sealed_version__public_suite_release",
                        "pointer_version",
                        "pointer_version__environment_release",
                        "pointer_version__suite_release",
                        "pointer_version__public_suite_release",
                    )
                    .get(pk=pin.pk)
                )
                if locked_pin.state == UpstreamPinState.TOMBSTONED:
                    continue

                category = (
                    "licence issue"
                    if locked_pin.health == UpstreamPinHealth.RELICENSED
                    else "publisher's request"
                )
                note = (
                    f"Evicted tombstoned upstream pin {locked_pin} "
                    f"({locked_pin.tombstone_reason or locked_pin.health})."
                )

                seen_version_ids: set[object] = set()
                for target_version in (
                    locked_pin.sealed_version,
                    locked_pin.pointer_version,
                ):
                    if target_version is None or target_version.pk in seen_version_ids:
                        continue
                    seen_version_ids.add(target_version.pk)
                    blocked = _block_version_digests(
                        target_version,
                        actor=None,
                        category=category,
                        note=note,
                    )
                    summary.blocked_digests.extend(blocked)
                    if target_version.object_key:
                        target_version.object_key = ""
                        target_version.save(update_fields=["object_key", "updated_at"])

                locked_pin.state = UpstreamPinState.TOMBSTONED
                locked_pin.save(update_fields=["state", "updated_at"])
                summary.hard_deleted += 1
        except Exception as exc:
            logger.warning(
                "env_hub_upstream_eviction_failed",
                pin_id=str(pin.id),
                pin=str(pin),
                error=str(exc),
            )
            summary.errors.append(f"{pin}: {exc}")

    summary.blocked_digests = list(dict.fromkeys(summary.blocked_digests))
    return summary


__all__ = [
    "DEFAULT_HEALTH_STALE_HOURS",
    "DEFAULT_MAX_TOMBSTONE_RATIO",
    "DEFAULT_MAX_TRANSIENT_ERROR_RATIO",
    "DEFAULT_STALE_MATERIALIZING_MINUTES",
    "MIN_PINS_FOR_BLAST_RADIUS_GUARD",
    "MIN_PINS_FOR_TRANSIENT_GUARD",
    "EvictionSummary",
    "HealthCheckSummary",
    "run_eviction",
    "run_health_checks",
    "sweep_stale_materializing_pins",
]
