from __future__ import annotations

import json
import logging

from django.conf import settings
from httpx import HTTPError

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import redact_log_text
from simulate.services.hosted_harness_gateway import _alk_source_overlay
from simulate.services.hosted_sandbox import (
    SandboxLaunchSpec,
    get_sandbox_provider,
    read_file_head,
)
from simulate.services.hosted_sandbox.guest_files import SandboxFileTooLargeError

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
RESPONSE_VERSION = "environment-sources.response.v1"
# How much of the processor's stderr a failure log keeps, from the end.
STDERR_TAIL_CHARS = 1000
# Below the sandbox exec timeout (240 s) so a hung read ends here with its own
# reason, not as a provider timeout mapped to a retryable outage.
READ_LIMIT_SECONDS = 180

logger = logging.getLogger(__name__)


def _log_processor_failure(run: object, reason: str) -> None:
    """Log why the source processor gave no usable response: the reason, its
    exit code and a short, redacted tail of its stderr. The request and the
    response, which retain the sources, are never logged."""
    redacted_stderr = redact_log_text(str(getattr(run, "stderr", "") or ""))
    stderr_tail = redacted_stderr[-STDERR_TAIL_CHARS:] if redacted_stderr else ""
    logger.warning(
        "Environment source processor failed: %s (exit code %s); stderr tail: %s",
        reason,
        getattr(run, "exit_code", None),
        stderr_tail or "<empty>",
    )


def _validated_response(response: object, operation: object) -> dict:
    if (
        not isinstance(response, dict)
        or response.get("version") != RESPONSE_VERSION
        or not isinstance(response.get("ok"), bool)
        or response.get("operation") != operation
        or (response["ok"] and not isinstance(response.get("result"), dict))
        or (not response["ok"] and not isinstance(response.get("error"), dict))
    ):
        raise HostedHarnessError(
            "source_processor_invalid",
            "Environment source processing returned an invalid response",
            status_code=502,
        )
    return response


def execute_source_request(payload: dict) -> dict:
    operation = payload.get("operation")
    sandbox_url = str(getattr(settings, "ALK_HARNESS_SANDBOX_URL", "") or "").strip()
    if sandbox_url:
        # shortcut: local dev only; HarnessSandboxClient uses a 300 s HTTP timeout
        # and maps timeouts to source_processor_unavailable rather than
        # source_read_timed_out. Upgrade if ALK_HARNESS_SANDBOX_URL is ever used
        # outside local dev by enforcing READ_LIMIT_SECONDS and mapping HTTP read
        # timeouts to source_read_timed_out.
        from simulate.services.harness_sandbox import HarnessSandboxClient

        try:
            return _validated_response(
                HarnessSandboxClient(
                    sandbox_url,
                    getattr(settings, "ALK_HARNESS_SANDBOX_TOKEN", "") or None,
                ).environment_sources(payload),
                operation,
            )
        except HostedHarnessError:
            raise
        except Exception as exc:
            raise HostedHarnessError(
                "source_processor_unavailable",
                "Environment source processing is temporarily unavailable",
                status_code=503,
                retryable=True,
            ) from exc
    request = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    try:
        client = get_sandbox_provider()
    except Exception as exc:
        raise HostedHarnessError(
            "source_processor_unavailable",
            "Environment source processing is temporarily unavailable",
            status_code=503,
            retryable=True,
        ) from exc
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

    sandbox = None
    slot = None
    owner_id = str(uuid.uuid4())
    loop_started_at = timezone.now()
    spec = SandboxLaunchSpec(
        cpu_units=1,
        memory_mb=1024,
        disk_gb=2,
        ttl_seconds=300,
        os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
        labels={"futureagi.environment-sources": "1"},
        runtime_name=client.runtime_name,
    )
    try:
        for attempt_idx in range(6):
            slot = acquire_platform_slot(
                SandboxSlot.Kind.SOURCE_HELPER,
                owner_id,
                organization_id=None,
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                caller_enqueued_at=loop_started_at,
            )
            if slot is None:
                if attempt_idx == 5:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        "Environment source processing is temporarily at capacity; retry shortly.",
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
                        kind=SandboxSlot.Kind.SOURCE_HELPER,
                        owner_id=owner_id,
                    )
                else:
                    release_slot(slot.id, reason="rate_limited")
                set_provider_cooldown(retry_after)
                if attempt_idx == 5:
                    raise HostedHarnessError(
                        "sandbox_capacity_full",
                        "Environment source processing is temporarily at capacity; retry shortly.",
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
                        kind=SandboxSlot.Kind.SOURCE_HELPER,
                        owner_id=owner_id,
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
                kind=SandboxSlot.Kind.SOURCE_HELPER,
                owner_id=owner_id,
            )
        with slot_lease_heartbeat(slot.id, acquiring=False):
            sandbox.fs.upload_file(request, "/work/source-request.json")
            overlay = _alk_source_overlay()
            command = ""
            env = None
            if overlay is not None:
                sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
                command = (
                    "mkdir -p /work/alk-src && "
                    "tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
                )
                env = {"PYTHONPATH": "/work/alk-src"}
            # Wrap the processor with coreutils timeout so a hung read finishes
            # before the 240 s sandbox exec limit with a distinct non-retryable code.
            run = sandbox.process.exec(
                command + f"timeout --kill-after=10 {READ_LIMIT_SECONDS} "
                "python -m fi.alk.studio.environment_sources "
                "/work/source-request.json > /work/source-response.json",
                env=env,
                timeout=240,
            )
            # The exit code is read first: a processor that died writes no answer.
            if run.exit_code in {124, 137}:
                _log_processor_failure(run, "the processor exceeded its time limit")
                raise HostedHarnessError(
                    "source_read_timed_out",
                    "Reading the source took too long.",
                    status_code=504,
                    retryable=False,
                )
            if run.exit_code not in {0, 1}:
                _log_processor_failure(run, "the processor exited with an error")
                raise HostedHarnessError(
                    "source_processor_failed",
                    "Environment source processing failed.",
                    status_code=502,
                    retryable=False,
                )
            # Guest code writes this file and sets its size: read no further than the cap.
            try:
                body = read_file_head(
                    sandbox,
                    "/work/source-response.json",
                    MAX_RESPONSE_BYTES,
                    timeout=30,
                )
            except SandboxFileTooLargeError as exc:
                _log_processor_failure(
                    run, "the processor response exceeded the maximum size"
                )
                raise HostedHarnessError(
                    "source_response_too_large",
                    "Environment source processing returned a response over the size limit.",
                    status_code=413,
                    retryable=False,
                ) from exc
            if not body or not body.strip():
                _log_processor_failure(run, "the processor wrote no response")
                raise HostedHarnessError(
                    "source_processor_empty_response",
                    "Environment source processing returned no response.",
                    status_code=502,
                    retryable=False,
                )
            try:
                response = json.loads(body)
            except ValueError as exc:
                _log_processor_failure(
                    run, "the processor wrote an unreadable response"
                )
                raise HostedHarnessError(
                    "source_processor_invalid",
                    "Environment source processing returned an invalid response",
                    status_code=502,
                    retryable=False,
                ) from exc
            if not isinstance(response, dict):
                raise HostedHarnessError(
                    "source_processor_invalid",
                    "Environment source processing returned an invalid response",
                    status_code=502,
                    retryable=False,
                )
            return _validated_response(response, operation)
    except HostedHarnessError:
        raise
    except Exception as exc:
        raise HostedHarnessError(
            "source_processor_unavailable",
            "Environment source processing is temporarily unavailable",
            status_code=503,
            retryable=True,
        ) from exc
    finally:
        if sandbox is not None:
            absent = False
            try:
                sandbox.delete()
                absent = True
            except SandboxNotFoundError:
                absent = True
            except (RuntimeError, OSError, HTTPError) as exc:
                logging.getLogger(__name__).warning(
                    "Source processor sandbox cleanup failed (%s)", type(exc).__name__
                )
            if absent:
                sandbox_ref = str(getattr(sandbox, "id", "") or "")
                if sandbox_ref:
                    release_slot_by_provider_ref(sandbox_ref, reason="deleted")
                elif slot is not None:
                    release_slot(slot.id, reason="deleted")
