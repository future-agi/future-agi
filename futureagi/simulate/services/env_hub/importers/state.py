"""State machine transitions and pull-through materialization requests for upstream pins."""

from __future__ import annotations

import hashlib
from typing import Any

import structlog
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

logger = structlog.get_logger(__name__)


def deterministic_workflow_id(pin: EnvHubUpstreamPin) -> str:
    """Return the single canonical deterministic deduping workflow ID for an upstream pin."""
    identity = f"{pin.ecosystem}|{pin.repo}|{pin.subpath}|{pin.revision}".encode("utf-8")
    return f"env-hub-import:{hashlib.sha256(identity).hexdigest()}"


def request_materialization(
    pin: EnvHubUpstreamPin,
    *,
    materializer: MaterializerPort | None = None,
) -> tuple[EnvHubUpstreamPin, str | None]:
    """Request pull-through or eager materialization for an upstream pin idempotently.

    Invariants:
    - Tier 3 (`BYO`) is hard-forbidden (`UpstreamIndexError(LICENSE_REFUSED, status_code=409)`).
    - `REFUSED`, `TOMBSTONED`, or any tombstoned pin (`tombstoned_at is not None`) are
      hard-forbidden (`status_code=410`) without bumping `last_used_at`.
    - `SEALED` updates `last_used_at` and returns `(pin, None)` without invoking the materializer.
    - `MATERIALIZING` / `CERTIFYING` returns `(pin, deterministic_workflow_id(pin))` idempotently.
    - `DISCOVERED` / `POINTER` transitions to `MATERIALIZING`, increments `materialize_attempts`,
      updates `last_used_at`, and dispatches `(materializer or get_materializer()).request(pin)`.
      If dispatch fails, `state` is reset back to `POINTER`.
    """
    should_dispatch = False
    with transaction.atomic():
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

        if locked_pin.tombstoned_at is not None:
            raise UpstreamIndexError(
                UpstreamErrorCode.UPSTREAM_GONE,
                f"Upstream pin {locked_pin} was tombstoned ({locked_pin.tombstone_reason or locked_pin.health}) and cannot be materialized.",
                status_code=410,
            )

        now = timezone.now()

        if locked_pin.state == UpstreamPinState.SEALED:
            locked_pin.last_used_at = now
            locked_pin.save(update_fields=["last_used_at", "updated_at"])
            pin.last_used_at = now
            return locked_pin, None

        workflow_id = deterministic_workflow_id(locked_pin)

        if locked_pin.state in (
            UpstreamPinState.MATERIALIZING,
            UpstreamPinState.CERTIFYING,
        ):
            locked_pin.last_used_at = now
            locked_pin.save(update_fields=["last_used_at", "updated_at"])
            pin.last_used_at = now
            return locked_pin, workflow_id

        locked_pin.state = UpstreamPinState.MATERIALIZING
        locked_pin.materialize_attempts = int(locked_pin.materialize_attempts) + 1
        locked_pin.last_used_at = now
        locked_pin.save(
            update_fields=[
                "state",
                "materialize_attempts",
                "last_used_at",
                "updated_at",
            ]
        )
        should_dispatch = True

    if should_dispatch:
        port = materializer if materializer is not None else get_materializer()
        locked_pin._materialization_just_started = True  # type: ignore[attr-defined]
        try:
            port.request(locked_pin)
        except Exception:
            logger.warning(
                "env_hub_upstream_materialization_dispatch_failed",
                pin_id=str(locked_pin.id),
                workflow_id=workflow_id,
                exc_info=True,
            )
            EnvHubUpstreamPin.no_workspace_objects.filter(
                pk=locked_pin.pk,
                state=UpstreamPinState.MATERIALIZING,
            ).update(state=UpstreamPinState.POINTER, updated_at=timezone.now())
            pin.state = UpstreamPinState.POINTER
            raise
        finally:
            if hasattr(locked_pin, "_materialization_just_started"):
                delattr(locked_pin, "_materialization_just_started")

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
    "deterministic_workflow_id",
    "record_pin_use",
    "request_materialization",
]
