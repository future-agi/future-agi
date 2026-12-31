"""State machine transitions and pull-through materialization requests for upstream pins."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.conf import settings as django_settings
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

UPSTREAM_PREPARE_STALE_SECONDS = 2700  # 45 minutes (1800s activity limit + queue slack)
_MAX_ERROR_CODE_LEN = 64
_MAX_ERROR_MESSAGE_LEN = 500
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bauthorization\s*[:=]\s*bearer\s+[^\s,;]+"),
    re.compile(r"(?i)\bbearer\s+[^\s,;]+"),
    re.compile(r"(?i)\b(token|authorization)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"\b(hf|ghp|gho|ghu|ghs|ghr|github_pat|e2b|sk|pk)_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"),
)


def upstream_prepare_stale_seconds() -> int:
    """Return the stale threshold in seconds for an active upstream prepare (default 45 min)."""
    for setting_name in (
        "ENV_HUB_UPSTREAM_STALE_SECONDS",
        "UPSTREAM_PREPARE_STALE_SECONDS",
    ):
        raw: Any = None
        if django_settings.configured and hasattr(django_settings, setting_name):
            raw = getattr(django_settings, setting_name)
        else:
            raw = os.environ.get(setting_name)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, str) and not raw.strip():
            continue
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return UPSTREAM_PREPARE_STALE_SECONDS


def is_prepare_stale(
    pin: EnvHubUpstreamPin,
    now: datetime | None = None,
    *,
    stale_seconds: int | None = None,
) -> bool:
    """Return True when a pin in ``MATERIALIZING`` or an orphaned ``CERTIFYING`` has exceeded the stale window.

    A ``CERTIFYING`` pin whose ``certifying_version`` is still actively ``PENDING`` or
    ``CERTIFYING`` in the certification queue is never considered stale, so a queued
    certification is never discarded or orphaned by a Retry click.
    """
    if pin.state not in (
        UpstreamPinState.MATERIALIZING,
        UpstreamPinState.CERTIFYING,
    ):
        return False
    if pin.state == UpstreamPinState.CERTIFYING:
        from simulate.models.env_hub import EnvHubCertification

        cert_ver = getattr(pin, "certifying_version", None)
        if (
            cert_ver is not None
            and not getattr(cert_ver, "deleted", False)
            and cert_ver.certification_status
            in (
                EnvHubCertification.PENDING.value,
                EnvHubCertification.CERTIFYING.value,
            )
        ):
            return False
    started_at = pin.prepare_started_at or pin.updated_at
    if started_at is None:
        return False
    current_time = now if now is not None else timezone.now()
    threshold = (
        stale_seconds if stale_seconds is not None else upstream_prepare_stale_seconds()
    )
    return (current_time - started_at) > timedelta(seconds=threshold)


def sanitize_prepare_error(
    exc: BaseException | str,
    *,
    default_code: str = "MATERIALIZATION_FAILED",
    force_code: str | None = None,
) -> tuple[str, str]:
    """Produce a bounded, secret-free ``(error_code, error_message)`` pair for DB persistence."""
    if isinstance(exc, UpstreamIndexError):
        raw_code = force_code or exc.code.value
        raw_message = exc.message or exc.code.value
    elif isinstance(exc, BaseException):
        raw_code = force_code or default_code
        raw_message = str(exc) or type(exc).__name__
    else:
        raw_code = force_code or default_code
        raw_message = str(exc)

    first_line = raw_message.strip().splitlines()[0] if raw_message.strip() else raw_code
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", first_line)
    for pattern in _SECRET_PATTERNS:
        if pattern.pattern.startswith("(https?://)"):
            cleaned = pattern.sub(r"\1[redacted]@", cleaned)
        else:
            cleaned = pattern.sub("[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    code = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(raw_code).strip())[:_MAX_ERROR_CODE_LEN]
    return (code or default_code)[:_MAX_ERROR_CODE_LEN], cleaned[:_MAX_ERROR_MESSAGE_LEN]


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
    - Non-stale `MATERIALIZING` / `CERTIFYING` returns `(pin, deterministic_workflow_id(pin))`
      idempotently without re-dispatching.
    - `DISCOVERED`, `POINTER`, `FAILED`, or a stale `MATERIALIZING` / `CERTIFYING` pin
      transitions to `MATERIALIZING`, stamps `prepare_started_at = now`, clears prior error
      fields, increments `materialize_attempts`, updates `last_used_at`, and dispatches
      `(materializer or get_materializer()).request(pin)`.
      If dispatch fails, `state` transitions to `FAILED` with `last_error_code = "DISPATCH_FAILED"`
      and sanitized `last_error_message`.
    """
    should_dispatch = False
    with transaction.atomic():
        locked_pin = (
            EnvHubUpstreamPin.all_objects.select_for_update(of=("self",))
            .select_related("certifying_version")
            .get(pk=pin.pk)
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
        ) and not is_prepare_stale(locked_pin, now=now):
            locked_pin.last_used_at = now
            locked_pin.save(update_fields=["last_used_at", "updated_at"])
            pin.last_used_at = now
            return locked_pin, workflow_id

        locked_pin.state = UpstreamPinState.MATERIALIZING
        locked_pin.materialize_attempts = int(locked_pin.materialize_attempts) + 1
        locked_pin.last_used_at = now
        locked_pin.prepare_started_at = now
        locked_pin.last_error_code = ""
        locked_pin.last_error_message = ""
        update_fields = [
            "state",
            "materialize_attempts",
            "last_used_at",
            "prepare_started_at",
            "last_error_code",
            "last_error_message",
            "updated_at",
        ]
        if locked_pin.certifying_version_id is not None:
            locked_pin.certifying_version = None
            update_fields.append("certifying_version")
        locked_pin.save(update_fields=update_fields)
        should_dispatch = True

    if should_dispatch:
        port = materializer if materializer is not None else get_materializer()
        locked_pin._materialization_just_started = True  # type: ignore[attr-defined]
        try:
            port.request(locked_pin)
        except Exception as exc:
            err_code, err_msg = sanitize_prepare_error(
                exc,
                default_code="DISPATCH_FAILED",
                force_code="DISPATCH_FAILED",
            )
            logger.warning(
                "env_hub_upstream_materialization_dispatch_failed",
                pin_id=str(locked_pin.id),
                workflow_id=workflow_id,
                error_code=err_code,
                exc_info=True,
            )
            EnvHubUpstreamPin.no_workspace_objects.filter(
                pk=locked_pin.pk,
                state=UpstreamPinState.MATERIALIZING,
            ).update(
                state=UpstreamPinState.FAILED,
                last_error_code=err_code,
                last_error_message=err_msg,
                updated_at=timezone.now(),
            )
            pin.state = UpstreamPinState.FAILED
            pin.last_error_code = err_code
            pin.last_error_message = err_msg
            raise
        finally:
            if hasattr(locked_pin, "_materialization_just_started"):
                delattr(locked_pin, "_materialization_just_started")

    pin.state = locked_pin.state
    pin.materialize_attempts = locked_pin.materialize_attempts
    pin.last_used_at = locked_pin.last_used_at
    pin.prepare_started_at = locked_pin.prepare_started_at
    pin.last_error_code = locked_pin.last_error_code
    pin.last_error_message = locked_pin.last_error_message
    return locked_pin, workflow_id


def record_pin_use(pin_id: Any) -> None:
    """Update `last_used_at` for an upstream pin without taking a row lock beforehand."""
    now = timezone.now()
    EnvHubUpstreamPin.no_workspace_objects.filter(pk=pin_id).update(
        last_used_at=now,
        updated_at=now,
    )


__all__ = [
    "UPSTREAM_PREPARE_STALE_SECONDS",
    "deterministic_workflow_id",
    "is_prepare_stale",
    "record_pin_use",
    "request_materialization",
    "sanitize_prepare_error",
    "upstream_prepare_stale_seconds",
]
