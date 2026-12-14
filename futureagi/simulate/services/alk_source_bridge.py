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

MAX_RESPONSE_BYTES = 512 * 1024 * 1024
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
    response, which hold the sources, are never logged."""
    stderr = str(getattr(run, "stderr", "") or "")[-STDERR_TAIL_CHARS:]
    logger.warning(
        "Environment source processor failed: %s (exit code %s); stderr tail: %s",
        reason,
        getattr(run, "exit_code", None),
        redact_log_text(stderr) or "<empty>",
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
    sandbox = None
    try:
        sandbox = client.create(
            SandboxLaunchSpec(
                cpu_units=1,
                memory_mb=1024,
                disk_gb=2,
                ttl_seconds=300,
                os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
                labels={"futureagi.environment-sources": "1"},
                runtime_name=client.runtime_name,
            ),
            timeout=client.create_timeout_seconds,
        )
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
            raise ValueError("source processor exited with an error")
        # Guest code writes this file and sets its size: read no further than the cap.
        body = read_file_head(
            sandbox, "/work/source-response.json", MAX_RESPONSE_BYTES, timeout=30
        )
        if not body or not body.strip():
            _log_processor_failure(run, "the processor wrote no response")
            raise ValueError("empty response")
        try:
            response = json.loads(body)
        except ValueError:
            _log_processor_failure(run, "the processor wrote an unreadable response")
            raise
        if not isinstance(response, dict):
            raise ValueError("invalid response")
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
            try:
                sandbox.delete()
            except (RuntimeError, OSError, HTTPError) as exc:
                logging.getLogger(__name__).warning(
                    "Source processor sandbox cleanup failed (%s)", type(exc).__name__
                )
