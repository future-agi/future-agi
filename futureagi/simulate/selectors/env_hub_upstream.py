"""Read selectors for upstream RL ecosystem pins in Environment Hub (Track E)."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from django.db.models import F, Q, QuerySet

from simulate.models.env_hub import EnvHubEntry
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import Ecosystem

RELICENSE_REFUSED_REASON_PREFIX = "upstream_relicensed_refused"


def _coerce_ecosystem(ecosystem: str | Ecosystem) -> str:
    if isinstance(ecosystem, Enum):
        return str(ecosystem.value)
    return str(ecosystem)


def _base_pin_queryset() -> QuerySet[EnvHubUpstreamPin]:
    return EnvHubUpstreamPin.no_workspace_objects.select_related(
        "pointer_version",
        "pointer_version__entry",
        "pointer_version__entry__publisher",
        "sealed_version",
        "sealed_version__entry",
        "sealed_version__entry__publisher",
    )


def pin_for_ref(
    ecosystem: str | Ecosystem,
    repo: str,
    subpath: str,
    revision: str,
) -> EnvHubUpstreamPin | None:
    """Return the non-deleted upstream pin for an exact immutable ref, else None."""
    return (
        _base_pin_queryset()
        .filter(
            ecosystem=_coerce_ecosystem(ecosystem),
            repo=repo,
            subpath=subpath,
            revision=revision,
        )
        .first()
    )


def latest_pin_for_repo(
    ecosystem: str | Ecosystem,
    repo: str,
    subpath: str = "",
    *,
    include_terminal: bool = False,
) -> EnvHubUpstreamPin | None:
    """Return the most recent upstream pin for `(ecosystem, repo, subpath)`."""
    queryset = _base_pin_queryset().filter(
        ecosystem=_coerce_ecosystem(ecosystem),
        repo=repo,
        subpath=subpath,
    )
    if not include_terminal:
        queryset = queryset.exclude(
            state__in=(UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED)
        )
    return queryset.order_by("-created_at", "-id").first()


def has_refused_relicense_pin(
    ecosystem: str | Ecosystem,
    repo: str,
    subpath: str = "",
) -> bool:
    """Return True if this repo was previously relicensed to a refused licence."""
    return (
        EnvHubUpstreamPin.no_workspace_objects.filter(
            ecosystem=_coerce_ecosystem(ecosystem),
            repo=repo,
            subpath=subpath,
            health=UpstreamPinHealth.RELICENSED,
        )
        .filter(
            Q(tombstone_reason__startswith=RELICENSE_REFUSED_REASON_PREFIX)
            | Q(state=UpstreamPinState.REFUSED)
        )
        .exists()
    )


def pin_for_entry(entry: EnvHubEntry) -> EnvHubUpstreamPin | None:
    """Return the active upstream pin backing an `EnvHubEntry`, else None."""
    base = _base_pin_queryset()
    if entry.latest_version_id is not None:
        matched = (
            base.filter(
                Q(sealed_version_id=entry.latest_version_id)
                | Q(pointer_version_id=entry.latest_version_id)
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if matched is not None:
            return matched

    return (
        base.filter(Q(sealed_version__entry=entry) | Q(pointer_version__entry=entry))
        .order_by("-created_at", "-id")
        .first()
    )


def pins_due_for_health(
    cutoff: datetime,
    limit: int = 100,
) -> QuerySet[EnvHubUpstreamPin]:
    """Return active pins never checked or last checked at/before `cutoff`."""
    return (
        _base_pin_queryset()
        .filter(tombstoned_at__isnull=True)
        .exclude(state__in=(UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED))
        .exclude(health__in=(UpstreamPinHealth.GONE, UpstreamPinHealth.RELICENSED))
        .filter(Q(last_checked_at__isnull=True) | Q(last_checked_at__lte=cutoff))
        .order_by(F("last_checked_at").asc(nulls_first=True), "id")[:limit]
    )


def cold_tier2_pins(
    idle_cutoff: datetime,
    limit: int = 100,
) -> QuerySet[EnvHubUpstreamPin]:
    """Return sealed, non-tombstoned Tier 2 pins idle since at/before `idle_cutoff`."""
    return (
        _base_pin_queryset()
        .filter(
            tier=UpstreamStorageTier.LONG_TAIL,
            state=UpstreamPinState.SEALED,
            tombstoned_at__isnull=True,
        )
        .filter(
            Q(last_used_at__lte=idle_cutoff)
            | Q(last_used_at__isnull=True, updated_at__lte=idle_cutoff)
        )
        .order_by(F("last_used_at").asc(nulls_first=True), "id")[:limit]
    )


def tombstoned_evictable_pins(
    cutoff: datetime,
    limit: int = 100,
) -> QuerySet[EnvHubUpstreamPin]:
    """Return tombstoned Tier 2 pins unused since at/before `cutoff` ready for hard deletion."""
    return (
        _base_pin_queryset()
        .filter(
            tier=UpstreamStorageTier.LONG_TAIL,
            tombstoned_at__isnull=False,
            tombstoned_at__lte=cutoff,
        )
        .exclude(state=UpstreamPinState.TOMBSTONED)
        .filter(Q(last_used_at__isnull=True) | Q(last_used_at__lte=cutoff))
        .order_by("tombstoned_at", "id")[:limit]
    )


def tier1_unsealed_pins(limit: int = 50) -> QuerySet[EnvHubUpstreamPin]:
    """Return featured (Tier 1) pins awaiting materialization into a sealed version."""
    return (
        _base_pin_queryset()
        .filter(
            tier=UpstreamStorageTier.FEATURED,
            state__in=(UpstreamPinState.DISCOVERED, UpstreamPinState.POINTER),
            sealed_version__isnull=True,
            tombstoned_at__isnull=True,
        )
        .order_by("created_at", "id")[:limit]
    )


__all__ = [
    "RELICENSE_REFUSED_REASON_PREFIX",
    "cold_tier2_pins",
    "has_refused_relicense_pin",
    "latest_pin_for_repo",
    "pin_for_entry",
    "pin_for_ref",
    "pins_due_for_health",
    "tier1_unsealed_pins",
    "tombstoned_evictable_pins",
]
