"""E2B certification launch arm, egress policy, concurrency, and completion for Environment Hub."""

from __future__ import annotations

import json
import os
import re
import shlex
import urllib.parse
import uuid
from collections.abc import Mapping
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from omega_hub.models import Publisher
from simulate.models import EnvHubVersion, HostedHarnessJob
from simulate.models.env_hub import EnvHubCertification
from simulate.services.harness_releases import (
    AdaptationLaunch,
    designer_agent,
    download_release_archive,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    fail_unscheduled,
)
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.services.hosted_harness_key_retirement import (
    schedule_job_sandbox_key_retirement,
)
from simulate.services.hosted_harness_validation import validate_jsonb_strings
from simulate.services.hosted_sandbox import SANDBOX_ISOLATION_UNAVAILABLE

logger = structlog.get_logger(__name__)

ENV_HUB_JOB_SCHEMA = "futureagi.env-hub-job.v1"
ENV_HUB_JOB_RESULT_SCHEMA = "futureagi.env-hub-job-result.v1"
ENV_HUB_CERTIFICATION_SCHEMA = "futureagi.env-certification.v1"

ENV_HUB_PACKAGE_DIR = "/work/package"
ENV_HUB_BASE_DIR = "/work/base"
ENV_HUB_RESULT_DIR = "/work/result"
ENV_HUB_PACKAGE_ARCHIVE = "/work/env-hub-package.tar.gz"
ENV_HUB_BASE_ARCHIVE = "/work/env-hub-base.tar.gz"
ENV_HUB_BASE_ENVIRONMENT_ARCHIVE = "/work/env-hub-base-environment.tar.gz"
ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE = "/work/env-hub-base-public-suite.tar.gz"

ENV_HUB_RESULT_MAX_BYTES = 128 * 1024 * 1024
MAX_EXIT_3_RETRIES = 2
DEFAULT_CERTIFY_TTL_SECONDS = 1800
HANDLER_ISOLATION_ENV_NAME = "ALK_HANDLER_ISOLATION"
HANDLER_ISOLATION_NAMESPACE = "namespace"
PROCESS_ISOLATION_ENV_NAME = "ALK_PROCESS_ISOLATION"
PROCESS_ISOLATION_REQUIRED = "required"

CERTIFICATE_FILENAMES: tuple[str, ...] = ("certificate.json", "result.json")

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")

_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


class CertifierExitCode(IntEnum):
    CERTIFIED = 0
    REJECTED = 1
    INVALID_INPUT = 2
    UNMEASURED = 3


class CertificationOutcome(StrEnum):
    CERTIFIED = "certified"
    REJECTED = "rejected"
    PENDING = "pending"
    FAILED = "failed"
    CANCELED = "canceled"


class CertificationErrorCode(StrEnum):
    PRIVATE_PUBLISH_DISABLED = "env_hub_private_publish_disabled"
    CERTIFICATION_IN_PROGRESS = "env_hub_certification_in_progress"
    VERSION_NOT_PENDING = "env_hub_version_not_pending"
    VERSION_NOT_FOUND = "env_hub_version_not_found"
    PACKAGE_ARCHIVE_MISSING = "env_hub_package_archive_missing"
    PUBLISHER_INACTIVE = "env_hub_publisher_inactive"
    JOB_PAYLOAD_INVALID = "env_hub_job_payload_invalid"
    RESULT_MISSING = "env_hub_result_missing"
    RESULT_INVALID = "env_hub_result_invalid"
    RESULT_SCHEMA_INVALID = "env_hub_result_schema_invalid"
    RESULT_IDENTITY_MISMATCH = "env_hub_result_identity_mismatch"
    EXIT_STATUS_MISMATCH = "env_hub_exit_status_mismatch"
    CERTIFY_UNMEASURED = "env_hub_certify_unmeasured"
    RETRIES_EXHAUSTED = "env_hub_certify_retries_exhausted"
    JOB_FAILED = "env_hub_job_failed"
    JOB_CANCELED = "env_hub_job_canceled"


def private_publish_enabled() -> bool:
    """Return whether Environment Hub private publishing is enabled."""
    return bool(getattr(settings, "ENV_HUB_PRIVATE_PUBLISH", False))


def env_hub_certify_ttl_seconds() -> int:
    """Return the configured certification sandbox lifetime in seconds."""
    raw = getattr(settings, "ENV_HUB_CERTIFY_TTL_SECONDS", DEFAULT_CERTIFY_TTL_SECONDS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_CERTIFY_TTL_SECONDS
    return value if value > 0 else DEFAULT_CERTIFY_TTL_SECONDS


def env_hub_job_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Return ``metadata.env_hub_job`` when ``job`` is an Environment Hub certification job."""
    value = ((job.payload or {}).get("metadata") or {}).get("env_hub_job")
    return value if isinstance(value, dict) else None


def env_hub_job_result_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Return ``metadata.env_hub_job_result`` when recorded on ``job``."""
    value = ((job.payload or {}).get("metadata") or {}).get("env_hub_job_result")
    return value if isinstance(value, dict) else None


def env_hub_job_settled(job: HostedHarnessJob) -> bool:
    """True once an Environment Hub certification job reached a terminal state."""
    return env_hub_job_of(job) is not None and job.state in _TERMINAL_STATES


def _extract_callback_host(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").strip().lower()
    return host or None


def env_hub_egress_domains(
    job: HostedHarnessJob,
    *,
    endpoint_base_url: str | None = None,
) -> list[str]:
    """Return the Platform callback host ONLY for an Environment Hub certification job."""
    meta = env_hub_job_of(job)
    if meta is None or not private_publish_enabled():
        return []
    candidates = (
        endpoint_base_url,
        meta.get("callback_base_url"),
        getattr(settings, "HARNESS_PUBLIC_BASE_URL", None),
        os.environ.get("HARNESS_PUBLIC_BASE_URL"),
    )
    for candidate in candidates:
        host = _extract_callback_host(candidate)
        if host is not None:
            return [host]
    return []


def _version_has_base(version: EnvHubVersion) -> bool:
    parent = version.parent_version
    if parent is None:
        return False
    return bool(parent.object_key or parent.environment_release_id)


def _active_publisher_certification_exists(
    publisher_id: Any,
    *,
    exclude_job_id: Any = None,
) -> bool:
    active_query = Q(certification_status=EnvHubCertification.CERTIFYING.value) | (
        Q(certification_job__isnull=False)
        & Q(certification_job__deleted=False)
        & ~Q(certification_job__state__in=_TERMINAL_STATES)
    )
    queryset = EnvHubVersion.no_workspace_objects.filter(
        entry__publisher_id=publisher_id,
        deleted=False,
        entry__deleted=False,
    ).filter(active_query)
    if exclude_job_id is not None:
        queryset = queryset.exclude(certification_job_id=exclude_job_id)
    return queryset.exists()


def _exit_3_retry_count(version: EnvHubVersion) -> int:
    report = version.certification_report
    if not isinstance(report, Mapping):
        return 0
    raw = report.get("retry_count")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def env_hub_job_payload(
    version: EnvHubVersion,
    *,
    callback_base_url: str | None = None,
) -> dict[str, Any]:
    """Build a validated ``HostedHarnessJob`` payload for Environment Hub certification."""
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    entry = version.entry
    publisher = entry.publisher
    reference = f"@{publisher.handle}/{entry.name}@{version.version}"
    serializer = HarnessJobCreateSerializer(
        data={
            "agent": designer_agent(),
            "artifacts": {"level": "full"},
            "scenario_count": 1,
            "metadata": {"name": reference[:255]},
        },
        context={"composition": True},
    )
    if not serializer.is_valid():
        raise HostedHarnessError(
            CertificationErrorCode.JOB_PAYLOAD_INVALID.value,
            json.dumps(serializer.errors, default=str),
            status_code=400,
        )

    payload = serializer.validated_data
    payload["runtime"] = {
        **dict(payload.get("runtime") or {}),
        "max_duration_seconds": env_hub_certify_ttl_seconds(),
        "parallelism": 1,
    }
    payload["retry"] = {
        **dict(payload.get("retry") or {}),
        "max_infrastructure_attempts": 1,
    }
    payload["security"] = {
        **dict(payload.get("security") or {}),
        "allowed_egress_domains": [],
    }
    env_hub_metadata: dict[str, Any] = {
        "schema_version": ENV_HUB_JOB_SCHEMA,
        "version_id": str(version.id),
        "entry_id": str(entry.id),
        "publisher_id": str(publisher.id),
        "ref": reference,
        "version": version.version,
        "packaging_kind": str(version.packaging_kind),
        "package_digest": version.package_digest,
        "archive_sha256": version.archive_sha256,
        "object_key": version.object_key,
        "parent_version_id": (
            str(version.parent_version_id) if version.parent_version_id else None
        ),
        "has_base": _version_has_base(version),
    }
    if callback_base_url:
        env_hub_metadata["callback_base_url"] = callback_base_url
    payload["metadata"]["env_hub_job"] = env_hub_metadata
    document: dict[str, Any] = json.loads(json.dumps(payload, default=str))
    return document


def _revert_failed_dispatch(
    version_id: Any,
    job: HostedHarnessJob,
    *,
    reason: str,
) -> None:
    with transaction.atomic():
        locked_version = (
            EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
            .filter(id=version_id, certification_job_id=job.id, deleted=False)
            .first()
        )
        if locked_version is not None:
            locked_version.certification_status = EnvHubCertification.PENDING.value
            locked_version.certification_job = None
            locked_version.save(
                update_fields=["certification_status", "certification_job", "updated_at"]
            )
    fail_unscheduled(job, reason)


def start_certification_job(
    version: EnvHubVersion,
    *,
    endpoint_base_url: str | None = None,
    dispatch: bool = True,
) -> HostedHarnessJob:
    """Queue and dispatch a hosted certification job, enforcing one active job per publisher."""
    if not private_publish_enabled():
        raise HostedHarnessError(
            CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value,
            "Environment Hub private publishing is disabled.",
            status_code=404,
        )

    resolved_base_url = (
        endpoint_base_url.strip().rstrip("/")
        if isinstance(endpoint_base_url, str) and endpoint_base_url.strip()
        else (
            public_base_url(error_status=500)
            if dispatch
            else str(getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        )
    )

    publisher_id = (
        EnvHubVersion.no_workspace_objects.filter(id=version.id, deleted=False)
        .values_list("entry__publisher_id", flat=True)
        .first()
    )
    if publisher_id is None:
        raise HostedHarnessError(
            CertificationErrorCode.VERSION_NOT_FOUND.value,
            "Environment Hub version not found.",
            status_code=404,
        )

    with transaction.atomic():
        # Lock Publisher first to serialize concurrent certification starts across entries.
        publisher = (
            Publisher.objects.select_for_update(of=("self",))
            .select_related("owner_org")
            .filter(id=publisher_id)
            .first()
        )
        if (
            publisher is None
            or publisher.deleted
            or publisher.is_suspended
            or publisher.is_erased
            or publisher.kind == Publisher.Kind.USER
        ):
            raise HostedHarnessError(
                CertificationErrorCode.PUBLISHER_INACTIVE.value,
                "Environment Hub certification requires an active organization publisher.",
                status_code=403,
            )

        locked_version = (
            EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
            .select_related(
                "entry",
                "entry__publisher",
                "entry__owner_org",
                "entry__owner_workspace",
                "parent_version",
                "parent_version__environment_release",
                "parent_version__public_suite_release",
            )
            .filter(id=version.id, deleted=False)
            .first()
        )
        if locked_version is None:
            raise HostedHarnessError(
                CertificationErrorCode.VERSION_NOT_FOUND.value,
                "Environment Hub version not found.",
                status_code=404,
            )

        organization = locked_version.entry.owner_org or publisher.owner_org
        if organization is None:
            raise HostedHarnessError(
                CertificationErrorCode.PUBLISHER_INACTIVE.value,
                "Environment Hub certification requires an owning organization.",
                status_code=403,
            )
        if not locked_version.object_key:
            raise HostedHarnessError(
                CertificationErrorCode.PACKAGE_ARCHIVE_MISSING.value,
                "Environment Hub version has no uploaded package archive to certify.",
                status_code=422,
            )
        if locked_version.certification_status == EnvHubCertification.CERTIFYING.value:
            raise HostedHarnessError(
                CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value,
                "Certification is already in progress for this version.",
                status_code=409,
            )
        if locked_version.certification_status != EnvHubCertification.PENDING.value:
            raise HostedHarnessError(
                CertificationErrorCode.VERSION_NOT_PENDING.value,
                f"Version cannot start certification from status {locked_version.certification_status!r}.",
                status_code=409,
            )
        if _active_publisher_certification_exists(publisher.id):
            raise HostedHarnessError(
                CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value,
                "Publisher already has an active certification in progress.",
                status_code=409,
            )

        payload = env_hub_job_payload(
            locked_version,
            callback_base_url=resolved_base_url or None,
        )
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"env-hub-certify:{locked_version.id}:{uuid.uuid4()}",
            workspace=locked_version.entry.owner_workspace,
        )
        locked_version.certification_status = EnvHubCertification.CERTIFYING.value
        locked_version.certification_job = job
        locked_version.save(
            update_fields=["certification_status", "certification_job", "updated_at"]
        )

    if dispatch:
        from simulate.temporal.client import start_hosted_harness_gateway_workflow

        retry_cfg = job.payload["retry"]
        try:
            start_hosted_harness_gateway_workflow(
                str(job.id),
                resolved_base_url,
                retry_cfg["max_infrastructure_attempts"],
                retry_cfg["initial_backoff_seconds"],
                retry_cfg["max_backoff_seconds"],
            )
        except HostedHarnessError as exc:
            _revert_failed_dispatch(locked_version.id, job, reason=exc.message)
            raise

    return job


def _extract_tar_command(archive_path: str, target_dir: str) -> str:
    quoted_archive = shlex.quote(archive_path)
    quoted_target = shlex.quote(target_dir)
    return (
        f"mkdir -p {quoted_target} && "
        f"tar -xzf {quoted_archive} -C {quoted_target} && "
        f"rm {quoted_archive}"
    )


def _load_version_for_job(
    job: HostedHarnessJob, meta: Mapping[str, Any]
) -> EnvHubVersion | None:
    version_id = meta.get("version_id")
    if not version_id:
        return None
    return (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "parent_version",
            "parent_version__environment_release",
            "parent_version__public_suite_release",
        )
        .filter(id=version_id, deleted=False, entry__deleted=False)
        .first()
    )


def env_hub_launch_for(job: HostedHarnessJob) -> AdaptationLaunch | None:
    """Return the E2B launch contract for an Environment Hub certification job."""
    meta = env_hub_job_of(job)
    if meta is None or not private_publish_enabled():
        return None

    version = _load_version_for_job(job, meta)
    publisher_id = (
        version.entry.publisher_id
        if version is not None
        else meta.get("publisher_id")
    )
    if publisher_id and _active_publisher_certification_exists(
        publisher_id, exclude_job_id=job.id
    ):
        raise HostedHarnessError(
            CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value,
            "Publisher already has an active certification in progress.",
            status_code=409,
        )

    package_object_key = (
        version.object_key if version is not None else str(meta.get("object_key") or "")
    )
    if not package_object_key:
        raise HostedHarnessError(
            CertificationErrorCode.PACKAGE_ARCHIVE_MISSING.value,
            "Environment Hub certification job has no package archive to stage.",
            status_code=422,
        )

    uploads: list[tuple[str, bytes]] = [
        (ENV_HUB_PACKAGE_ARCHIVE, download_release_archive(package_object_key))
    ]
    prepare_parts: list[str] = [
        _extract_tar_command(ENV_HUB_PACKAGE_ARCHIVE, ENV_HUB_PACKAGE_DIR)
    ]

    has_base = False
    parent = version.parent_version if version is not None else None
    if parent is not None:
        if parent.object_key:
            uploads.append(
                (ENV_HUB_BASE_ARCHIVE, download_release_archive(parent.object_key))
            )
            prepare_parts.append(
                _extract_tar_command(ENV_HUB_BASE_ARCHIVE, ENV_HUB_BASE_DIR)
            )
            has_base = True
        elif parent.environment_release is not None:
            uploads.append(
                (
                    ENV_HUB_BASE_ENVIRONMENT_ARCHIVE,
                    download_release_archive(parent.environment_release.object_key),
                )
            )
            prepare_parts.append(
                _extract_tar_command(
                    ENV_HUB_BASE_ENVIRONMENT_ARCHIVE,
                    f"{ENV_HUB_BASE_DIR}/environment",
                )
            )
            # Only the train-only public suite is ever staged for a fork base.
            if parent.public_suite_release is not None:
                uploads.append(
                    (
                        ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE,
                        download_release_archive(
                            parent.public_suite_release.object_key
                        ),
                    )
                )
                prepare_parts.append(
                    _extract_tar_command(
                        ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE,
                        f"{ENV_HUB_BASE_DIR}/suite",
                    )
                )
            has_base = True
    elif isinstance(meta.get("base_object_key"), str) and meta["base_object_key"].strip():
        base_key = meta["base_object_key"].strip()
        uploads.append((ENV_HUB_BASE_ARCHIVE, download_release_archive(base_key)))
        prepare_parts.append(
            _extract_tar_command(ENV_HUB_BASE_ARCHIVE, ENV_HUB_BASE_DIR)
        )
        has_base = True

    prepare_parts.append(f"mkdir -p {shlex.quote(ENV_HUB_RESULT_DIR)}")

    command_parts = [
        "python -m fi.alk.harness.env_certify",
        f"--package {ENV_HUB_PACKAGE_DIR}",
    ]
    if has_base:
        command_parts.append(f"--base {ENV_HUB_BASE_DIR}")
    command_parts.append(f"--output {ENV_HUB_RESULT_DIR}")

    return AdaptationLaunch(
        uploads=tuple(uploads),
        prepare_command=" && ".join(prepare_parts),
        command=" ".join(command_parts),
    )


def _failure_envelope(
    code: str,
    message: str,
    *,
    stage: str = "certifying",
    domain: str = "environment",
    retryable: bool = False,
) -> dict[str, Any]:
    return {
        "domain": domain,
        "stage": stage,
        "code": str(code or CertificationErrorCode.JOB_FAILED.value)[:128],
        "message": str(message or "Environment Hub certification job failed.")[:2000],
        "retryable": bool(retryable),
    }


def _read_certificate_document(
    output: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if output is None:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_MISSING.value,
            "Certification sandbox left no readable output directory.",
            domain="platform_sync",
        )
    output_dir = Path(output)
    certificate_path: Path | None = None
    for filename in CERTIFICATE_FILENAMES:
        candidate = output_dir / filename
        if candidate.is_file():
            certificate_path = candidate
            break
    if certificate_path is None:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_MISSING.value,
            "Certification sandbox exited without writing a certificate result.",
            domain="platform_sync",
        )
    try:
        parsed = json.loads(certificate_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Could not parse certification result JSON: {exc}",
            domain="platform_sync",
        )
    if not isinstance(parsed, dict):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result must be a JSON object.",
            domain="platform_sync",
        )
    try:
        validate_jsonb_strings(parsed, field="env_hub_certification_report")
    except Exception as exc:  # noqa: BLE001
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Certification result contains invalid strings: {exc}",
            domain="platform_sync",
        )
    return parsed, None


def _merged_report(
    existing: Any,
    certificate: Mapping[str, Any] | None,
    *,
    outcome: CertificationOutcome,
    exit_code: int | None = None,
    retry_count: int | None = None,
    retries_exhausted: bool | None = None,
    failure: Mapping[str, Any] | None = None,
    job_id: Any = None,
) -> dict[str, Any]:
    base: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    if isinstance(certificate, Mapping):
        for key in (
            "schema_version",
            "package",
            "checks",
            "sample",
            "releases",
            "hosting",
            "answer_exposure",
            "alk",
        ):
            if key in certificate:
                base[key] = certificate[key]
    base["status"] = outcome.value
    if exit_code is not None:
        base["exit_code"] = int(exit_code)
    if retry_count is not None:
        base["retry_count"] = int(retry_count)
    if retries_exhausted is not None:
        base["retries_exhausted"] = bool(retries_exhausted)
    if job_id is not None:
        base["last_job_id"] = str(job_id)
    if failure is not None:
        base["failure"] = dict(failure)
    elif outcome in (CertificationOutcome.CERTIFIED, CertificationOutcome.REJECTED):
        base.pop("failure", None)
    return base


def _version_is_updatable_by_job(
    locked_version: EnvHubVersion | None,
    job_id: Any,
) -> bool:
    if locked_version is None:
        return False
    if locked_version.certification_status == EnvHubCertification.CERTIFIED.value:
        return False
    if (
        locked_version.certification_job_id is not None
        and locked_version.certification_job_id != job_id
    ):
        return False
    return True


def _apply_unmeasured_retry(
    locked_version: EnvHubVersion,
    *,
    job_id: Any,
    certificate: Mapping[str, Any] | None,
    exit_code: int | None,
    failure_code: str,
    failure_message: str,
) -> tuple[CertificationOutcome, int, bool, dict[str, Any]]:
    current_retries = _exit_3_retry_count(locked_version)
    if current_retries < MAX_EXIT_3_RETRIES:
        next_retries = current_retries + 1
        failure = _failure_envelope(
            failure_code,
            failure_message,
            domain="infrastructure",
            retryable=True,
        )
        locked_version.certification_status = EnvHubCertification.PENDING.value
        locked_version.certification_job = None
        locked_version.certification_report = _merged_report(
            locked_version.certification_report,
            certificate,
            outcome=CertificationOutcome.PENDING,
            exit_code=exit_code,
            retry_count=next_retries,
            retries_exhausted=False,
            failure=failure,
            job_id=job_id,
        )
        locked_version.save(
            update_fields=[
                "certification_status",
                "certification_job",
                "certification_report",
                "updated_at",
            ]
        )
        return CertificationOutcome.PENDING, next_retries, True, failure

    failure = _failure_envelope(
        CertificationErrorCode.RETRIES_EXHAUSTED.value,
        (
            f"Certification remained unmeasured after {MAX_EXIT_3_RETRIES} retries; "
            "stopping further retries."
        ),
        domain="infrastructure",
        retryable=False,
    )
    locked_version.certification_status = EnvHubCertification.REJECTED.value
    locked_version.certification_report = _merged_report(
        locked_version.certification_report,
        certificate,
        outcome=CertificationOutcome.FAILED,
        exit_code=exit_code,
        retry_count=current_retries,
        retries_exhausted=True,
        failure=failure,
        job_id=job_id,
    )
    locked_version.save(
        update_fields=[
            "certification_status",
            "certification_report",
            "updated_at",
        ]
    )
    return CertificationOutcome.FAILED, current_retries, False, failure


def _finalize_certified_version(
    locked_job: HostedHarnessJob,
    locked_version: EnvHubVersion,
    certificate: Mapping[str, Any],
    output: Path | None,
    now: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate certificate identity and finalize a certified EnvHubVersion on exit 0."""
    del output
    if certificate.get("schema_version") != ENV_HUB_CERTIFICATION_SCHEMA:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_SCHEMA_INVALID.value,
            (
                "Unexpected certification schema_version "
                f"{certificate.get('schema_version')!r}."
            ),
            domain="platform_sync",
        )
    if str(certificate.get("status") or "") != CertificationOutcome.CERTIFIED.value:
        return None, _failure_envelope(
            CertificationErrorCode.EXIT_STATUS_MISMATCH.value,
            (
                "Certifier exited 0 but reported non-certified status "
                f"{certificate.get('status')!r}."
            ),
            domain="platform_sync",
        )

    package_section = certificate.get("package")
    if isinstance(package_section, Mapping):
        reported_digest = str(package_section.get("digest") or "").strip()
        if (
            reported_digest
            and locked_version.package_digest
            and reported_digest != locked_version.package_digest
        ):
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
                "Certification result package digest does not match submitted version.",
                domain="platform_sync",
            )

    releases = certificate.get("releases")
    if not isinstance(releases, Mapping):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result is missing release digests.",
            domain="platform_sync",
        )
    environment_digest = str(releases.get("environment") or "").strip()
    suite_digest = str(releases.get("suite") or "").strip()
    if not _SHA256_RE.fullmatch(environment_digest) or not _SHA256_RE.fullmatch(
        suite_digest
    ):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result must include valid sha256 environment and suite digests.",
            domain="platform_sync",
        )

    locked_version.certification_status = EnvHubCertification.CERTIFIED.value
    locked_version.certified_at = now
    locked_version.environment_digest = environment_digest
    locked_version.suite_digest = suite_digest
    locked_version.certification_report = _merged_report(
        locked_version.certification_report,
        certificate,
        outcome=CertificationOutcome.CERTIFIED,
        exit_code=CertifierExitCode.CERTIFIED.value,
        job_id=locked_job.id,
    )
    locked_version.save(
        update_fields=[
            "certification_status",
            "certified_at",
            "environment_digest",
            "suite_digest",
            "certification_report",
            "updated_at",
        ]
    )
    job_result = {
        "schema_version": ENV_HUB_JOB_RESULT_SCHEMA,
        "version_id": str(locked_version.id),
        "exit_code": CertifierExitCode.CERTIFIED.value,
        "outcome": CertificationOutcome.CERTIFIED.value,
        "environment_digest": environment_digest,
        "suite_digest": suite_digest,
    }
    return job_result, None


def complete_env_hub_job(
    job: HostedHarnessJob,
    output: Path | None,
    *,
    exit_code: int = CertifierExitCode.CERTIFIED,
) -> HostedHarnessJob:
    """Settle an E2B Environment Hub certification job from `/work/result`."""
    job.refresh_from_db()
    if env_hub_job_settled(job):
        return job

    meta = env_hub_job_of(job)
    if meta is None:
        return job

    canceled = bool(job.cancel_requested_at or job.deleted)
    parsed_certificate: dict[str, Any] | None = None
    read_failure: dict[str, Any] | None = None
    if not canceled:
        parsed_certificate, read_failure = _read_certificate_document(output)

    with transaction.atomic():
        locked_job = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if env_hub_job_settled(locked_job):
            return locked_job

        canceled = bool(locked_job.cancel_requested_at or locked_job.deleted)
        version_id = meta.get("version_id")
        locked_version = (
            EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
            .select_related("entry", "entry__publisher", "entry__owner_org", "entry__owner_workspace")
            .filter(id=version_id, deleted=False, entry__deleted=False)
            .first()
            if version_id
            else None
        )

        now = timezone.now()
        job_result: dict[str, Any] | None = None
        failure: dict[str, Any] | None = None
        final_state = HostedHarnessJob.State.FAILED

        if canceled:
            final_state = HostedHarnessJob.State.CANCELED
            if _version_is_updatable_by_job(locked_version, locked_job.id):
                assert locked_version is not None
                cancel_failure = _failure_envelope(
                    CertificationErrorCode.JOB_CANCELED.value,
                    "Environment Hub certification job was canceled.",
                    domain="infrastructure",
                )
                locked_version.certification_status = EnvHubCertification.REJECTED.value
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    None,
                    outcome=CertificationOutcome.CANCELED,
                    failure=cancel_failure,
                    job_id=locked_job.id,
                )
                locked_version.save(
                    update_fields=[
                        "certification_status",
                        "certification_report",
                        "updated_at",
                    ]
                )
        elif locked_version is None:
            failure = _failure_envelope(
                CertificationErrorCode.VERSION_NOT_FOUND.value,
                "Linked Environment Hub version no longer exists.",
                domain="platform_sync",
            )
            final_state = HostedHarnessJob.State.FAILED
        elif not _version_is_updatable_by_job(locked_version, locked_job.id):
            failure = _failure_envelope(
                CertificationErrorCode.JOB_FAILED.value,
                "Environment Hub certification job was superseded.",
                domain="platform_sync",
            )
            final_state = HostedHarnessJob.State.FAILED
        elif exit_code == CertifierExitCode.UNMEASURED:
            outcome, retry_count, retryable, failure = _apply_unmeasured_retry(
                locked_version,
                job_id=locked_job.id,
                certificate=parsed_certificate,
                exit_code=int(exit_code),
                failure_code=CertificationErrorCode.CERTIFY_UNMEASURED.value,
                failure_message=(
                    "Certification exited with code 3 (unmeasured or isolation unavailable)."
                ),
            )
            job_result = {
                "schema_version": ENV_HUB_JOB_RESULT_SCHEMA,
                "version_id": str(locked_version.id),
                "exit_code": CertifierExitCode.UNMEASURED.value,
                "outcome": outcome.value,
                "retry_count": retry_count,
                "retryable": retryable,
            }
            final_state = HostedHarnessJob.State.FAILED
        elif exit_code in (CertifierExitCode.REJECTED, CertifierExitCode.INVALID_INPUT):
            if read_failure is not None or parsed_certificate is None:
                failure = read_failure or _failure_envelope(
                    CertificationErrorCode.RESULT_MISSING.value,
                    "Certification exited rejected without writing a result file.",
                    domain="platform_sync",
                )
                locked_version.certification_status = EnvHubCertification.REJECTED.value
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    None,
                    outcome=CertificationOutcome.REJECTED,
                    exit_code=int(exit_code),
                    failure=failure,
                    job_id=locked_job.id,
                )
                locked_version.save(
                    update_fields=[
                        "certification_status",
                        "certification_report",
                        "updated_at",
                    ]
                )
                final_state = HostedHarnessJob.State.FAILED
            elif (
                str(parsed_certificate.get("status") or "")
                == CertificationOutcome.CERTIFIED.value
            ):
                failure = _failure_envelope(
                    CertificationErrorCode.EXIT_STATUS_MISMATCH.value,
                    (
                        f"Certifier exited {exit_code} with contradictory certified status."
                    ),
                    domain="platform_sync",
                )
                locked_version.certification_status = EnvHubCertification.REJECTED.value
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    parsed_certificate,
                    outcome=CertificationOutcome.REJECTED,
                    exit_code=int(exit_code),
                    failure=failure,
                    job_id=locked_job.id,
                )
                locked_version.save(
                    update_fields=[
                        "certification_status",
                        "certification_report",
                        "updated_at",
                    ]
                )
                final_state = HostedHarnessJob.State.FAILED
            else:
                locked_version.certification_status = EnvHubCertification.REJECTED.value
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    parsed_certificate,
                    outcome=CertificationOutcome.REJECTED,
                    exit_code=int(exit_code),
                    job_id=locked_job.id,
                )
                locked_version.save(
                    update_fields=[
                        "certification_status",
                        "certification_report",
                        "updated_at",
                    ]
                )
                job_result = {
                    "schema_version": ENV_HUB_JOB_RESULT_SCHEMA,
                    "version_id": str(locked_version.id),
                    "exit_code": int(exit_code),
                    "outcome": CertificationOutcome.REJECTED.value,
                }
                final_state = HostedHarnessJob.State.COMPLETED
        elif exit_code == CertifierExitCode.CERTIFIED:
            if read_failure is not None or parsed_certificate is None:
                failure = read_failure or _failure_envelope(
                    CertificationErrorCode.RESULT_MISSING.value,
                    "Certification sandbox exited 0 without a readable result.",
                    domain="platform_sync",
                )
                locked_version.certification_status = EnvHubCertification.REJECTED.value
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    None,
                    outcome=CertificationOutcome.FAILED,
                    exit_code=CertifierExitCode.CERTIFIED.value,
                    failure=failure,
                    job_id=locked_job.id,
                )
                locked_version.save(
                    update_fields=[
                        "certification_status",
                        "certification_report",
                        "updated_at",
                    ]
                )
                final_state = HostedHarnessJob.State.FAILED
            else:
                job_result, failure = _finalize_certified_version(
                    locked_job,
                    locked_version,
                    parsed_certificate,
                    output,
                    now,
                )
                if failure is not None or job_result is None:
                    failure = failure or _failure_envelope(
                        CertificationErrorCode.RESULT_INVALID.value,
                        "Certification result failed validation.",
                        domain="platform_sync",
                    )
                    locked_version.certification_status = (
                        EnvHubCertification.REJECTED.value
                    )
                    locked_version.certification_report = _merged_report(
                        locked_version.certification_report,
                        parsed_certificate,
                        outcome=CertificationOutcome.FAILED,
                        exit_code=CertifierExitCode.CERTIFIED.value,
                        failure=failure,
                        job_id=locked_job.id,
                    )
                    locked_version.save(
                        update_fields=[
                            "certification_status",
                            "certification_report",
                            "updated_at",
                        ]
                    )
                    job_result = None
                    final_state = HostedHarnessJob.State.FAILED
                else:
                    final_state = HostedHarnessJob.State.COMPLETED
        else:
            failure = _failure_envelope(
                CertificationErrorCode.JOB_FAILED.value,
                f"Certifier exited with unexpected code {exit_code}.",
                domain="infrastructure",
            )
            locked_version.certification_status = EnvHubCertification.REJECTED.value
            locked_version.certification_report = _merged_report(
                locked_version.certification_report,
                parsed_certificate,
                outcome=CertificationOutcome.FAILED,
                exit_code=int(exit_code),
                failure=failure,
                job_id=locked_job.id,
            )
            locked_version.save(
                update_fields=[
                    "certification_status",
                    "certification_report",
                    "updated_at",
                ]
            )
            final_state = HostedHarnessJob.State.FAILED

        payload = dict(locked_job.payload or {})
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "env_hub_job_result": job_result,
        }
        locked_job.payload = payload
        locked_job.state = final_state
        locked_job.current_stage = final_state
        locked_job.failure = failure
        locked_job.terminal_at = now
        locked_job.content_updated_at = now
        locked_job.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "content_updated_at",
                "updated_at",
            ]
        )
        schedule_job_sandbox_key_retirement(locked_job.id)
        return locked_job


def reconcile_env_hub_job_failure(job: HostedHarnessJob) -> None:
    """Update the linked ``EnvHubVersion`` when a certification job ends without a result.

    Caller holds the transaction and row lock on ``job`` (invoked from
    ``hosted_harness._settle_job``).
    """
    meta = env_hub_job_of(job)
    if meta is None:
        return
    version_id = meta.get("version_id")
    if not version_id:
        return
    locked_version = (
        EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
        .filter(id=version_id, deleted=False)
        .first()
    )
    if not _version_is_updatable_by_job(locked_version, job.id):
        return
    assert locked_version is not None

    raw_failure = job.failure if isinstance(job.failure, Mapping) else {}
    failure_code = str(raw_failure.get("code") or "")
    if failure_code == SANDBOX_ISOLATION_UNAVAILABLE:
        _apply_unmeasured_retry(
            locked_version,
            job_id=job.id,
            certificate=None,
            exit_code=None,
            failure_code=SANDBOX_ISOLATION_UNAVAILABLE,
            failure_message=str(
                raw_failure.get("message")
                or "Sandbox isolation is unavailable on this runtime."
            ),
        )
        return

    default_code = (
        CertificationErrorCode.JOB_CANCELED.value
        if job.state == HostedHarnessJob.State.CANCELED
        else CertificationErrorCode.RESULT_MISSING.value
    )
    default_message = (
        "Environment Hub certification job was canceled."
        if job.state == HostedHarnessJob.State.CANCELED
        else "Environment Hub certification job ended without a result."
    )
    failure = _failure_envelope(
        failure_code or default_code,
        str(raw_failure.get("message") or default_message),
        stage=str(raw_failure.get("stage") or "certifying"),
        domain=str(raw_failure.get("domain") or "infrastructure"),
    )
    outcome = (
        CertificationOutcome.CANCELED
        if job.state == HostedHarnessJob.State.CANCELED
        else CertificationOutcome.FAILED
    )
    locked_version.certification_status = EnvHubCertification.REJECTED.value
    locked_version.certification_report = _merged_report(
        locked_version.certification_report,
        None,
        outcome=outcome,
        failure=failure,
        job_id=job.id,
    )
    locked_version.save(
        update_fields=["certification_status", "certification_report", "updated_at"]
    )


__all__ = [
    "CERTIFICATE_FILENAMES",
    "DEFAULT_CERTIFY_TTL_SECONDS",
    "ENV_HUB_BASE_ARCHIVE",
    "ENV_HUB_BASE_DIR",
    "ENV_HUB_BASE_ENVIRONMENT_ARCHIVE",
    "ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE",
    "ENV_HUB_CERTIFICATION_SCHEMA",
    "ENV_HUB_JOB_RESULT_SCHEMA",
    "ENV_HUB_JOB_SCHEMA",
    "ENV_HUB_PACKAGE_ARCHIVE",
    "ENV_HUB_PACKAGE_DIR",
    "ENV_HUB_RESULT_DIR",
    "ENV_HUB_RESULT_MAX_BYTES",
    "HANDLER_ISOLATION_ENV_NAME",
    "HANDLER_ISOLATION_NAMESPACE",
    "MAX_EXIT_3_RETRIES",
    "PROCESS_ISOLATION_ENV_NAME",
    "PROCESS_ISOLATION_REQUIRED",
    "CertificationErrorCode",
    "CertificationOutcome",
    "CertifierExitCode",
    "complete_env_hub_job",
    "env_hub_certify_ttl_seconds",
    "env_hub_egress_domains",
    "env_hub_job_of",
    "env_hub_job_payload",
    "env_hub_job_result_of",
    "env_hub_job_settled",
    "env_hub_launch_for",
    "private_publish_enabled",
    "reconcile_env_hub_job_failure",
    "start_certification_job",
]
