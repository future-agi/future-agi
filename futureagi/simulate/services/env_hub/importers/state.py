"""State machine transitions and pull-through materialization requests for upstream pins."""

from __future__ import annotations

import threading
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import get_materializer
from simulate.services.env_hub.importers.contracts import (
    MaterializerPort,
    UpstreamErrorCode,
    UpstreamIndexError,
)

_WORKFLOW_CACHE_PREFIX = "env_hub:upstream:materialize_wf:"
_WORKFLOW_CACHE_TTL_SECONDS = 24 * 60 * 60
_LOCAL_WORKFLOW_IDS: dict[str, str] = {}
_LOCAL_LOCK = threading.Lock()


def default_materialization_workflow_id(pin_id: Any) -> str:
    """Deterministic fallback handle for an in-flight materialization."""
    return f"env-hub-materialize:{pin_id}"


def _remember_workflow_id(pin_id: Any, workflow_id: str) -> None:
    key = str(pin_id)
    with _LOCAL_LOCK:
        _LOCAL_WORKFLOW_IDS[key] = workflow_id
    try:
        cache.set(
            f"{_WORKFLOW_CACHE_PREFIX}{key}",
            workflow_id,
            timeout=_WORKFLOW_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass


def _lookup_workflow_id(pin_id: Any) -> str | None:
    key = str(pin_id)
    try:
        cached = cache.get(f"{_WORKFLOW_CACHE_PREFIX}{key}")
        if isinstance(cached, str) and cached:
            return cached
    except Exception:
        pass
    with _LOCAL_LOCK:
        return _LOCAL_WORKFLOW_IDS.get(key)


@transaction.atomic
def request_materialization(
    pin: EnvHubUpstreamPin,
    *,
    materializer: MaterializerPort | None = None,
) -> tuple[EnvHubUpstreamPin, str | None]:
    """Request pull-through or eager materialization for an upstream pin idempotently.

    Invariants:
    - Tier 3 (`BYO`) is hard-forbidden (`UpstreamIndexError(LICENSE_REFUSED, status_code=409)`).
    - `REFUSED` / `TOMBSTONED` (or unsealed tombstoned pins) are hard-forbidden (`status_code=410`).
    - `SEALED` updates `last_used_at` and returns `(pin, None)` without invoking the materializer.
    - `MATERIALIZING` / `CERTIFYING` returns the existing workflow handle idempotently.
    - `DISCOVERED` / `POINTER` transitions to `MATERIALIZING`, increments `materialize_attempts`,
      updates `last_used_at`, and dispatches `(materializer or get_materializer()).request(pin)`.
    """
    locked_pin = EnvHubUpstreamPin.all_objects.select_for_update(of=("self",)).get(
        pk=pin.pk
    )

    if locked_pin.tier == UpstreamStorageTier.BYO:
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            f"Tier 3 (BYO) pin {locked_pin} cannot be materialized on the platform.",
            status_code=409,
        )

    if locked_pin.state in (UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED):
        raise UpstreamIndexError(
            UpstreamErrorCode.UPSTREAM_GONE,
            f"Upstream pin {locked_pin} is {locked_pin.state} and cannot be materialized.",
            status_code=410,
        )

    now = timezone.now()

    if locked_pin.state == UpstreamPinState.SEALED:
        locked_pin.last_used_at = now
        locked_pin.save(update_fields=["last_used_at", "updated_at"])
        pin.last_used_at = now
        return locked_pin, None

    if locked_pin.tombstoned_at is not None:
        raise UpstreamIndexError(
            UpstreamErrorCode.UPSTREAM_GONE,
            f"Upstream pin {locked_pin} was tombstoned ({locked_pin.tombstone_reason or locked_pin.health}) and cannot be materialized.",
            status_code=410,
        )

    if locked_pin.state in (
        UpstreamPinState.MATERIALIZING,
        UpstreamPinState.CERTIFYING,
    ):
        locked_pin.last_used_at = now
        locked_pin.save(update_fields=["last_used_at", "updated_at"])
        pin.last_used_at = now
        existing_workflow_id = _lookup_workflow_id(
            locked_pin.id
        ) or default_materialization_workflow_id(locked_pin.id)
        return locked_pin, existing_workflow_id

    locked_pin.state = UpstreamPinState.MATERIALIZING
    locked_pin.materialize_attempts = int(locked_pin.materialize_attempts) + 1
    locked_pin.last_used_at = now
    locked_pin.save(
        update_fields=["state", "materialize_attempts", "last_used_at", "updated_at"]
    )

    port = materializer if materializer is not None else get_materializer()
    workflow_id = port.request(locked_pin)
    _remember_workflow_id(locked_pin.id, workflow_id)

    pin.state = locked_pin.state
    pin.materialize_attempts = locked_pin.materialize_attempts
    pin.last_used_at = locked_pin.last_used_at
    return locked_pin, workflow_id


def record_pin_use(pin_id: Any) -> None:
    """Update `last_used_at` for an upstream pin without taking a row lock beforehand."""
    now = timezone.now()
    EnvHubUpstreamPin.no_workspace_objects.filter(pk=pin_id).update(
        last_used_at=now,
        updated_at=now,
    )


__all__ = [
    "default_materialization_workflow_id",
    "record_pin_use",
    "request_materialization",
]
