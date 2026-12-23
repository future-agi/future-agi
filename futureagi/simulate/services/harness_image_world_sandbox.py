"""Run container-image inspection and build pre-check inside an isolated E2B helper sandbox.

Django stays free of `fi.alk` and Docker: untrusted OCI layers and SQLite files are
parsed inside a short-lived sandbox with deny-by-default per-registry egress (for
`inspect`) or zero network access (for `validate_staged`).
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from django.conf import settings

from simulate.services.harness_image_worlds import (
    DEFAULT_PURPOSE,
    TRUSTED_PROBE_SOURCES,
    _extract_registry_host,
    _map_container_image_error,
    _registry_secret_values,
    _scrub_secrets,
    _stage_refusal,
    validate_purpose,
)
from simulate.services.helper_sandbox import helper_sandbox
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import redact_log_text
from simulate.services.hosted_harness_gateway import (
    _alk_source_overlay,
    _validate_resolved_egress_domains,
)
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxFileTooLargeError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderUnavailableError,
    get_sandbox_provider,
    read_file_head,
)

logger = logging.getLogger(__name__)

REQUEST_VERSION = "container-image.request.v1"
RESPONSE_VERSION = "container-image.response.v1"
REQUEST_PATH = "/run/futureagi/container-image-request.json"
RESPONSE_PATH = "/work/container-image-response.json"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
STDERR_TAIL_CHARS = 1000

INSPECT_DEADLINE_SECONDS = 150
INSPECT_TIMEOUT_WRAPPER_SECONDS = 170
INSPECT_EXEC_TIMEOUT_SECONDS = 200
INSPECT_SANDBOX_TTL_SECONDS = 300
INSPECT_SANDBOX_CPU_UNITS = 2
INSPECT_SANDBOX_MEMORY_MB = 4096
INSPECT_SANDBOX_DISK_GB = 4

VALIDATE_TIMEOUT_WRAPPER_SECONDS = 30
VALIDATE_EXEC_TIMEOUT_SECONDS = 60
VALIDATE_SANDBOX_TTL_SECONDS = 180

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_DOCKER_HUB_HOSTS: frozenset[str] = frozenset(
    {
        "docker.io",
        "index.docker.io",
        "registry-1.docker.io",
        "registry.hub.docker.com",
    }
)
_DOCKER_HUB_EGRESS_DOMAINS: tuple[str, ...] = (
    "registry-1.docker.io",
    "auth.docker.io",
    "production.cloudflare.docker.com",
    "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
    "*.docker.io",
    "*.docker.com",
)
_GHCR_EGRESS_DOMAINS: tuple[str, ...] = (
    "ghcr.io",
    "pkg-containers.githubusercontent.com",
    "objects.githubusercontent.com",
)
_GCR_AR_EGRESS_DOMAINS: tuple[str, ...] = (
    "gcr.io",
    "*.gcr.io",
    "*.pkg.dev",
    "storage.googleapis.com",
)
_QUAY_EGRESS_DOMAINS: tuple[str, ...] = (
    "quay.io",
    "cdn.quay.io",
    "cdn01.quay.io",
    "cdn02.quay.io",
    "cdn03.quay.io",
    "*.amazonaws.com",
)
_ECR_EGRESS_DOMAINS: tuple[str, ...] = (
    "public.ecr.aws",
    "*.amazonaws.com",
)


def _extra_inspect_egress_domains() -> tuple[str, ...]:
    raw = getattr(settings, "HARNESS_CONTAINER_IMAGE_INSPECT_EGRESS_DOMAINS", ())
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    else:
        items = [str(part).strip() for part in (raw or ())]
    return tuple(
        normalized for item in items if (normalized := item.lower().rstrip("."))
    )


def egress_domains_for_image(image_ref: str) -> tuple[str, ...]:
    """Build the deny-by-default egress domain allowlist for inspecting ``image_ref``."""
    name_part = image_ref.split("@", 1)[0]
    host = _extract_registry_host(name_part)
    domains: set[str] = set()

    if host is None or host in _DOCKER_HUB_HOSTS:
        domains.update(_DOCKER_HUB_EGRESS_DOMAINS)
    elif host == "ghcr.io":
        domains.update(_GHCR_EGRESS_DOMAINS)
    elif host == "gcr.io" or host.endswith(".gcr.io") or host.endswith(".pkg.dev"):
        domains.update(_GCR_AR_EGRESS_DOMAINS)
        domains.add(host)
    elif host == "quay.io":
        domains.update(_QUAY_EGRESS_DOMAINS)
    elif host == "public.ecr.aws" or (
        ".dkr.ecr." in host and host.endswith(".amazonaws.com")
    ):
        domains.update(_ECR_EGRESS_DOMAINS)
        domains.add(host)
    else:
        domains.add(host)

    domains.update(_extra_inspect_egress_domains())
    resolved = tuple(sorted(domains))
    try:
        _validate_resolved_egress_domains(resolved, max_domains=None)
    except HostedHarnessError as exc:
        logger.warning(
            "Invalid container-image inspection egress allowlist rejected: %s",
            exc.code,
        )
        raise HostedHarnessError(
            "container_image_inspector_unavailable",
            "Container image inspection egress configuration is invalid.",
            status_code=503,
        ) from exc
    return resolved


def _canonical_repo_and_digest(ref: str) -> tuple[str, str, str | None]:
    """Normalize an OCI image reference to ``(registry, repo, digest_or_none)``.

    Handles Docker Hub implicit registry aliases and ``library/`` short form
    (e.g. ``nginx:alpine`` == ``docker.io/library/nginx:alpine`` == ``nginx@sha256:...``).
    """
    text = str(ref or "").strip()
    if "@" in text:
        name_part, digest_part = text.split("@", 1)
        digest: str | None = digest_part.strip().lower()
    else:
        name_part = text
        digest = None

    last_slash = name_part.rfind("/")
    colon_after_slash = name_part.find(":", last_slash + 1)
    repo_part = name_part[:colon_after_slash] if colon_after_slash != -1 else name_part

    first, sep, rest = repo_part.partition("/")
    if sep and ("." in first or ":" in first or first.lower() == "localhost"):
        registry = first.lower().rstrip(".")
        repo = rest
    else:
        registry = "docker.io"
        repo = repo_part

    if registry in _DOCKER_HUB_HOSTS:
        registry = "docker.io"
        if "/" not in repo:
            repo = f"library/{repo}"

    return registry, repo.lower(), digest


def _verify_inspected_identity(requested_ref: str, result: Mapping[str, Any]) -> None:
    """Reject a sandbox result whose probe source, repository, or pinned digest is untrusted."""
    probe_source = result.get("probe_source")
    if not isinstance(probe_source, str) or probe_source not in TRUSTED_PROBE_SOURCES:
        logger.warning(
            "Container image sandbox returned untrusted probe_source=%r",
            probe_source,
        )
        raise HostedHarnessError(
            "container_image_inspector_failed",
            "Container image inspection returned an untrusted probe source.",
            status_code=502,
        )

    req_registry, req_repo, req_digest = _canonical_repo_and_digest(requested_ref)

    raw_ret_ref = result.get("image_ref")
    if not isinstance(raw_ret_ref, str) or not raw_ret_ref.strip():
        logger.warning("Container image sandbox returned missing image_ref")
        raise HostedHarnessError(
            "container_image_inspector_failed",
            "Container image inspection returned a mismatched image reference.",
            status_code=502,
        )

    ret_registry, ret_repo, ret_digest = _canonical_repo_and_digest(raw_ret_ref)
    if (
        (ret_registry, ret_repo) != (req_registry, req_repo)
        or not ret_digest
        or not _SHA256_DIGEST_RE.fullmatch(ret_digest)
        or (req_digest is not None and ret_digest != req_digest)
    ):
        logger.warning(
            "Container image sandbox returned mismatched image_ref (requested=%s/%s)",
            req_registry,
            req_repo,
        )
        raise HostedHarnessError(
            "container_image_inspector_failed",
            "Container image inspection returned a mismatched image reference or digest.",
            status_code=502,
        )

    raw_resolved = result.get("resolved_image_digest")
    if raw_resolved is not None and raw_resolved != "":
        if not isinstance(raw_resolved, str):
            raise HostedHarnessError(
                "container_image_inspector_failed",
                "Container image inspection returned an invalid resolved digest.",
                status_code=502,
            )
        resolved_text = raw_resolved.strip()
        if resolved_text.startswith("sha256:"):
            resolved_digest = resolved_text.lower()
            if (
                not _SHA256_DIGEST_RE.fullmatch(resolved_digest)
                or resolved_digest != ret_digest
                or (req_digest is not None and resolved_digest != req_digest)
            ):
                logger.warning(
                    "Container image sandbox returned mismatched resolved_image_digest"
                )
                raise HostedHarnessError(
                    "container_image_inspector_failed",
                    "Container image inspection returned a mismatched image digest.",
                    status_code=502,
                )
        else:
            res_registry, res_repo, res_digest = _canonical_repo_and_digest(
                resolved_text
            )
            if (
                (res_registry, res_repo) != (req_registry, req_repo)
                or not res_digest
                or not _SHA256_DIGEST_RE.fullmatch(res_digest)
                or res_digest != ret_digest
                or (req_digest is not None and res_digest != req_digest)
            ):
                logger.warning(
                    "Container image sandbox returned mismatched resolved_image_digest repository or digest"
                )
                raise HostedHarnessError(
                    "container_image_inspector_failed",
                    "Container image inspection returned a mismatched image reference or digest.",
                    status_code=502,
                )


def _validate_registry_auth(
    registry_auth: Mapping[str, str],
) -> dict[str, str]:
    raw_username = registry_auth.get("username", "")
    raw_token = registry_auth.get("token", "")
    if not isinstance(raw_username, str) or not isinstance(raw_token, str):
        raise HostedHarnessError(
            "registry_auth_invalid",
            "Registry credentials contain invalid or disallowed characters.",
            status_code=400,
        )
    if (
        not raw_token.strip()
        or _CONTROL_CHAR_RE.search(raw_username)
        or _CONTROL_CHAR_RE.search(raw_token)
    ):
        raise HostedHarnessError(
            "registry_auth_invalid",
            "Registry credentials contain invalid or disallowed characters.",
            status_code=400,
        )
    return {"username": raw_username, "token": raw_token}


def _log_cli_failure(
    run: object,
    reason: str,
    *,
    operation: str,
    secret_values: Sequence[str] = (),
) -> None:
    raw_stderr = str(getattr(run, "stderr", "") or "")
    redacted = redact_log_text(_scrub_secrets(raw_stderr, secret_values))
    stderr_tail = redacted[-STDERR_TAIL_CHARS:] if redacted else ""
    logger.warning(
        "Container image sandbox CLI (%s) failed: %s (exit code %s); stderr tail: %s",
        operation,
        reason,
        getattr(run, "exit_code", None),
        stderr_tail or "<empty>",
    )


def _timeout_error(*, operation: str) -> HostedHarnessError:
    if operation == "inspect":
        return _stage_refusal(
            "inspection_timeout",
            "Container image inspection timed out. You can retry the inspection.",
            status_code=504,
            failed_stage="inspect_schema",
            retryable=True,
        )
    return HostedHarnessError(
        "inspection_timeout",
        "Container image validation timed out. You can retry the build.",
        status_code=504,
        retryable=True,
    )


def _unavailable_error(
    *, operation: str, retryable: bool = False
) -> HostedHarnessError:
    if operation == "inspect":
        return HostedHarnessError(
            "container_image_inspector_unavailable",
            "Container image inspection runtime is currently unavailable.",
            status_code=503,
            retryable=retryable,
        )
    return HostedHarnessError(
        "container_image_builder_unavailable",
        "Container image build validation runtime is currently unavailable.",
        status_code=503,
        retryable=retryable,
    )


def _failed_error(*, operation: str) -> HostedHarnessError:
    message = (
        "Container image inspection failed unexpectedly in the sandbox."
        if operation == "inspect"
        else "Container image validation failed unexpectedly in the sandbox."
    )
    return HostedHarnessError(
        "container_image_inspector_failed",
        message,
        status_code=502,
    )


def _structured_error_to_hosted_error(
    error_payload: Any,
    *,
    operation: str,
    image_ref: str,
    runtime: str,
    secret_values: Sequence[str] = (),
) -> HostedHarnessError:
    if not isinstance(error_payload, Mapping):
        return _failed_error(operation=operation)
    code = str(error_payload.get("code") or "").strip()
    if not code:
        return _failed_error(operation=operation)
    if code == "invalid_request":
        logger.warning(
            "Container image sandbox CLI (%s) rejected request payload (invalid_request)",
            operation,
        )
        return _failed_error(operation=operation)
    detail = str(error_payload.get("message") or error_payload.get("detail") or "")
    stage = error_payload.get("stage")
    if not isinstance(stage, str) or not stage.strip():
        stage = error_payload.get("failed_stage")
    retryable = bool(error_payload.get("retryable", False))
    details = error_payload.get("details")
    stages = error_payload.get("stages")
    if stages is None and isinstance(details, Mapping):
        stages = details.get("stages")
    adapter = SimpleNamespace(
        code=code,
        detail=detail,
        failed_stage=stage if isinstance(stage, str) else None,
        retryable=retryable,
        stages=stages,
    )
    return _map_container_image_error(
        adapter,
        image_ref=image_ref,
        runtime=runtime,
        secret_values=secret_values,
    )


def _run_container_image_cli(
    payload: dict[str, Any],
    *,
    operation: str,
    image_ref: str,
    runtime: str,
    allowed_domains: tuple[str, ...],
    timeout_wrapper_seconds: int,
    exec_timeout_seconds: int,
    ttl_seconds: int,
    cpu_units: int = 1,
    memory_mb: int = 1024,
    disk_gb: int = 2,
    secret_values: Sequence[str] = (),
    extra_cli_args: Sequence[str] = (),
) -> dict[str, Any]:
    request_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )

    try:
        provider = get_sandbox_provider()
    except (
        SandboxProviderUnavailableError,
        SandboxProviderConfigurationError,
    ) as exc:
        raise _unavailable_error(operation=operation, retryable=False) from exc
    except Exception as exc:
        raise _unavailable_error(operation=operation, retryable=True) from exc

    try:
        with helper_sandbox(
            labels={"futureagi.container-image": operation},
            cpu_units=cpu_units,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
            ttl_seconds=ttl_seconds,
            allowed_domains=allowed_domains,
            unrestricted_egress=False,
            provider=provider,
            overlay_loader=_alk_source_overlay,
            capacity_message=(
                "Container image sandbox capacity is temporarily full; retry shortly."
            ),
            cleanup_log_label="Container image helper",
        ) as helper:
            sandbox = helper.sandbox
            sandbox.fs.upload_file(request_bytes, REQUEST_PATH)
            extra_cli_suffix = (
                " " + " ".join(shlex.quote(str(arg)) for arg in extra_cli_args)
                if extra_cli_args
                else ""
            )
            command = (
                f"{helper.command_prefix}"
                f"timeout -k 5 {timeout_wrapper_seconds} "
                "python -m fi.alk.harness.container_image "
                f"--request {REQUEST_PATH} --output {RESPONSE_PATH}"
                f"{extra_cli_suffix}"
            )
            try:
                run = sandbox.process.exec(
                    command,
                    env=helper.env,
                    timeout=exec_timeout_seconds,
                )
            except TimeoutError as exc:
                raise _timeout_error(operation=operation) from exc
            except SandboxProviderError as exc:
                if exc.status_code == 408:
                    raise _timeout_error(operation=operation) from exc
                raise

            if run.exit_code in {124, 137}:
                _log_cli_failure(
                    run,
                    "exceeded its time limit",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _timeout_error(operation=operation)

            if run.exit_code not in {0, 1}:
                _log_cli_failure(
                    run,
                    "exited unexpectedly",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _failed_error(operation=operation)

            try:
                body = read_file_head(
                    sandbox,
                    RESPONSE_PATH,
                    MAX_RESPONSE_BYTES,
                    timeout=30,
                )
            except SandboxFileNotFoundError as exc:
                _log_cli_failure(
                    run,
                    "wrote no response file",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _unavailable_error(operation=operation, retryable=False) from exc
            except SandboxFileTooLargeError as exc:
                _log_cli_failure(
                    run,
                    "response exceeded maximum size",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _failed_error(operation=operation) from exc

            if not body or not body.strip():
                _log_cli_failure(
                    run,
                    "wrote an empty response file",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _failed_error(operation=operation)

            try:
                envelope = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                _log_cli_failure(
                    run,
                    "wrote unreadable JSON response",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _failed_error(operation=operation) from exc

            if (
                not isinstance(envelope, dict)
                or envelope.get("version") != RESPONSE_VERSION
                or envelope.get("operation") != operation
                or not isinstance(envelope.get("ok"), bool)
            ):
                _log_cli_failure(
                    run,
                    "returned an invalid response envelope",
                    operation=operation,
                    secret_values=secret_values,
                )
                raise _failed_error(operation=operation)

            if envelope["ok"]:
                result = envelope.get("result")
                if run.exit_code != 0 or not isinstance(result, dict):
                    _log_cli_failure(
                        run,
                        "returned an invalid success result",
                        operation=operation,
                        secret_values=secret_values,
                    )
                    raise _failed_error(operation=operation)
                return result

            raise _structured_error_to_hosted_error(
                envelope.get("error"),
                operation=operation,
                image_ref=image_ref,
                runtime=runtime,
                secret_values=secret_values,
            )
    except HostedHarnessError:
        raise
    except TimeoutError as exc:
        raise _timeout_error(operation=operation) from exc
    except (
        SandboxProviderUnavailableError,
        SandboxProviderConfigurationError,
    ) as exc:
        raise _unavailable_error(operation=operation, retryable=False) from exc
    except SandboxProviderError as exc:
        if exc.status_code == 408:
            raise _timeout_error(operation=operation) from exc
        raise _unavailable_error(operation=operation, retryable=True) from exc
    except Exception as exc:
        logger.warning(
            "Container image sandbox (%s) failed unexpectedly (%s)",
            operation,
            type(exc).__name__,
        )
        raise _failed_error(operation=operation) from exc


def inspect_in_sandbox(
    image_ref: str,
    runtime: str,
    *,
    purpose: str = DEFAULT_PURPOSE,
    registry_auth: Mapping[str, str] | None = None,
    openapi_spec: Any = None,
    mcp_tools: Any = None,
    schema_sql: str | None = None,
) -> dict[str, Any]:
    """Inspect a container image via pure-Python OCI pull inside an isolated sandbox."""
    validated_purpose = validate_purpose(purpose)
    secret_values = _registry_secret_values(registry_auth)

    payload: dict[str, Any] = {
        "version": REQUEST_VERSION,
        "operation": "inspect",
        "image_ref": image_ref,
        "runtime": runtime,
        "backend": "oci",
        "deadline_seconds": INSPECT_DEADLINE_SECONDS,
    }
    extra_cli_args: tuple[str, ...] = ()
    if validated_purpose != DEFAULT_PURPOSE:
        payload["purpose"] = validated_purpose
        extra_cli_args = ("--purpose", validated_purpose)
    if registry_auth is not None:
        payload["registry_auth"] = _validate_registry_auth(registry_auth)
    if openapi_spec is not None:
        payload["supplied_openapi_spec"] = openapi_spec
    if mcp_tools is not None:
        payload["supplied_mcp_tools"] = mcp_tools
    if schema_sql is not None:
        payload["supplied_schema_sql"] = schema_sql

    allowed_domains = egress_domains_for_image(image_ref)
    result = _run_container_image_cli(
        payload,
        operation="inspect",
        image_ref=image_ref,
        runtime=runtime,
        allowed_domains=allowed_domains,
        timeout_wrapper_seconds=INSPECT_TIMEOUT_WRAPPER_SECONDS,
        exec_timeout_seconds=INSPECT_EXEC_TIMEOUT_SECONDS,
        ttl_seconds=INSPECT_SANDBOX_TTL_SECONDS,
        cpu_units=INSPECT_SANDBOX_CPU_UNITS,
        memory_mb=INSPECT_SANDBOX_MEMORY_MB,
        disk_gb=INSPECT_SANDBOX_DISK_GB,
        secret_values=secret_values,
        extra_cli_args=extra_cli_args,
    )
    _verify_inspected_identity(image_ref, result)
    return result


def validate_staged_in_sandbox(
    staged_bytes: bytes, *, image_ref: str, runtime: str
) -> str:
    """Validate staged inspection bytes inside an air-gapped helper sandbox."""
    try:
        staged_inspection = json.loads(staged_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HostedHarnessError(
            "container_image_inspection_invalid",
            "Container image inspection payload is invalid for the selected runtime.",
            status_code=422,
        ) from exc
    if not isinstance(staged_inspection, dict):
        raise HostedHarnessError(
            "container_image_inspection_invalid",
            "Container image inspection payload is invalid for the selected runtime.",
            status_code=422,
        )

    payload: dict[str, Any] = {
        "version": REQUEST_VERSION,
        "operation": "validate_staged",
        "staged_inspection": staged_inspection,
    }
    result = _run_container_image_cli(
        payload,
        operation="validate_staged",
        image_ref=image_ref,
        runtime=runtime,
        allowed_domains=(),
        timeout_wrapper_seconds=VALIDATE_TIMEOUT_WRAPPER_SECONDS,
        exec_timeout_seconds=VALIDATE_EXEC_TIMEOUT_SECONDS,
        ttl_seconds=VALIDATE_SANDBOX_TTL_SECONDS,
    )
    fingerprint = result.get("fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise _failed_error(operation="validate_staged")
    return fingerprint
