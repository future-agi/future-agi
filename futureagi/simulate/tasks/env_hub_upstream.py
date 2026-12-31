"""Temporal activities for Env Hub upstream pin discovery, health, warming, eviction, and materialization."""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from typing import Any

from django.db import close_old_connections
from django.utils import timezone

from simulate.services.env_hub.importers.contracts import UpstreamSource
from simulate.services.env_hub.importers.tiers import upstream_import_enabled
from tfc.temporal.drop_in import temporal_activity

DISCOVER_UPSTREAM = "env_hub.upstream.discover"
HEALTH_CHECK_UPSTREAM = "env_hub.upstream.health"
WARM_TIER1_UPSTREAM = "env_hub.upstream.warm"
EVICT_UPSTREAM = "env_hub.upstream.evict"
MATERIALIZE_UPSTREAM = "env_hub.upstream.materialize"
SWEEP_STALE_UPSTREAM = "env_hub.upstream.sweep_stale"

_SOURCES_MODULE = "simulate.services.env_hub.importers.sources"


def _resolve_upstream_sources(
    sources: Sequence[UpstreamSource] | None = None,
) -> list[UpstreamSource]:
    if sources is not None:
        return list(sources)
    try:
        mod = importlib.import_module(_SOURCES_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == _SOURCES_MODULE:
            return []
        raise
    factory = getattr(mod, "get_default_sources", None)
    if callable(factory):
        return list(factory())
    return []


@temporal_activity(
    name=DISCOVER_UPSTREAM,
    time_limit=1800,
    queue="tasks_s",
    max_retries=0,
)
def discover_upstream_pins(
    sources: Sequence[UpstreamSource] | None = None,
) -> dict[str, Any]:
    """Run upstream discovery across all configured sources."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.services.env_hub.importers.indexer import run_discovery

    close_old_connections()
    try:
        resolved = _resolve_upstream_sources(sources)
        if not resolved:
            return {
                "status": "skipped",
                "reason": "no_sources_configured",
                "discovered": 0,
                "indexed": 0,
                "refused": 0,
            }

        totals: dict[str, Any] = {
            "status": "ok",
            "sources": len(resolved),
            "discovered": 0,
            "indexed": 0,
            "refused": 0,
            "tier1_requested": 0,
            "tier2_pointers": 0,
            "tier3_pointers": 0,
            "errors": [],
        }
        for source in resolved:
            summary = run_discovery(source)
            totals["discovered"] += summary.discovered
            totals["indexed"] += summary.indexed
            totals["refused"] += summary.refused
            totals["tier1_requested"] += summary.tier1_requested
            totals["tier2_pointers"] += summary.tier2_pointers
            totals["tier3_pointers"] += summary.tier3_pointers
            totals["errors"].extend(summary.errors)
        return totals
    finally:
        close_old_connections()


@temporal_activity(
    name=HEALTH_CHECK_UPSTREAM,
    time_limit=1800,
    queue="tasks_s",
    max_retries=0,
)
def health_check_upstream_pins(
    sources: Sequence[UpstreamSource] | None = None,
    *,
    max_tombstone_ratio: float = 0.10,
    limit: int = 100,
    stale_after_minutes: int = 60,
) -> dict[str, Any]:
    """Probe due upstream pins for moves, removals, and relicenses with blast-radius guard."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.services.env_hub.importers.refresh import (
        run_health_checks,
        sweep_stale_materializing_pins,
    )

    close_old_connections()
    try:
        stale_reset = sweep_stale_materializing_pins(
            stale_after_minutes=stale_after_minutes
        )
        resolved = _resolve_upstream_sources(sources)
        if not resolved:
            return {
                "status": "skipped",
                "reason": "no_sources_configured",
                "checked": 0,
                "stale_reset": stale_reset,
                "guard_tripped": False,
            }

        totals: dict[str, Any] = {
            "status": "ok",
            "sources": len(resolved),
            "checked": 0,
            "healthy": 0,
            "moved": 0,
            "new_pins_created": 0,
            "tombstoned": 0,
            "tier1_noticed": 0,
            "transient_errors": 0,
            "stale_reset": stale_reset,
            "guard_tripped": False,
            "errors": [],
        }
        for source in resolved:
            summary = run_health_checks(
                source,
                max_tombstone_ratio=max_tombstone_ratio,
                limit=limit,
            )
            totals["checked"] += summary.checked
            totals["healthy"] += summary.healthy
            totals["moved"] += summary.moved
            totals["new_pins_created"] += summary.new_pins_created
            totals["tombstoned"] += summary.tombstoned
            totals["tier1_noticed"] += summary.tier1_noticed
            totals["transient_errors"] += summary.transient_errors
            if summary.guard_tripped:
                totals["guard_tripped"] = True
                totals["status"] = "guard_tripped"
            totals["errors"].extend(summary.errors)
        return totals
    finally:
        close_old_connections()


@temporal_activity(
    name=WARM_TIER1_UPSTREAM,
    time_limit=1800,
    queue="tasks_s",
    max_retries=0,
)
def warm_tier1_upstream_pins(limit: int = 50) -> dict[str, Any]:
    """Request materialization for unsealed Tier 1 (featured) upstream pins."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.selectors.env_hub_upstream import tier1_unsealed_pins
    from simulate.services.env_hub.importers.contracts import UpstreamIndexError
    from simulate.services.env_hub.importers.state import request_materialization
    from simulate.services.env_hub.importers.warm import reconcile_tier1_warm_cache

    close_old_connections()
    try:
        pins = list(tier1_unsealed_pins(limit=limit))
        requested = 0
        workflow_ids: list[str] = []
        errors: list[str] = []

        for pin in pins:
            try:
                _, workflow_id = request_materialization(pin)
                if workflow_id is not None:
                    requested += 1
                    workflow_ids.append(workflow_id)
            except UpstreamIndexError as exc:
                errors.append(f"{pin}: {exc.code.value}: {exc.message}")

        warm_summary = reconcile_tier1_warm_cache()
        errors.extend(
            f"{failure.pin_id}: {failure.code}: {failure.message}"
            for failure in warm_summary.failed
        )

        return {
            "status": "ok",
            "checked": len(pins),
            "requested": requested,
            "workflow_ids": workflow_ids,
            "warmed_sealed": [item.to_dict() for item in warm_summary.warmed],
            "errors": errors,
        }
    finally:
        close_old_connections()


@temporal_activity(
    name=EVICT_UPSTREAM,
    time_limit=1800,
    queue="tasks_s",
    max_retries=0,
)
def evict_upstream_pins(
    hot_ttl_days: int = 14,
    tombstone_delete_days: int = 30,
    limit: int = 100,
) -> dict[str, Any]:
    """Identify cold Tier 2 pins and hard-delete tombstoned Tier 2 pins past retention."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.models.env_hub_upstream import EnvHubUpstreamPin
    from simulate.services.env_hub.importers.refresh import run_eviction
    from simulate.services.env_hub.importers.warm import evict_hot_cache_entry

    close_old_connections()
    try:
        summary = run_eviction(
            hot_ttl_days=hot_ttl_days,
            tombstone_delete_days=tombstone_delete_days,
            limit=limit,
        )
        hot_cache_evicted = 0
        for pin_id in summary.cold_tier2_pin_ids:
            pin = EnvHubUpstreamPin.objects.filter(pk=pin_id).first()
            if pin is not None and evict_hot_cache_entry(pin):
                hot_cache_evicted += 1
        return {
            "status": "ok",
            "cold_tier2_identified": summary.cold_tier2_identified,
            "cold_tier2_pin_ids": summary.cold_tier2_pin_ids,
            "hot_cache_evicted": hot_cache_evicted,
            "hard_deleted": summary.hard_deleted,
            "blocked_digests": summary.blocked_digests,
            "errors": summary.errors,
        }
    finally:
        close_old_connections()


@temporal_activity(
    name=MATERIALIZE_UPSTREAM,
    time_limit=1800,
    queue="tasks_s",
    max_retries=0,
)
def materialize_upstream_pin(pin_id: str) -> dict[str, Any]:
    """Execute isolated E2B materialization for one upstream pin, resetting state on error."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.models.env_hub_upstream import EnvHubUpstreamPin, UpstreamPinState
    from simulate.services.env_hub.importers import get_materializer

    close_old_connections()
    try:
        pin = EnvHubUpstreamPin.no_workspace_objects.filter(
            pk=pin_id, deleted=False
        ).first()
        if pin is None:
            return {
                "status": "skipped",
                "reason": "pin_not_found",
                "pin_id": str(pin_id),
            }

        materializer = get_materializer()
        try:
            version = materializer.execute_materialization(pin)
        except Exception as exc:
            from simulate.services.env_hub.importers.state import (
                sanitize_prepare_error,
            )

            err_code, err_msg = sanitize_prepare_error(
                exc,
                default_code="MATERIALIZATION_FAILED",
            )
            EnvHubUpstreamPin.no_workspace_objects.filter(
                pk=pin.pk,
                state=UpstreamPinState.MATERIALIZING,
            ).update(
                state=UpstreamPinState.FAILED,
                last_error_code=err_code,
                last_error_message=err_msg,
                updated_at=timezone.now(),
            )
            raise

        return {
            "status": "ok",
            "pin_id": str(pin.id),
            "version_id": str(version.id),
            "state": str(pin.state),
        }
    finally:
        close_old_connections()


@temporal_activity(
    name=SWEEP_STALE_UPSTREAM,
    time_limit=300,
    queue="tasks_s",
    max_retries=0,
)
def sweep_stale_upstream_pins(
    stale_after_minutes: int | None = None,
) -> dict[str, Any]:
    """Sweep stale materializing/certifying upstream pins into ``FAILED`` independently of health checks."""
    if not upstream_import_enabled():
        return {"status": "skipped", "reason": "flag_off"}

    from simulate.services.env_hub.importers.refresh import (
        sweep_stale_materializing_pins,
    )

    close_old_connections()
    try:
        stale_reset = sweep_stale_materializing_pins(
            stale_after_minutes=stale_after_minutes
        )
        return {
            "status": "ok",
            "stale_reset": stale_reset,
        }
    finally:
        close_old_connections()


__all__ = [
    "DISCOVER_UPSTREAM",
    "EVICT_UPSTREAM",
    "HEALTH_CHECK_UPSTREAM",
    "MATERIALIZE_UPSTREAM",
    "SWEEP_STALE_UPSTREAM",
    "WARM_TIER1_UPSTREAM",
    "discover_upstream_pins",
    "evict_upstream_pins",
    "health_check_upstream_pins",
    "materialize_upstream_pin",
    "sweep_stale_upstream_pins",
    "warm_tier1_upstream_pins",
]
