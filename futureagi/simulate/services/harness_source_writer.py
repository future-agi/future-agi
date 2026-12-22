"""Run the normal ALK scenario writer against a frozen copy of the suite."""

from __future__ import annotations

import json
import logging
from typing import Any

from django.conf import settings
from httpx import HTTPError

from simulate.services import harness_capacity
from simulate.services import hosted_harness_gateway as gateway
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxNotFoundError,
)
from simulate.services.hosted_sandbox.guest_files import (
    SandboxFileTooLargeError,
    read_archive_to_spool,
)
from simulate.services.reading_model_credentials import (
    revoke as revoke_model_token,
)
from simulate.services.reading_model_credentials import sandbox_model_material

logger = logging.getLogger(__name__)


MISSING_SNAPSHOT = "source_world_snapshot_missing"
# The additions join the suite, which may not inflate past this anyway.
ADDITIONS_MAX_BYTES = archives.MAX_ARCHIVE_INFLATED_BYTES
WRITER_SPEND_PATH = "/work/writer-cost.json"
_WRITER_SPEND_TIMEOUT_SECONDS = 15


def missing_snapshot_error():
    return HostedHarnessError(
        MISSING_SNAPSHOT,
        "This environment was built before uploaded sources were supported, so it has no world snapshot. Build a new environment and add the source there.",
        status_code=409,
    )


def _read_writer_spend(sandbox: Any) -> dict[str, Any] | None:
    try:
        body = sandbox.fs.download_file(
            WRITER_SPEND_PATH, _WRITER_SPEND_TIMEOUT_SECONDS
        )
    except (SandboxFileNotFoundError, SandboxNotFoundError):
        return None
    except Exception as error:  # noqa: BLE001 - never mask writer outcomes
        logger.warning(
            "Reviewed writer spend ledger could not be read (%s)",
            type(error).__name__,
        )
        return None
    try:
        raw = body.decode("utf-8") if isinstance(body, bytes | bytearray) else body
        ledger = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("Reviewed writer spend ledger is not valid JSON")
        return None
    if not isinstance(ledger, dict):
        logger.warning("Reviewed writer spend ledger is not a JSON object")
        return None
    return ledger


def author_additions(
    owner,
    files: dict[str, bytes],
    pin,
    cases,
    *,
    spend_out: dict[str, object] | None = None,
) -> dict[str, bytes]:
    if spend_out is not None:
        spend_out["executed"] = False
        spend_out["spend"] = None
        spend_out["model"] = ""
    if "manifest.json" not in files:
        raise missing_snapshot_error()
    provider = gateway.HostedHarnessGateway().client
    ttl = gateway._authoring_ttl_seconds(provider.name)
    # The writer runs beside the environment's sources: it reaches models only through
    # the platform's endpoint on a token for this run, never with a platform gateway key.
    material, token = sandbox_model_material(
        gateway._platform_simulator_material(),
        organization_id=getattr(owner, "organization_id", None),
        run_seconds=ttl,
        label=f"reviewed-append job={owner.pk}",
    )
    try:
        env = {
            k: material[k]
            for k in (
                "AGENTCC_BASE_URL",
                "AGENTCC_API_KEY",
                "ALK_HARNESS",
                "ALK_HARNESS_MODEL",
                "ALK_CLAUDE_GATEWAY_URL",
                "ALK_CLAUDE_GATEWAY_API_KEY",
                "CLAUDE_CODE_USE_VERTEX",
            )
            if k in material
        }
        if spend_out is not None:
            spend_out["model"] = env.get("ALK_HARNESS_MODEL", "")
        domains = gateway._authoring_egress_domains(env, "", provider_profile=False)
        # The model endpoint is on the platform; a configured domain list may not name it.
        platform_host = gateway._hostname_from_url(env["AGENTCC_BASE_URL"])
        if platform_host and platform_host not in domains:
            domains = [platform_host, *domains]
        gateway._validate_resolved_egress_domains(
            domains, max_domains=provider.max_egress_domains
        )
        cpu_units, memory_mb, disk_gb = (
            harness_capacity.resolve_fixed_runtime_resources(owner.payload["runtime"])
        )
        spec = gateway.SandboxLaunchSpec(
            cpu_units=cpu_units,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
            ttl_seconds=ttl,
            os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
            labels={
                "futureagi.job": str(owner.pk),
                "futureagi.authoring": "reviewed-append",
            },
            allowed_domains=tuple(sorted(domains)),
        )
        import random
        import time
        import uuid

        from django.utils import timezone

        from simulate.models import SandboxSlot
        from simulate.services.hosted_sandbox import (
            SandboxCapacityError,
            SandboxNotFoundError,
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

        owner_id = str(uuid.uuid4())
        loop_started_at = timezone.now()
        sandbox = None
        slot = None
        for attempt_idx in range(6):
            slot = acquire_platform_slot(
                SandboxSlot.Kind.SOURCE_HELPER,
                owner_id,
                organization_id=getattr(owner, "organization_id", None),
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                caller_enqueued_at=loop_started_at,
            )
            if slot is None:
                if attempt_idx == 5:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        "Sandbox capacity is temporarily full; retry shortly.",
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
                    sandbox = provider.create(
                        spec, timeout=provider.create_timeout_seconds
                    )
                break
            except SandboxCapacityError as exc:
                retry_after = float(exc.retry_after_seconds or 5.0)
                if exc.unverified_sandbox_id:
                    activate_slot(
                        slot.id,
                        provider_ref=exc.unverified_sandbox_id,
                        ttl_seconds=ttl,
                        kind=SandboxSlot.Kind.SOURCE_HELPER,
                        owner_id=owner_id,
                        organization_id=getattr(owner, "organization_id", None),
                    )
                else:
                    release_slot(slot.id, reason="rate_limited")
                set_provider_cooldown(retry_after)
                if attempt_idx == 5:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        "Sandbox capacity is temporarily full; retry shortly.",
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
                        ttl_seconds=ttl,
                        kind=SandboxSlot.Kind.SOURCE_HELPER,
                        owner_id=owner_id,
                        organization_id=getattr(owner, "organization_id", None),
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
                ttl_seconds=ttl,
                kind=SandboxSlot.Kind.SOURCE_HELPER,
                owner_id=owner_id,
                organization_id=getattr(owner, "organization_id", None),
            )
        try:
            with slot_lease_heartbeat(slot.id, acquiring=False):
                sandbox.fs.upload_file(
                    archives.pack_archive(files), "/work/current-suite.tgz"
                )
                sandbox.fs.upload_file(
                    json.dumps(
                        {
                            "pin": pin,
                            "evidence": {
                                "documents": [],
                                "records": [],
                                "cases": [
                                    {
                                        k: v
                                        for k, v in case.items()
                                        if k != "proof_digest"
                                    }
                                    for case in cases
                                ],
                            },
                        }
                    ).encode(),
                    "/work/approved-cases.json",
                )
                overlay = gateway._alk_source_overlay()
                prepare = ""
                if overlay:
                    sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
                    prepare = "mkdir -p /work/alk-src && tar xzf /work/alk-src.tar.gz -C /work/alk-src && export PYTHONPATH=/work/alk-src && "
                exec_env = {**env, "ALK_SPEND_JOURNAL": WRITER_SPEND_PATH}
                try:
                    result = sandbox.process.exec(
                        prepare
                        + "mkdir -p /work/current /work/additions && tar xzf /work/current-suite.tgz -C /work/current && "
                        "python -m fi.alk.harness.reviewed_append /work/current /work/approved-cases.json /work/additions && "
                        "tar czf /work/additions.tgz -C /work/additions .",
                        env=exec_env,
                        timeout=ttl - 15,
                    )
                finally:
                    if spend_out is not None:
                        spend_out["executed"] = True
                        spend_out["spend"] = _read_writer_spend(sandbox)
                if result.exit_code:
                    raise HostedHarnessError(
                        "source_writer_failed",
                        "The ALK scenario writer could not prove the additions.",
                        status_code=422,
                    )
                # The guest writes this archive, so it is streamed and cut off at the limit.
                try:
                    with read_archive_to_spool(
                        sandbox,
                        "/work/additions.tgz",
                        limit=ADDITIONS_MAX_BYTES,
                        timeout=300,
                    ) as body:
                        return archives.read_archive(body)
                except SandboxFileTooLargeError as error:
                    raise HostedHarnessError(
                        "source_writer_failed",
                        "The ALK scenario writer's additions are larger than the size limit.",
                        status_code=422,
                    ) from error
        finally:
            # A provider cleanup outage must preserve both a downloaded result and
            # any original writer exception. The sandbox also has a bounded TTL.
            absent = False
            try:
                sandbox.delete()
                absent = True
            except SandboxNotFoundError:
                absent = True
            except (RuntimeError, OSError, HTTPError) as error:
                logger.warning(
                    "Reviewed writer sandbox cleanup failed for job %s (%s)",
                    owner.pk,
                    type(error).__name__,
                )
            if absent:
                if sandbox_ref:
                    release_slot_by_provider_ref(sandbox_ref, reason="deleted")
                else:
                    release_slot(slot.id, reason="deleted")
    finally:
        revoke_model_token(token)
