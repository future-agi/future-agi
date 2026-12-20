"""Shared short-lived E2B helper sandbox lifecycle.

Used by synchronous backend helpers (environment source processing, container-image
inspection and build pre-check) so admission slots, retries, lease heartbeats,
optional ALK source overlay staging, and sandbox/slot cleanup live in one place.
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.conf import settings
from django.utils import timezone
from httpx import HTTPError

from simulate.models import SandboxSlot
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _alk_source_overlay
from simulate.services.hosted_sandbox import (
    SandboxCapacityError,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxRuntimeProvider,
    get_sandbox_provider,
)
from simulate.services.sandbox_admission import (
    ACQUIRING_LEASE_SECONDS,
    acquire_platform_slot,
    activate_slot,
    refresh_acquiring_lease,
    release_slot,
    release_slot_by_provider_ref,
    set_provider_cooldown,
    slot_lease_heartbeat,
)

logger = logging.getLogger(__name__)

_ALK_OVERLAY_PATH = "/work/alk-src.tar.gz"
_ALK_OVERLAY_DIR = "/work/alk-src"


@dataclass(frozen=True)
class HelperSandboxHandle:
    """Running helper sandbox plus command prefix/env for any staged ALK overlay."""

    sandbox: Any
    command_prefix: str
    env: dict[str, str] | None


@contextmanager
def helper_sandbox(
    *,
    labels: dict[str, str],
    cpu_units: int = 1,
    memory_mb: int = 1024,
    disk_gb: int = 2,
    ttl_seconds: int = 300,
    allowed_domains: tuple[str, ...] = (),
    allowed_cidrs: tuple[str, ...] = (),
    unrestricted_egress: bool = False,
    organization_id: UUID | None = None,
    slot_kind: str = SandboxSlot.Kind.SOURCE_HELPER,
    provider: SandboxRuntimeProvider | None = None,
    overlay_loader: Callable[[], bytes | None] | None = None,
    capacity_message: str = "Sandbox capacity is temporarily full; retry shortly.",
    cleanup_log_label: str = "Helper",
    max_attempts: int = 6,
) -> Iterator[HelperSandboxHandle]:
    """Acquire a platform slot, provision a short-lived sandbox, and always clean up."""
    client = provider if provider is not None else get_sandbox_provider()
    sandbox = None
    slot = None
    owner_id = str(uuid.uuid4())
    loop_started_at = timezone.now()
    attempts = max(1, int(max_attempts))
    spec = SandboxLaunchSpec(
        cpu_units=cpu_units,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        ttl_seconds=ttl_seconds,
        os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
        labels=dict(labels),
        allowed_domains=tuple(allowed_domains),
        allowed_cidrs=tuple(allowed_cidrs),
        unrestricted_egress=unrestricted_egress,
        runtime_name=client.runtime_name,
    )
    try:
        for attempt_idx in range(attempts):
            slot = acquire_platform_slot(
                slot_kind,
                owner_id,
                organization_id=organization_id,
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                caller_enqueued_at=loop_started_at,
            )
            if slot is None:
                if attempt_idx == attempts - 1:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        capacity_message,
                        status_code=429,
                        retryable=True,
                    )
                time.sleep(random.uniform(2.0, 5.0))
                continue
            refresh_acquiring_lease(slot.id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
            try:
                with slot_lease_heartbeat(
                    slot.id, acquiring=True, lease_seconds=ACQUIRING_LEASE_SECONDS
                ):
                    sandbox = client.create(spec, timeout=client.create_timeout_seconds)
                break
            except SandboxCapacityError as exc:
                retry_after = float(exc.retry_after_seconds or 5.0)
                if exc.unverified_sandbox_id:
                    activate_slot(
                        slot.id,
                        provider_ref=exc.unverified_sandbox_id,
                        ttl_seconds=spec.ttl_seconds,
                        kind=slot_kind,
                        owner_id=owner_id,
                        organization_id=organization_id,
                    )
                else:
                    release_slot(slot.id, reason="rate_limited")
                set_provider_cooldown(retry_after)
                if attempt_idx == attempts - 1:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        capacity_message,
                        status_code=429,
                        retryable=True,
                    ) from exc
                time.sleep(random.uniform(2.0, min(10.0, retry_after)))
                continue
            except Exception as exc:
                unverified_id = getattr(exc, "unverified_sandbox_id", None)
                if unverified_id:
                    activate_slot(
                        slot.id,
                        provider_ref=unverified_id,
                        ttl_seconds=spec.ttl_seconds,
                        kind=slot_kind,
                        owner_id=owner_id,
                        organization_id=organization_id,
                    )
                else:
                    release_slot(slot.id, reason="create_failed")
                raise

        assert sandbox is not None and slot is not None
        sandbox_ref = str(getattr(sandbox, "id", "") or "")
        if sandbox_ref:
            activate_slot(
                slot.id,
                provider_ref=sandbox_ref,
                ttl_seconds=spec.ttl_seconds,
                kind=slot_kind,
                owner_id=owner_id,
                organization_id=organization_id,
            )

        with slot_lease_heartbeat(slot.id, acquiring=False):
            load_overlay = (
                overlay_loader if overlay_loader is not None else _alk_source_overlay
            )
            overlay = load_overlay()
            command_prefix = ""
            env: dict[str, str] | None = None
            if overlay is not None:
                sandbox.fs.upload_file(overlay, _ALK_OVERLAY_PATH)
                command_prefix = (
                    f"mkdir -p {_ALK_OVERLAY_DIR} && "
                    f"tar -xzf {_ALK_OVERLAY_PATH} -C {_ALK_OVERLAY_DIR} && "
                )
                env = {"PYTHONPATH": _ALK_OVERLAY_DIR}
            yield HelperSandboxHandle(
                sandbox=sandbox,
                command_prefix=command_prefix,
                env=env,
            )
    finally:
        if sandbox is not None:
            absent = False
            try:
                sandbox.delete()
                absent = True
            except SandboxNotFoundError:
                absent = True
            except (RuntimeError, OSError, HTTPError) as exc:
                logger.warning(
                    "%s sandbox cleanup failed (%s)",
                    cleanup_log_label,
                    type(exc).__name__,
                )
            if absent:
                sandbox_ref = str(getattr(sandbox, "id", "") or "")
                if sandbox_ref:
                    release_slot_by_provider_ref(sandbox_ref, reason="deleted")
                elif slot is not None:
                    release_slot(slot.id, reason="deleted")
