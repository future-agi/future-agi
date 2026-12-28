"""Discovery and idempotent indexing of pinned external RL environment probes."""

from __future__ import annotations

from dataclasses import dataclass, field

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone

from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub_upstream import (
    RELICENSE_REFUSED_REASON_PREFIX,
    has_refused_relicense_pin,
)
from simulate.services.env_hub.importers.catalog_sync import upsert_pointer_version
from simulate.services.env_hub.importers.contracts import (
    REPO_RE,
    SHA40_RE,
    MaterializerPort,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
    UpstreamSource,
)
from simulate.services.env_hub.importers.state import request_materialization
from simulate.services.env_hub.importers.tiers import (
    classify_tier,
    normalize_spdx,
    upstream_import_enabled,
)
from simulate.services.env_hub.licenses import LicenseHosting

logger = structlog.get_logger(__name__)


@dataclass
class DiscoverySummary:
    """Counts and non-fatal per-repo errors collected during one discovery pass."""

    discovered: int = 0
    indexed: int = 0
    refused: int = 0
    tier1_requested: int = 0
    tier2_pointers: int = 0
    tier3_pointers: int = 0
    errors: list[str] = field(default_factory=list)


def _validate_immutable_ref(ref: object) -> UpstreamRef:
    if not isinstance(ref, UpstreamRef):
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"Expected UpstreamRef, got {type(ref).__name__}.",
            status_code=400,
        )
    if not REPO_RE.fullmatch(ref.repo) or ".." in ref.repo:
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Invalid upstream repository identifier: {ref.repo!r}.",
            status_code=400,
        )
    if not SHA40_RE.fullmatch(ref.revision):
        raise UpstreamIndexError(
            UpstreamErrorCode.FLOATING_REF,
            f"Upstream revision {ref.revision!r} must be a 40-char lowercase hex SHA.",
            status_code=400,
        )
    return ref


def _acquire_or_create_pin(
    ref: UpstreamRef,
    *,
    tier: StorageTier,
    state: UpstreamPinState,
    health: UpstreamPinHealth,
    upstream_license_spdx: str,
    featured: bool,
    tombstone_reason: str = "",
) -> tuple[EnvHubUpstreamPin, bool]:
    """Acquire an existing pin row with `select_for_update` or create it idempotently."""
    now = timezone.now()
    existing = (
        EnvHubUpstreamPin.no_workspace_objects.select_for_update(of=("self",))
        .filter(
            ecosystem=ref.ecosystem.value,
            repo=ref.repo,
            subpath=ref.subpath,
            revision=ref.revision,
        )
        .first()
    )
    if existing is not None:
        return existing, False

    try:
        with transaction.atomic():
            created = EnvHubUpstreamPin.objects.create(
                ecosystem=ref.ecosystem.value,
                source_kind=ref.source_kind.value,
                repo=ref.repo,
                subpath=ref.subpath,
                revision=ref.revision,
                oci_digests=dict(ref.oci_digests),
                tier=int(tier),
                state=state,
                health=health,
                upstream_license_spdx=upstream_license_spdx[:64],
                featured=featured,
                last_checked_at=now,
                tombstone_reason=tombstone_reason[:280],
            )
        return created, True
    except IntegrityError:
        concurrent = EnvHubUpstreamPin.no_workspace_objects.select_for_update(
            of=("self",)
        ).get(
            ecosystem=ref.ecosystem.value,
            repo=ref.repo,
            subpath=ref.subpath,
            revision=ref.revision,
        )
        return concurrent, False


def _record_refused_pin(
    ref: UpstreamRef,
    *,
    normalized_spdx: str,
    featured: bool,
    health: UpstreamPinHealth,
    reason: str,
) -> EnvHubUpstreamPin:
    with transaction.atomic():
        pin, created = _acquire_or_create_pin(
            ref,
            tier=StorageTier.BYO,
            state=UpstreamPinState.REFUSED,
            health=health,
            upstream_license_spdx=normalized_spdx,
            featured=featured,
            tombstone_reason=reason,
        )
        if not created and pin.state not in (
            UpstreamPinState.REFUSED,
            UpstreamPinState.TOMBSTONED,
        ):
            pin.state = UpstreamPinState.REFUSED
            pin.health = health
            pin.tombstone_reason = reason[:280]
            pin.last_checked_at = timezone.now()
            pin.save(
                update_fields=[
                    "state",
                    "health",
                    "tombstone_reason",
                    "last_checked_at",
                    "updated_at",
                ]
            )
        return pin


def index_probe(
    probe: UpstreamProbe,
    *,
    materializer: MaterializerPort | None = None,
    eager_materialize: bool = True,
) -> EnvHubUpstreamPin:
    """Validate, classify, persist, and catalog-sync one immutable upstream probe.

    - Requires ``ENV_HUB_UPSTREAM_IMPORT`` enabled (fail-closed 503 when off).
    - Refused/proprietary SPDX, gated/private repos, or repos previously relicensed
      to REFUSED are recorded with `state=REFUSED` and are never listed or materialized.
    - Tier 1 (`FEATURED`): upserts pointer and (when `eager_materialize=True`) eagerly
      requests materialization.
    - Tier 2 (`LONG_TAIL`): upserts pointer and remains in `POINTER` until first use.
    - Tier 3 (`BYO`): upserts zero-byte BYO pointer (`sealed_version=None`) and NEVER
      calls the materializer.
    """
    if not upstream_import_enabled():
        raise UpstreamIndexError(
            UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
            "Upstream import is disabled (ENV_HUB_UPSTREAM_IMPORT is off).",
            status_code=503,
        )

    ref = _validate_immutable_ref(probe.ref)
    normalized_spdx = normalize_spdx(probe.card_license)

    if has_refused_relicense_pin(ref.ecosystem, ref.repo, ref.subpath):
        return _record_refused_pin(
            ref,
            normalized_spdx=normalized_spdx,
            featured=probe.featured,
            health=UpstreamPinHealth.RELICENSED,
            reason=RELICENSE_REFUSED_REASON_PREFIX,
        )

    if probe.gated or probe.private:
        return _record_refused_pin(
            ref,
            normalized_spdx=normalized_spdx,
            featured=probe.featured,
            health=UpstreamPinHealth.UNKNOWN,
            reason="gated_or_private_local_only",
        )

    try:
        tier, decision = classify_tier(
            normalized_spdx,
            featured=probe.featured,
            gated=probe.gated,
            private=probe.private,
        )
    except UpstreamIndexError as exc:
        if exc.code is UpstreamErrorCode.LICENSE_REFUSED:
            return _record_refused_pin(
                ref,
                normalized_spdx=normalized_spdx,
                featured=probe.featured,
                health=UpstreamPinHealth.UNKNOWN,
                reason=f"license_refused:{normalized_spdx or 'unknown'}",
            )
        raise

    if decision.hosting is LicenseHosting.PRIVATE:
        return _record_refused_pin(
            ref,
            normalized_spdx=normalized_spdx,
            featured=probe.featured,
            health=UpstreamPinHealth.UNKNOWN,
            reason=f"license_private_refused:{normalized_spdx or 'proprietary'}",
        )

    with transaction.atomic():
        pin, created = _acquire_or_create_pin(
            ref,
            tier=tier,
            state=UpstreamPinState.DISCOVERED,
            health=UpstreamPinHealth.HEALTHY,
            upstream_license_spdx=normalized_spdx,
            featured=probe.featured and tier is StorageTier.FEATURED,
        )
        if not created:
            if pin.state in (UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED):
                return pin
            now = timezone.now()
            changed_fields: list[str] = ["last_checked_at"]
            pin.last_checked_at = now
            desired_featured = probe.featured and tier is StorageTier.FEATURED
            if pin.featured != desired_featured:
                pin.featured = desired_featured
                changed_fields.append("featured")
            if pin.upstream_license_spdx != normalized_spdx:
                pin.upstream_license_spdx = normalized_spdx[:64]
                changed_fields.append("upstream_license_spdx")
            # Respect DB check constraint `envhub_upstream_pin_tier3_no_sealed`.
            if pin.tier != int(tier) and not (
                tier is StorageTier.BYO and pin.sealed_version_id is not None
            ):
                pin.tier = int(tier)
                changed_fields.append("tier")
            pin.save(update_fields=[*changed_fields, "updated_at"])

        upsert_pointer_version(pin, probe)

    if (
        eager_materialize
        and pin.tier == UpstreamStorageTier.FEATURED
        and pin.state
        in (
            UpstreamPinState.DISCOVERED,
            UpstreamPinState.POINTER,
        )
    ):
        pin, _workflow_id = request_materialization(pin, materializer=materializer)

    return pin


def run_discovery(
    source: UpstreamSource,
    *,
    materializer: MaterializerPort | None = None,
) -> DiscoverySummary:
    """Iterate `source.discover()`, indexing each probe without aborting on one bad repo."""
    summary = DiscoverySummary()

    for probe in source.discover():
        summary.discovered += 1
        label = (
            f"{probe.ref.ecosystem.value}:{probe.ref.repo}@{probe.ref.revision[:8]}"
            if isinstance(probe, UpstreamProbe)
            else repr(probe)
        )
        try:
            pin = index_probe(probe, materializer=materializer)
        except Exception as exc:
            logger.warning(
                "env_hub_upstream_discovery_probe_failed",
                probe=label,
                error=str(exc),
            )
            summary.errors.append(f"{label}: {exc}")
            continue

        if pin.state == UpstreamPinState.REFUSED:
            summary.refused += 1
            continue

        summary.indexed += 1
        if pin.tier == UpstreamStorageTier.FEATURED:
            summary.tier1_requested += 1
        elif pin.tier == UpstreamStorageTier.LONG_TAIL:
            summary.tier2_pointers += 1
        elif pin.tier == UpstreamStorageTier.BYO:
            summary.tier3_pointers += 1

    return summary


__all__ = [
    "DiscoverySummary",
    "index_probe",
    "run_discovery",
]
