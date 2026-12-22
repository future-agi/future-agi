"""E2B certification launch arm, egress policy, concurrency, and completion for Environment Hub."""

from __future__ import annotations

import json
import os
import random
import re
import shlex
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
import zlib
from collections.abc import Mapping
from decimal import Decimal
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from omega_hub.models import Publisher
from omega_hub.services import blocklist
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.models.env_hub import EnvHubCertification, EnvHubVisibility
from simulate.services import harness_releases
from simulate.services.env_hub.preview import (
    MAX_PREVIEW_BYTES,
    PreviewValidationError,
    validate_preview,
)
from simulate.services.env_hub.publishing import (
    EnvHubPublishError,
    publish_version,
    require_non_system_organization,
)
from simulate.services.harness_releases import (
    ENV_PACKAGE_SOURCE,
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
PREVIEW_FILENAME = "preview.json"

_ENV_DIR_NAMES: tuple[str, ...] = ("environment",)
_ENV_ARCHIVE_NAMES: tuple[str, ...] = (
    "environment.tar.gz",
    "environment_release.tar.gz",
)
_SUITE_DIR_NAMES: tuple[str, ...] = ("suite",)
_SUITE_ARCHIVE_NAMES: tuple[str, ...] = ("suite.tar.gz", "suite_release.tar.gz")
_PUBLIC_SUITE_DIR_NAMES: tuple[str, ...] = ("public_suite", "public-suite")
_PUBLIC_SUITE_ARCHIVE_NAMES: tuple[str, ...] = (
    "public_suite.tar.gz",
    "public_suite_release.tar.gz",
    "public-suite.tar.gz",
)
_MAX_RELEASE_MEMBERS = 20_000
_DISALLOWED_CERTIFIED_CHECK_STATUSES = frozenset({"failed", "unmeasured", "error"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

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
    RESULT_TEMPLATE_MISMATCH = "env_hub_result_template_mismatch"
    RELEASE_ARTIFACTS_MISSING = "env_hub_release_artifacts_missing"
    RELEASE_DIGEST_MISMATCH = "env_hub_release_digest_mismatch"
    RELEASE_SOURCE_INVALID = "env_hub_release_source_invalid"
    RELEASE_LINEAGE_INVALID = "env_hub_release_lineage_invalid"
    PREVIEW_INVALID = "env_hub_preview_invalid"
    ORGANIZATION_REQUIRED = "env_hub_organization_required"
    RELEASE_BLOCKED = "env_hub_release_blocked"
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
    template_reference = str(
        getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
    ).strip()
    template_build_id = str(
        getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
    ).strip()
    if template_reference:
        env_hub_metadata["template"] = template_reference
    if template_build_id:
        env_hub_metadata["template_build_id"] = template_build_id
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


def _extract_tarball_safely(archive_path: Path, target_dir: Path) -> None:
    """Safely unpack a sealed release tarball into ``target_dir`` without symlinks or traversal."""
    if archive_path.is_symlink():
        raise HostedHarnessError(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Release archive {archive_path.name!r} cannot be a symlink.",
            status_code=422,
        )
    if archive_path.stat().st_size > ENV_HUB_RESULT_MAX_BYTES:
        raise HostedHarnessError(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Release archive {archive_path.name!r} exceeds size limit.",
            status_code=422,
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve()
    total_bytes = 0
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member_index, member in enumerate(archive.getmembers(), start=1):
                if member_index > _MAX_RELEASE_MEMBERS:
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} exceeds member limit.",
                        status_code=422,
                    )
                if member.issym() or member.islnk() or not (
                    member.isfile() or member.isdir()
                ):
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} contains disallowed entry {member.name!r}.",
                        status_code=422,
                    )
                raw_name = member.name
                if "\\" in raw_name or _CONTROL_CHAR_RE.search(raw_name):
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} has unsafe path {raw_name!r}.",
                        status_code=422,
                    )
                posix = PurePosixPath(raw_name)
                if posix.is_absolute() or ".." in posix.parts:
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} has path traversal {raw_name!r}.",
                        status_code=422,
                    )
                normalized_parts = [part for part in posix.parts if part not in {"", "."}]
                if not normalized_parts:
                    if member.isdir():
                        continue
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} has empty file path.",
                        status_code=422,
                    )
                destination = target_dir.joinpath(*normalized_parts)
                if not destination.resolve().is_relative_to(resolved_target):
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} escapes target directory.",
                        status_code=422,
                    )
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                if member.size < 0 or total_bytes + int(member.size) > ENV_HUB_RESULT_MAX_BYTES:
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} exceeds unpacked byte limit.",
                        status_code=422,
                    )
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Could not read regular file {raw_name!r} from {archive_path.name!r}.",
                        status_code=422,
                    )
                body = extracted.read(ENV_HUB_RESULT_MAX_BYTES - total_bytes + 1)
                total_bytes += len(body)
                if total_bytes > ENV_HUB_RESULT_MAX_BYTES:
                    raise HostedHarnessError(
                        CertificationErrorCode.RESULT_INVALID.value,
                        f"Release archive {archive_path.name!r} exceeds unpacked byte limit.",
                        status_code=422,
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(body)
    except HostedHarnessError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        raise HostedHarnessError(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Could not unpack release archive {archive_path.name!r}: {exc}",
            status_code=422,
        ) from exc


def _materialize_release_dir(
    output_dir: Path,
    scratch_root: Path,
    *,
    label: str,
    dir_names: tuple[str, ...],
    archive_names: tuple[str, ...],
    required: bool,
) -> tuple[Path | None, dict[str, Any] | None]:
    resolved_output = output_dir.resolve()
    matches: list[tuple[str, Path]] = []
    for candidate_name in dir_names:
        candidate = output_dir / candidate_name
        if candidate.is_symlink():
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release directory {candidate_name!r} cannot be a symlink.",
                domain="platform_sync",
            )
        if candidate.is_dir():
            matches.append(("dir", candidate))
    for candidate_name in archive_names:
        candidate = output_dir / candidate_name
        if candidate.is_symlink():
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release archive {candidate_name!r} cannot be a symlink.",
                domain="platform_sync",
            )
        if candidate.is_file():
            matches.append(("archive", candidate))

    if len(matches) > 1:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Ambiguous duplicate {label} release artifacts in certification output.",
            domain="platform_sync",
        )
    if not matches:
        if required:
            return None, _failure_envelope(
                CertificationErrorCode.RELEASE_ARTIFACTS_MISSING.value,
                f"Certification output is missing sealed {label} release bytes.",
                domain="platform_sync",
            )
        return None, None

    kind, path = matches[0]
    if kind == "dir":
        if not path.resolve().is_relative_to(resolved_output):
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release directory {path.name!r} escapes certification output.",
                domain="platform_sync",
            )
        return path, None

    target = scratch_root / label
    try:
        _extract_tarball_safely(path, target)
    except HostedHarnessError as exc:
        return None, _failure_envelope(exc.code, exc.message, domain="platform_sync")
    return target, None


def _extract_derived_from_digest(manifest: Mapping[str, Any]) -> str:
    raw = manifest.get("derived_from")
    if raw is None and isinstance(manifest.get("provenance"), Mapping):
        raw = manifest["provenance"].get("derived_from")
    if isinstance(raw, Mapping):
        raw = raw.get("digest")
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.startswith("release:"):
        return cleaned.removeprefix("release:").strip()
    return cleaned


def _suite_held_out_task_ids(
    suite_dir: Path, suite_manifest: Mapping[str, Any]
) -> set[str]:
    held_out: set[str] = set()
    splits_path = suite_dir / "splits.json"
    if splits_path.is_file() and not splits_path.is_symlink():
        try:
            splits_doc = json.loads(splits_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            splits_doc = None
        if isinstance(splits_doc, Mapping):
            raw_splits = (
                splits_doc.get("splits") if "splits" in splits_doc else splits_doc
            )
            if isinstance(raw_splits, Mapping):
                for task_id, split_name in raw_splits.items():
                    if isinstance(task_id, str) and split_name == "test":
                        held_out.add(task_id)
    for scenario in suite_manifest.get("scenarios") or []:
        if (
            isinstance(scenario, Mapping)
            and scenario.get("split") == "test"
            and isinstance(scenario.get("key"), str)
        ):
            held_out.add(scenario["key"])
    return held_out


def _load_and_validate_preview(
    output_dir: Path,
    certificate: Mapping[str, Any],
    held_out_task_ids: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    preview_path = output_dir / PREVIEW_FILENAME
    file_preview: dict[str, Any] | None = None
    if preview_path.is_symlink():
        return None, _failure_envelope(
            CertificationErrorCode.PREVIEW_INVALID.value,
            "Preview file cannot be a symlink.",
            domain="platform_sync",
        )
    if preview_path.is_file():
        if preview_path.stat().st_size > MAX_PREVIEW_BYTES * 2:
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                "Preview file exceeds maximum allowed size.",
                domain="platform_sync",
            )
        try:
            parsed = json.loads(preview_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                f"Could not parse preview JSON: {exc}",
                domain="platform_sync",
            )
        if not isinstance(parsed, Mapping):
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                "Preview document must be a JSON object.",
                domain="platform_sync",
            )
        try:
            file_preview = dict(validate_preview(parsed))
        except PreviewValidationError as exc:
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                str(exc),
                domain="platform_sync",
            )

    inline_preview: dict[str, Any] | None = None
    if "preview" in certificate and certificate.get("preview") is not None:
        raw_inline = certificate.get("preview")
        if not isinstance(raw_inline, Mapping):
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                "Certificate preview must be a JSON object.",
                domain="platform_sync",
            )
        try:
            inline_preview = dict(validate_preview(raw_inline))
        except PreviewValidationError as exc:
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                str(exc),
                domain="platform_sync",
            )

    if file_preview is None and inline_preview is None:
        return None, _failure_envelope(
            CertificationErrorCode.PREVIEW_INVALID.value,
            "Certification output is missing a validated preview.",
            domain="platform_sync",
        )
    if (
        file_preview is not None
        and inline_preview is not None
        and file_preview != inline_preview
    ):
        return None, _failure_envelope(
            CertificationErrorCode.PREVIEW_INVALID.value,
            "Preview file does not match certificate preview.",
            domain="platform_sync",
        )

    validated = file_preview if file_preview is not None else inline_preview
    assert validated is not None
    try:
        validate_jsonb_strings(validated, field="env_hub_preview")
    except Exception as exc:  # noqa: BLE001
        return None, _failure_envelope(
            CertificationErrorCode.PREVIEW_INVALID.value,
            f"Preview contains invalid strings: {exc}",
            domain="platform_sync",
        )
    for task_card in validated["tasks"]:
        if task_card["id"] in held_out_task_ids:
            return None, _failure_envelope(
                CertificationErrorCode.PREVIEW_INVALID.value,
                "Preview contains a held-out task id.",
                domain="platform_sync",
            )
    return validated, None


def _validate_version_identity(
    meta: Mapping[str, Any],
    locked_version: EnvHubVersion,
    certificate: Mapping[str, Any],
) -> dict[str, Any] | None:
    if str(meta.get("version_id") or "") != str(locked_version.id):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification job metadata version_id does not match version.",
            domain="platform_sync",
        )
    meta_entry_id = str(meta.get("entry_id") or "").strip()
    if meta_entry_id and meta_entry_id != str(locked_version.entry_id):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification job metadata entry_id does not match version entry.",
            domain="platform_sync",
        )
    meta_pkg_digest = str(meta.get("package_digest") or "").strip()
    if (
        meta_pkg_digest
        and locked_version.package_digest
        and meta_pkg_digest != locked_version.package_digest
    ):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification job metadata package_digest does not match version.",
            domain="platform_sync",
        )

    package_section = certificate.get("package")
    if not isinstance(package_section, Mapping):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report is missing package identity.",
            domain="platform_sync",
        )

    expected_entry_ref = (
        f"@{locked_version.entry.publisher.handle}/{locked_version.entry.name}"
    )
    expected_full_ref = f"{expected_entry_ref}@{locked_version.version}"
    reported_name = str(package_section.get("name") or "").strip()
    reported_version = str(package_section.get("version") or "").strip()
    reported_kind = str(package_section.get("kind") or "").strip()
    reported_digest = str(package_section.get("digest") or "").strip()

    if reported_name != expected_entry_ref:
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report package name does not match submitted entry.",
            domain="platform_sync",
        )
    if reported_version != locked_version.version:
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report package version does not match submitted version.",
            domain="platform_sync",
        )
    if reported_kind != str(locked_version.packaging_kind):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report packaging kind does not match submitted version.",
            domain="platform_sync",
        )
    if locked_version.package_digest and reported_digest != locked_version.package_digest:
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report package digest does not match submitted version.",
            domain="platform_sync",
        )
    reported_ref = str(package_section.get("ref") or "").strip()
    if reported_ref and reported_ref not in {expected_entry_ref, expected_full_ref}:
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report package ref does not match submitted version.",
            domain="platform_sync",
        )
    reported_version_id = str(
        certificate.get("version_id") or package_section.get("version_id") or ""
    ).strip()
    if reported_version_id and reported_version_id != str(locked_version.id):
        return _failure_envelope(
            CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
            "Certification report version_id does not match submitted version.",
            domain="platform_sync",
        )
    return None


def _validate_template_identity(
    meta: Mapping[str, Any],
    latest_attempt: HostedHarnessAttempt | None,
    certificate: Mapping[str, Any],
) -> dict[str, Any] | None:
    meta_template = str(meta.get("template") or "").strip()
    meta_build_id = str(meta.get("template_build_id") or "").strip()
    attempt_template = (
        str(latest_attempt.snapshot_name or "").strip()
        if latest_attempt is not None
        else ""
    )
    attempt_build_id = (
        str(latest_attempt.snapshot_digest or "").strip()
        if latest_attempt is not None
        else ""
    )
    settings_template = str(
        getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "") or ""
    ).strip()
    settings_build_id = str(
        getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "") or ""
    ).strip()

    if meta_template and attempt_template and meta_template != attempt_template:
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "Launched sandbox template does not match job expected template.",
            domain="platform_sync",
        )
    if meta_build_id and attempt_build_id and meta_build_id != attempt_build_id:
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "Launched sandbox build id does not match job expected build id.",
            domain="platform_sync",
        )

    expected_template = attempt_template or meta_template or settings_template
    expected_build_id = attempt_build_id or meta_build_id or settings_build_id
    if not expected_build_id and ":" in expected_template:
        expected_build_id = expected_template.rsplit(":", 1)[1].strip()
    if not expected_template and not expected_build_id:
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "No expected sandbox template is recorded for this certification job.",
            domain="platform_sync",
        )

    alk_section = certificate.get("alk")
    if not isinstance(alk_section, Mapping):
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "Certification report is missing template metadata in 'alk'.",
            domain="platform_sync",
        )

    alk_build_id = str(
        alk_section.get("build_id") or alk_section.get("template_build_id") or ""
    ).strip()
    top_build_id = str(certificate.get("template_build_id") or "").strip()
    if alk_build_id and top_build_id and alk_build_id != top_build_id:
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "Certification report contains conflicting template build ids.",
            domain="platform_sync",
        )
    reported_build_id = alk_build_id or top_build_id

    alk_template = str(alk_section.get("template") or "").strip()
    top_template = str(certificate.get("template") or "").strip()
    if alk_template and top_template and alk_template != top_template:
        return _failure_envelope(
            CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
            "Certification report contains conflicting template identifiers.",
            domain="platform_sync",
        )
    reported_template = alk_template or top_template

    if expected_build_id:
        if not reported_build_id or reported_build_id != expected_build_id:
            return _failure_envelope(
                CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
                "Certification report template build id does not match expected sandbox template.",
                domain="platform_sync",
            )
    if expected_template:
        if reported_template:
            if reported_template != expected_template:
                return _failure_envelope(
                    CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
                    "Certification report template does not match expected sandbox template.",
                    domain="platform_sync",
                )
        elif not expected_build_id:
            return _failure_envelope(
                CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value,
                "Certification report is missing expected template identifier.",
                domain="platform_sync",
            )
    return None


def _resolve_owner_organization(
    locked_job: HostedHarnessJob,
    locked_version: EnvHubVersion,
) -> tuple[Any, Any, dict[str, Any] | None]:
    entry = locked_version.entry
    publisher = entry.publisher
    if (
        publisher.deleted
        or publisher.is_suspended
        or publisher.is_erased
        or publisher.kind == Publisher.Kind.USER
    ):
        return (
            None,
            None,
            _failure_envelope(
                CertificationErrorCode.PUBLISHER_INACTIVE.value,
                "Environment Hub certification requires an active organization publisher.",
                domain="platform_sync",
            ),
        )
    owner_organization = entry.owner_org or publisher.owner_org
    try:
        owner_organization = require_non_system_organization(owner_organization)
    except EnvHubPublishError:
        return (
            None,
            None,
            _failure_envelope(
                CertificationErrorCode.ORGANIZATION_REQUIRED.value,
                "Environment Hub certification refuses registering releases with organization=None.",
                domain="platform_sync",
            ),
        )
    if (
        entry.visibility == EnvHubVisibility.PRIVATE.value
        and publisher.owner_org_id is not None
        and entry.owner_org_id != publisher.owner_org_id
    ):
        return (
            None,
            None,
            _failure_envelope(
                CertificationErrorCode.PUBLISHER_INACTIVE.value,
                "Private entry owner organization does not match publisher organization.",
                domain="platform_sync",
            ),
        )
    if (
        locked_job.organization_id is not None
        and locked_job.organization_id != owner_organization.id
    ):
        return (
            None,
            None,
            _failure_envelope(
                CertificationErrorCode.RESULT_IDENTITY_MISMATCH.value,
                "Certification job organization does not match publisher organization.",
                domain="platform_sync",
            ),
        )
    return owner_organization, entry.owner_workspace, None


def _verify_release_manifest_from_bytes(
    release_dir: Path,
    *,
    manifest_filename: str,
    expected_schema: str,
    reported_digest: str,
    label: str,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    try:
        manifest = harness_releases._verified(release_dir, manifest_filename)
    except HostedHarnessError as exc:
        return (
            None,
            "",
            _failure_envelope(
                CertificationErrorCode.RELEASE_DIGEST_MISMATCH.value,
                f"Sealed {label} release failed byte verification: {exc.message}",
                domain="platform_sync",
            ),
        )
    if manifest.get("schema_version") != expected_schema:
        return (
            None,
            "",
            _failure_envelope(
                CertificationErrorCode.RESULT_SCHEMA_INVALID.value,
                f"Sealed {label} release has unexpected schema_version.",
                domain="platform_sync",
            ),
        )
    recomputed_digest = harness_releases._release_digest(manifest)
    if reported_digest and recomputed_digest != reported_digest:
        return (
            None,
            "",
            _failure_envelope(
                CertificationErrorCode.RELEASE_DIGEST_MISMATCH.value,
                f"Recomputed {label} digest does not match certification report.",
                domain="platform_sync",
            ),
        )
    return manifest, recomputed_digest, None


def _finalize_certified_version(
    locked_job: HostedHarnessJob,
    locked_version: EnvHubVersion,
    meta: Mapping[str, Any],
    certificate: Mapping[str, Any],
    output: Path | None,
    now: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Re-verify every sandbox artifact from bytes, register releases to the owner, and finalize."""
    if not private_publish_enabled():
        return None, _failure_envelope(
            CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value,
            "Environment Hub private publishing is disabled.",
            domain="platform_sync",
        )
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

    checks = certificate.get("checks")
    if isinstance(checks, list):
        for check_entry in checks:
            if (
                isinstance(check_entry, Mapping)
                and str(check_entry.get("status") or "").strip().lower()
                in _DISALLOWED_CERTIFIED_CHECK_STATUSES
            ):
                return None, _failure_envelope(
                    CertificationErrorCode.EXIT_STATUS_MISMATCH.value,
                    "Certification report claims certified status despite a failing or unmeasured check.",
                    domain="platform_sync",
                )

    identity_failure = _validate_version_identity(meta, locked_version, certificate)
    if identity_failure is not None:
        return None, identity_failure

    latest_attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=locked_job.id)
        .order_by("-attempt_number")
        .first()
    )
    template_failure = _validate_template_identity(meta, latest_attempt, certificate)
    if template_failure is not None:
        return None, template_failure

    owner_organization, owner_workspace, owner_failure = _resolve_owner_organization(
        locked_job, locked_version
    )
    if owner_failure is not None:
        return None, owner_failure

    releases = certificate.get("releases")
    if not isinstance(releases, Mapping):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result is missing release digests.",
            domain="platform_sync",
        )
    reported_env_digest = str(releases.get("environment") or "").strip()
    reported_suite_digest = str(releases.get("suite") or "").strip()
    reported_public_suite_digest = str(releases.get("public_suite") or "").strip()
    if not _SHA256_RE.fullmatch(reported_env_digest) or not _SHA256_RE.fullmatch(
        reported_suite_digest
    ):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result must include valid sha256 environment and suite digests.",
            domain="platform_sync",
        )
    if reported_public_suite_digest and not _SHA256_RE.fullmatch(
        reported_public_suite_digest
    ):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification result public_suite digest is not a valid sha256 digest.",
            domain="platform_sync",
        )

    if output is None:
        return None, _failure_envelope(
            CertificationErrorCode.RELEASE_ARTIFACTS_MISSING.value,
            "Certification output directory is missing sealed releases.",
            domain="platform_sync",
        )
    output_dir = Path(output)
    if output_dir.is_symlink():
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            "Certification output directory cannot be a symlink.",
            domain="platform_sync",
        )

    with tempfile.TemporaryDirectory(prefix="env-hub-verify-") as scratch:
        scratch_root = Path(scratch)
        env_dir, env_loc_failure = _materialize_release_dir(
            output_dir,
            scratch_root,
            label="environment",
            dir_names=_ENV_DIR_NAMES,
            archive_names=_ENV_ARCHIVE_NAMES,
            required=True,
        )
        if env_loc_failure is not None or env_dir is None:
            return None, env_loc_failure

        suite_dir, suite_loc_failure = _materialize_release_dir(
            output_dir,
            scratch_root,
            label="suite",
            dir_names=_SUITE_DIR_NAMES,
            archive_names=_SUITE_ARCHIVE_NAMES,
            required=True,
        )
        if suite_loc_failure is not None or suite_dir is None:
            return None, suite_loc_failure

        public_suite_dir, public_loc_failure = _materialize_release_dir(
            output_dir,
            scratch_root,
            label="public_suite",
            dir_names=_PUBLIC_SUITE_DIR_NAMES,
            archive_names=_PUBLIC_SUITE_ARCHIVE_NAMES,
            required=bool(reported_public_suite_digest),
        )
        if public_loc_failure is not None:
            return None, public_loc_failure

        env_manifest, recomputed_env_digest, env_verify_failure = (
            _verify_release_manifest_from_bytes(
                env_dir,
                manifest_filename="release.json",
                expected_schema=harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
                reported_digest=reported_env_digest,
                label="environment",
            )
        )
        if env_verify_failure is not None or env_manifest is None:
            return None, env_verify_failure

        suite_manifest, recomputed_suite_digest, suite_verify_failure = (
            _verify_release_manifest_from_bytes(
                suite_dir,
                manifest_filename="suite.json",
                expected_schema=harness_releases.SUITE_RELEASE_SCHEMA,
                reported_digest=reported_suite_digest,
                label="suite",
            )
        )
        if suite_verify_failure is not None or suite_manifest is None:
            return None, suite_verify_failure

        public_suite_manifest: dict[str, Any] | None = None
        recomputed_public_suite_digest = ""
        if public_suite_dir is not None:
            (
                public_suite_manifest,
                recomputed_public_suite_digest,
                public_verify_failure,
            ) = _verify_release_manifest_from_bytes(
                public_suite_dir,
                manifest_filename="suite.json",
                expected_schema=harness_releases.SUITE_RELEASE_SCHEMA,
                reported_digest=reported_public_suite_digest,
                label="public_suite",
            )
            if public_verify_failure is not None or public_suite_manifest is None:
                return None, public_verify_failure
            if public_suite_manifest.get("parent") is not None:
                return None, _failure_envelope(
                    CertificationErrorCode.RELEASE_LINEAGE_INVALID.value,
                    "Public suite must not declare parent; use derived_from instead.",
                    domain="platform_sync",
                )
            if (
                _extract_derived_from_digest(public_suite_manifest)
                != recomputed_suite_digest
            ):
                return None, _failure_envelope(
                    CertificationErrorCode.RELEASE_LINEAGE_INVALID.value,
                    "Public suite derived_from must equal the full suite digest.",
                    domain="platform_sync",
                )

        manifests_to_check: list[tuple[str, Mapping[str, Any]]] = [
            ("environment", env_manifest),
            ("suite", suite_manifest),
        ]
        if public_suite_manifest is not None:
            manifests_to_check.append(("public suite", public_suite_manifest))
        for release_label, release_manifest in manifests_to_check:
            if release_manifest.get("source") != ENV_PACKAGE_SOURCE:
                return None, _failure_envelope(
                    CertificationErrorCode.RELEASE_SOURCE_INVALID.value,
                    (
                        f"Environment Hub refuses {release_label} release with source "
                        f"{release_manifest.get('source')!r}; expected {ENV_PACKAGE_SOURCE!r}."
                    ),
                    domain="platform_sync",
                )

        for candidate_digest in (
            locked_version.package_digest,
            recomputed_env_digest,
            recomputed_suite_digest,
            recomputed_public_suite_digest,
        ):
            if candidate_digest and blocklist.is_blocked(digest=candidate_digest):
                return None, _failure_envelope(
                    CertificationErrorCode.RELEASE_BLOCKED.value,
                    "Sealed release digest is blocked.",
                    domain="platform_sync",
                )

        held_out_task_ids = _suite_held_out_task_ids(suite_dir, suite_manifest)
        validated_preview, preview_failure = _load_and_validate_preview(
            output_dir, certificate, held_out_task_ids
        )
        if preview_failure is not None or validated_preview is None:
            return None, preview_failure

        # Validate both suites before writing any release row or archive.
        try:
            harness_releases._checked_suite(
                suite_dir,
                recomputed_env_digest,
                allow_env_package_proof=True,
            )
            if public_suite_dir is not None:
                harness_releases._checked_suite(
                    public_suite_dir,
                    recomputed_env_digest,
                    allow_env_package_proof=True,
                )
        except HostedHarnessError as exc:
            return None, _failure_envelope(
                exc.code, exc.message, domain="platform_sync"
            )

        try:
            with transaction.atomic():
                environment_release, suite_release = harness_releases.register_release(
                    env_dir,
                    suite_dir,
                    organization=owner_organization,
                    workspace=owner_workspace,
                    allow_env_package_proof=True,
                )
                public_suite_release = None
                if public_suite_dir is not None:
                    _, public_suite_release = harness_releases.register_release(
                        env_dir,
                        public_suite_dir,
                        organization=owner_organization,
                        workspace=owner_workspace,
                        allow_env_package_proof=True,
                    )

                locked_version.certification_status = (
                    EnvHubCertification.CERTIFIED.value
                )
                locked_version.certified_at = now
                locked_version.environment_release = environment_release
                locked_version.suite_release = suite_release
                locked_version.public_suite_release = public_suite_release
                locked_version.environment_digest = recomputed_env_digest
                locked_version.suite_digest = recomputed_suite_digest
                locked_version.preview = validated_preview
                locked_version.certification_report = _merged_report(
                    locked_version.certification_report,
                    certificate,
                    outcome=CertificationOutcome.CERTIFIED,
                    exit_code=CertifierExitCode.CERTIFIED.value,
                    job_id=locked_job.id,
                )
                update_fields = [
                    "certification_status",
                    "certified_at",
                    "environment_release",
                    "suite_release",
                    "public_suite_release",
                    "environment_digest",
                    "suite_digest",
                    "preview",
                    "certification_report",
                    "updated_at",
                ]
                world_runtime = env_manifest.get("world_runtime")
                if (
                    isinstance(world_runtime, str)
                    and 0 < len(world_runtime.strip()) <= 48
                    and locked_version.runtime_kind != world_runtime.strip()
                ):
                    locked_version.runtime_kind = world_runtime.strip()
                    update_fields.append("runtime_kind")
                locked_version.save(update_fields=update_fields)

                entry = locked_version.entry
                publisher = entry.publisher
                should_auto_publish = (
                    entry.visibility == EnvHubVisibility.PRIVATE.value
                    or publisher.tier
                    in (Publisher.Tier.OFFICIAL, Publisher.Tier.VERIFIED)
                )
                if should_auto_publish:
                    publish_version(locked_version, published_at=now)
        except HostedHarnessError as exc:
            locked_version.refresh_from_db()
            return None, _failure_envelope(
                exc.code, exc.message, domain="platform_sync"
            )
        except EnvHubPublishError as exc:
            locked_version.refresh_from_db()
            return None, _failure_envelope(
                exc.code.value, exc.message, domain="platform_sync"
            )

    job_result: dict[str, Any] = {
        "schema_version": ENV_HUB_JOB_RESULT_SCHEMA,
        "version_id": str(locked_version.id),
        "exit_code": CertifierExitCode.CERTIFIED.value,
        "outcome": CertificationOutcome.CERTIFIED.value,
        "environment_digest": recomputed_env_digest,
        "suite_digest": recomputed_suite_digest,
        "environment_release_id": str(environment_release.id),
        "suite_release_id": str(suite_release.id),
    }
    if public_suite_release is not None:
        job_result["public_suite_digest"] = recomputed_public_suite_digest
        job_result["public_suite_release_id"] = str(public_suite_release.id)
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
        entry_id = meta.get("entry_id")
        if not entry_id and version_id:
            entry_id = (
                EnvHubVersion.no_workspace_objects.filter(id=version_id, deleted=False)
                .values_list("entry_id", flat=True)
                .first()
            )
        if entry_id:
            EnvHubEntry.no_workspace_objects.select_for_update(of=("self",)).filter(
                id=entry_id, deleted=False
            ).first()
        locked_version = (
            EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
            .select_related(
                "entry",
                "entry__publisher",
                "entry__owner_org",
                "entry__owner_workspace",
            )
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
                    meta,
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


def _delete_unverified_sandbox(
    gateway: Any,
    gateway_mod: Any,
    job_id: Any,
    provider_ref: str | None,
    event_name: str,
) -> None:
    if not provider_ref:
        return
    try:
        gateway_mod.delete_provider_sandbox_confirm_gone(
            gateway.client, str(provider_ref)
        )
    except Exception:
        logger.exception(
            event_name,
            job_id=str(job_id),
            provider_ref=str(provider_ref),
        )


def _activate_env_hub_slot(
    gateway_mod: Any,
    job: HostedHarnessJob,
    *,
    slot_id: str | None,
    provider_ref: str,
    ttl_seconds: int,
) -> bool:
    return bool(
        gateway_mod.activate_slot(
            slot_id,
            provider_ref=provider_ref,
            ttl_seconds=ttl_seconds,
            kind=gateway_mod.SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job.id),
            organization_id=job.organization_id,
            is_fix_check_run=False,
        )
    )


def _settle_unregistered_sandbox_slot(
    gateway_mod: Any,
    job: HostedHarnessJob,
    *,
    slot_id: str | None,
    slot_state: dict[str, Any],
    provider_ref: str,
    ttl_seconds: int,
    gone: bool,
    release_reason: str,
) -> None:
    slot_state["transitioning"] = True
    try:
        if gone:
            slot_state["live_sandbox_unconfirmed"] = False
            gateway_mod.release_slot(slot_id, reason=release_reason)
        else:
            _activate_env_hub_slot(
                gateway_mod,
                job,
                slot_id=slot_id,
                provider_ref=provider_ref,
                ttl_seconds=ttl_seconds,
            )
            slot_state["live_sandbox_unconfirmed"] = False
        slot_state["handled"] = True
    finally:
        slot_state["transitioning"] = False


def _create_and_register_env_hub_sandbox(
    gateway: Any,
    gateway_mod: Any,
    job: HostedHarnessJob,
    *,
    endpoint_base_url: str,
    cycle: int,
    selected_snapshot: str,
    registered_snapshot_digest: str,
    pending_attempt_id: uuid.UUID,
    launch_spec: Any,
    ttl_seconds: int,
    slot_id: str | None,
    supports_capacity_deferral: bool,
    slot_state: dict[str, Any],
    effective_abort: threading.Event,
    cancel_event: threading.Event | None,
) -> tuple[Any, Any, HostedHarnessAttempt | None, bool]:
    gateway_mod._raise_if_cancelled(cancel_event)
    if not slot_id:
        try:
            slot_id = gateway._acquire_slot_inline_for_launch(
                job, supports_capacity_deferral=supports_capacity_deferral
            )
        except gateway_mod.NothingToLaunch as settled:
            if settled.attempt is None:
                raise
            return None, None, settled.attempt, False
        slot_state["slot_id"] = slot_id
        slot_state["handled"] = False
    if effective_abort.is_set() or not gateway_mod.refresh_acquiring_lease(
        slot_id, ttl_seconds=gateway_mod.ACQUIRING_LEASE_SECONDS
    ):
        slot_state["handled"] = True
        gateway._raise_for_aborted_launch(
            job.id, supports_capacity_deferral=supports_capacity_deferral
        )
    live_job = (
        HostedHarnessJob._base_manager.filter(id=job.id)
        .values("deleted", "cancel_requested_at", "state")
        .first()
    )
    if (
        live_job is None
        or live_job["deleted"]
        or live_job["cancel_requested_at"] is not None
        or live_job["state"] in gateway_mod._ENDED_JOB_STATES
        or live_job["state"] == HostedHarnessJob.State.CLEANING_UP
    ):
        raise gateway_mod.LaunchStopped()

    def _abort_if_slot_lost(unverified_ref: str | None) -> None:
        if gateway._owns_launch_slot(slot_id, effective_abort):
            return
        _delete_unverified_sandbox(
            gateway,
            gateway_mod,
            job.id,
            unverified_ref,
            "env_hub_aborted_unverified_sandbox_cleanup_failed",
        )
        slot_state["handled"] = True
        gateway._raise_for_aborted_launch(
            job.id, supports_capacity_deferral=supports_capacity_deferral
        )

    def _activate_unverified_or_abort(unverified_ref: str) -> None:
        slot_state["live_sandbox_unconfirmed"] = True
        activated = _activate_env_hub_slot(
            gateway_mod,
            job,
            slot_id=slot_id,
            provider_ref=unverified_ref,
            ttl_seconds=ttl_seconds,
        )
        slot_state["live_sandbox_unconfirmed"] = False
        if not activated:
            _delete_unverified_sandbox(
                gateway,
                gateway_mod,
                job.id,
                unverified_ref,
                "env_hub_superseded_unverified_sandbox_cleanup_failed",
            )
            slot_state["handled"] = True
            gateway._raise_for_aborted_launch(
                job.id, supports_capacity_deferral=supports_capacity_deferral
            )

    sandbox = None
    inline_rate_limit_retries = 0 if supports_capacity_deferral else 3
    while True:
        try:
            gateway_mod._raise_if_cancelled(cancel_event)
            sandbox = gateway.client.create(
                launch_spec, timeout=gateway.client.create_timeout_seconds
            )
            slot_state["live_sandbox_unconfirmed"] = True
            break
        except gateway_mod._LaunchCancelled:
            raise
        except gateway_mod.SandboxCapacityError as exc:
            _abort_if_slot_lost(exc.unverified_sandbox_id)
            retry_after = float(exc.retry_after_seconds or 5.0)
            slot_state["transitioning"] = True
            try:
                if exc.unverified_sandbox_id:
                    prior_enqueued_at, prior_alerted_at = (
                        gateway_mod.get_slot_wait_metadata(slot_id)
                    )
                    _activate_unverified_or_abort(exc.unverified_sandbox_id)
                    gateway_mod.defer_slot_for_rate_limit(
                        None,
                        job=job,
                        retry_after_seconds=retry_after,
                        preserve_enqueued_at=prior_enqueued_at,
                        preserve_max_wait_alerted_at=prior_alerted_at,
                    )
                    slot_id = None
                    slot_state["slot_id"] = None
                else:
                    gateway_mod.defer_slot_for_rate_limit(
                        slot_id, job=job, retry_after_seconds=retry_after
                    )
                slot_state["handled"] = True
            finally:
                slot_state["transitioning"] = False
            if not supports_capacity_deferral and inline_rate_limit_retries > 0:
                if effective_abort.is_set():
                    gateway._raise_for_aborted_launch(
                        job.id, supports_capacity_deferral=False
                    )
                inline_rate_limit_retries -= 1
                floor = max(5.0, min(15.0, retry_after))
                time.sleep(random.uniform(floor * 0.5, floor))
                try:
                    slot_id = gateway._acquire_slot_inline_for_launch(
                        job, supports_capacity_deferral=False
                    )
                except gateway_mod.NothingToLaunch as settled:
                    if settled.attempt is None:
                        raise
                    return None, None, settled.attempt, False
                slot_state["slot_id"] = slot_id
                slot_state["handled"] = False
                gateway_mod.refresh_acquiring_lease(
                    slot_id,
                    ttl_seconds=gateway_mod.ACQUIRING_LEASE_SECONDS,
                )
                continue
            raise gateway_mod.SandboxCapacityDeferred(
                str(exc), retry_after_seconds=retry_after
            ) from exc
        except Exception as exc:
            logger.exception("env_hub_sandbox_create_failed", job_id=str(job.id))
            unverified_id = getattr(exc, "unverified_sandbox_id", None)
            _abort_if_slot_lost(unverified_id)
            slot_state["transitioning"] = True
            try:
                if unverified_id:
                    _activate_unverified_or_abort(unverified_id)
                else:
                    gateway_mod.release_slot(slot_id, reason="create_failed")
                slot_state["handled"] = True
            finally:
                slot_state["transitioning"] = False
            try:
                failed_capability = gateway_mod.register_attempt(
                    job.id,
                    endpoint_base_url=endpoint_base_url,
                    provider_ref=unverified_id,
                    snapshot_name=selected_snapshot,
                    snapshot_digest=registered_snapshot_digest,
                    resume_launched=True,
                    attempt_id=pending_attempt_id,
                )
            except gateway_mod.NothingToLaunch as settled:
                if settled.attempt is None:
                    raise
                return None, None, settled.attempt, True
            failed_attempt = gateway._record_launch_failure(
                failed_capability.attempt,
                exc,
                sandbox=None,
                unverified_sandbox_id=unverified_id,
            )
            return None, None, failed_attempt, True

    if cancel_event is not None and cancel_event.is_set():
        gone = False
        try:
            gone = gateway.client.delete(sandbox, timeout=120, wait=True) is not False
        except gateway_mod.SandboxNotFoundError:
            gone = True
        except Exception:  # noqa: BLE001
            logger.warning(
                "env_hub_cancelled_launch_sandbox_delete_failed",
                job_id=str(job.id),
                provider_ref=str(sandbox.id),
                exc_info=True,
            )
        _settle_unregistered_sandbox_slot(
            gateway_mod,
            job,
            slot_id=slot_id,
            slot_state=slot_state,
            provider_ref=str(sandbox.id),
            ttl_seconds=ttl_seconds,
            gone=gone,
            release_reason="launch_cancelled",
        )
        raise gateway_mod._LaunchCancelled()

    if effective_abort.is_set():
        gone = False
        try:
            gone = gateway_mod.delete_provider_sandbox_confirm_gone(
                gateway.client, str(sandbox.id)
            )
        except Exception:
            logger.exception(
                "env_hub_aborted_launch_sandbox_cleanup_failed",
                job_id=str(job.id),
                provider_ref=str(sandbox.id),
            )
        _settle_unregistered_sandbox_slot(
            gateway_mod,
            job,
            slot_id=slot_id,
            slot_state=slot_state,
            provider_ref=str(sandbox.id),
            ttl_seconds=ttl_seconds,
            gone=gone,
            release_reason="launch_aborted",
        )
        gateway._raise_for_aborted_launch(
            job.id, supports_capacity_deferral=supports_capacity_deferral
        )

    slot_state["transitioning"] = True
    try:
        try:
            activated = _activate_env_hub_slot(
                gateway_mod,
                job,
                slot_id=slot_id,
                provider_ref=str(sandbox.id),
                ttl_seconds=ttl_seconds,
            )
        except Exception:
            gone = False
            try:
                gone = gateway_mod.delete_provider_sandbox_confirm_gone(
                    gateway.client, str(sandbox.id)
                )
            except Exception:
                logger.exception(
                    "env_hub_activate_slot_sandbox_cleanup_failed",
                    job_id=str(job.id),
                    provider_ref=str(sandbox.id),
                )
            if gone:
                slot_state["live_sandbox_unconfirmed"] = False
                try:
                    gateway_mod.release_slot(
                        slot_id,
                        reason="activate_slot_failed",
                        allow_active=False,
                    )
                except Exception:
                    logger.exception(
                        "env_hub_activate_slot_release_failed",
                        job_id=str(job.id),
                        slot_id=slot_id,
                    )
            slot_state["handled"] = True
            raise
        slot_state["live_sandbox_unconfirmed"] = False
        slot_state["handled"] = True
    finally:
        slot_state["transitioning"] = False

    if not activated:
        _delete_unverified_sandbox(
            gateway,
            gateway_mod,
            job.id,
            str(sandbox.id),
            "env_hub_superseded_sandbox_cleanup_failed",
        )
        gateway._raise_for_aborted_launch(
            job.id, supports_capacity_deferral=supports_capacity_deferral
        )

    if effective_abort.is_set():
        try:
            if gateway_mod.delete_provider_sandbox_confirm_gone(
                gateway.client, str(sandbox.id)
            ):
                gateway_mod.release_slot_by_provider_ref(
                    str(sandbox.id), reason="launch_aborted"
                )
        except Exception:
            logger.exception(
                "env_hub_post_activate_aborted_cleanup_failed",
                job_id=str(job.id),
                provider_ref=str(sandbox.id),
            )
        gateway._raise_for_aborted_launch(
            job.id, supports_capacity_deferral=supports_capacity_deferral
        )

    try:
        live_capability = gateway_mod.register_attempt(
            job.id,
            endpoint_base_url=endpoint_base_url,
            provider_ref=str(sandbox.id),
            snapshot_name=selected_snapshot,
            snapshot_digest=registered_snapshot_digest,
            resume_launched=True,
            attempt_id=pending_attempt_id,
            initial_state=HostedHarnessAttempt.State.PROVISIONING,
            expected_cycle=cycle,
        )
    except gateway_mod.LaunchStopped:
        refreshed = HostedHarnessJob._base_manager.filter(id=job.id).first()
        if (
            refreshed is not None
            and not refreshed.deleted
            and refreshed.state not in gateway_mod._ENDED_JOB_STATES
        ):
            from simulate.services.hosted_harness import _register_attempt

            stopped_cap = _register_attempt(
                job.id,
                endpoint_base_url=endpoint_base_url,
                provider_ref=str(sandbox.id),
                snapshot_name=selected_snapshot,
                snapshot_digest=registered_snapshot_digest,
                attempt_id=pending_attempt_id,
            )
            stopped_attempt = gateway._end_stopped_launch(
                stopped_cap.attempt,
                sandbox,
                ephemeral_key_id=None,
            )
            return None, None, stopped_attempt, True
        deleted = gateway._delete_stopped_sandbox_ref(pending_attempt_id, sandbox)
        if not deleted:
            deleted = gateway._delete_stopped_sandbox_ref(pending_attempt_id, sandbox)
        if deleted:
            gateway_mod.release_slot_by_provider_ref(
                str(sandbox.id), reason="canceled"
            )
        else:
            ref = str(sandbox.id)
            try:
                gateway_mod.stop_detached_sandbox(pending_attempt_id, ref)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "env_hub_stopped_launch_cleanup_failed",
                    job_id=str(job.id),
                    provider_ref=ref,
                )
        raise
    except gateway_mod.NothingToLaunch as settled:
        try:
            if gateway.client.delete(sandbox, timeout=120, wait=True):
                gateway_mod.release_slot_by_provider_ref(
                    str(sandbox.id), reason="superseded"
                )
        except gateway_mod.SandboxNotFoundError:
            gateway_mod.release_slot_by_provider_ref(
                str(sandbox.id), reason="superseded"
            )
        except Exception:
            logger.exception(
                "env_hub_unneeded_sandbox_cleanup_failed",
                job_id=str(job.id),
                provider_ref=str(sandbox.id),
            )
        if settled.attempt is None:
            raise
        return None, None, settled.attempt, True

    return live_capability, sandbox, None, True


def launch_env_hub_job(
    gateway: Any,
    job: HostedHarnessJob,
    *,
    endpoint_base_url: str,
    cycle: int,
    source_archive: bytes,
    slot_id: str | None = None,
    supports_capacity_deferral: bool = False,
    slot_state: dict[str, Any] | None = None,
    abort_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[HostedHarnessAttempt, bool]:
    """Launch an Environment Hub certification job in an isolated, secret-free sandbox."""
    from simulate.services import hosted_harness_gateway as gateway_mod
    from simulate.services.harness_capacity import configured_capacity
    from simulate.services.harness_usage import record_sandbox_runtime

    if slot_state is None:
        slot_state = {
            "slot_id": slot_id,
            "handled": False,
            "transitioning": False,
            "live_sandbox_unconfirmed": False,
        }
    else:
        slot_state.setdefault("slot_id", slot_id)
        slot_state.setdefault("handled", False)
        slot_state.setdefault("transitioning", False)
        slot_state.setdefault("live_sandbox_unconfirmed", False)
    effective_abort = abort_event if abort_event is not None else threading.Event()

    env_hub_job = env_hub_launch_for(job)
    if env_hub_job is None:
        raise HostedHarnessError(
            CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value,
            "Environment Hub private publishing is disabled.",
            status_code=404,
        )

    payload = dict(job.payload)
    try:
        capacity = configured_capacity(gateway_mod.scope_dispatch_to_rerun(payload))
    except ValueError as exc:
        raise HostedHarnessError(
            "sandbox_capacity_unavailable",
            str(exc),
            status_code=503,
        ) from exc

    selected_snapshot = capacity.snapshot_name or gateway.client.runtime_name
    registered_snapshot_digest = (
        capacity.snapshot_digest or gateway.client.runtime_digest
    )
    if gateway.client.name != "daytona" and (
        (
            capacity.snapshot_name
            and capacity.snapshot_name != gateway.client.runtime_name
        )
        or (
            capacity.snapshot_digest
            and capacity.snapshot_digest != gateway.client.runtime_digest
        )
    ):
        raise HostedHarnessError(
            "sandbox_capacity_unavailable",
            "configured resource profile does not match the selected sandbox runtime",
            status_code=503,
        )

    allowed_domains = gateway_mod._validate_resolved_egress_domains(
        gateway_mod._normalize_egress_domains(
            env_hub_egress_domains(job, endpoint_base_url=endpoint_base_url)
        ),
        max_domains=gateway.client.max_egress_domains,
    )
    prepared_dispatch = gateway_mod.prepare_dispatch_payload(
        payload,
        {},
        simulator_secrets={},
        browser_provider_secrets={},
        job=job,
    )
    dispatch_payload = gateway_mod.scope_dispatch_to_rerun(prepared_dispatch)

    try:
        prepared_job, admitted_parallelism, stale_ids = (
            gateway_mod.prepare_launch_before_sandbox(
                job.id,
                snapshot_digest=registered_snapshot_digest,
                expected_cycle=cycle,
            )
        )
    except gateway_mod.NothingToLaunch as settled:
        if settled.attempt is None:
            raise
        gateway._recover_follow_up(settled.attempt, endpoint_base_url)
        return settled.attempt, False

    job = prepared_job
    gateway._delete_superseded_attempts_by_ids(stale_ids)

    dispatch_payload = gateway_mod.scope_dispatch_to_registered(dispatch_payload, job)
    pending_attempt_id = uuid.uuid4()
    if features := gateway_mod.alk_features(job):
        dispatch_payload["metadata"] = {
            **dispatch_payload["metadata"],
            "alk_features": features,
        }
    dispatch_runtime = dict(dispatch_payload["runtime"])
    dispatch_runtime["parallelism"] = admitted_parallelism
    dispatch_runtime["cpu_units"] = capacity.cpu_units
    dispatch_runtime["memory_mb"] = capacity.memory_mb
    if "disk_gb" in dispatch_runtime:
        dispatch_runtime["disk_gb"] = capacity.disk_gb
    dispatch_payload["runtime"] = dispatch_runtime
    dispatch_payload["security"] = {
        **dict(dispatch_payload.get("security") or {}),
        "allowed_egress_domains": sorted(allowed_domains),
    }
    dispatch_payload = gateway_mod._with_egress_allowed_hosts(
        dispatch_payload,
        allowed_domains,
    )

    ttl_seconds = env_hub_certify_ttl_seconds()
    launch_spec = gateway_mod.SandboxLaunchSpec(
        cpu_units=capacity.cpu_units,
        memory_mb=capacity.memory_mb,
        disk_gb=capacity.disk_gb,
        ttl_seconds=ttl_seconds,
        os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
        labels={
            "futureagi.job": str(job.id),
            "futureagi.attempt": str(pending_attempt_id),
        },
        allowed_domains=tuple(sorted(allowed_domains)),
        allowed_cidrs=(),
        unrestricted_egress=False,
        runtime_name=selected_snapshot,
        bounded_lease=True,
    )

    capability, sandbox, early_attempt, early_handled = (
        _create_and_register_env_hub_sandbox(
            gateway,
            gateway_mod,
            job,
            endpoint_base_url=endpoint_base_url,
            cycle=cycle,
            selected_snapshot=selected_snapshot,
            registered_snapshot_digest=registered_snapshot_digest,
            pending_attempt_id=pending_attempt_id,
            launch_spec=launch_spec,
            ttl_seconds=ttl_seconds,
            slot_id=slot_id,
            supports_capacity_deferral=supports_capacity_deferral,
            slot_state=slot_state,
            effective_abort=effective_abort,
            cancel_event=cancel_event,
        )
    )
    if early_attempt is not None:
        return early_attempt, early_handled

    attempt = capability.attempt
    gateway_mod.cache_attempt_redaction_values(
        attempt.id, gateway_mod.redaction_values({}, {}, {})
    )

    try:
        record_sandbox_runtime(
            attempt,
            started=True,
            vcpus=capacity.cpu_units,
            ram_gib=Decimal(capacity.memory_mb) / Decimal(1024),
            ttl_seconds=ttl_seconds,
        )
        sandbox.fs.upload_file(source_archive, "/work/source.tar.gz")
        sandbox.fs.upload_file(
            json.dumps(
                dispatch_payload, sort_keys=True, separators=(",", ":")
            ).encode(),
            "/work/job.json",
        )
        for path, body in env_hub_job.uploads:
            sandbox.fs.upload_file(body, path)
        sandbox.fs.upload_file(b"{}", "/run/futureagi/secrets.json")
        sandbox.fs.upload_file(b"{}", gateway_mod._SIMULATOR_SECRETS_PATH)

        rearm_ttl = (
            gateway_mod.effective_e2b_lease_ttl(ttl_seconds)
            if getattr(gateway.client, "name", None) == "e2b"
            else ttl_seconds
        )
        gateway.client.renew_ttl(sandbox, rearm_ttl)
        gateway_mod.renew_slot_lease(str(sandbox.id), ttl_seconds)
        activated_capability = gateway_mod.activate_attempt_capability(capability)
        sandbox.fs.upload_file(
            json.dumps(
                activated_capability.document, sort_keys=True, separators=(",", ":")
            ).encode(),
            "/run/futureagi/capabilities.json",
        )
        overlay = gateway_mod._alk_source_overlay()
        if overlay is not None:
            sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")

        prepare_parts: list[str] = []
        if overlay is not None:
            prepare_parts.append(
                "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
                "rm /work/alk-src.tar.gz"
            )
        if env_hub_job.prepare_command:
            prepare_parts.append(env_hub_job.prepare_command)
        prepare_parts.append(
            "tar -xzf /work/source.tar.gz -C /work && "
            "rm /work/source.tar.gz && "
            "chown -R svc-control:svc-control /work/source && "
            "chmod -R a-w /work/source && "
            "chmod 0600 /work/job.json /run/futureagi/secrets.json "
            f"/run/futureagi/capabilities.json {gateway_mod._SIMULATOR_SECRETS_PATH}"
        )
        prepared = sandbox.process.exec(" && ".join(prepare_parts), timeout=120)
        if prepared.exit_code:
            raise HostedHarnessError(
                "sandbox_upload_prepare_failed",
                str(prepared.result or "")[-500:],
                status_code=502,
                retryable=True,
            )

        sandbox.process.create_session(gateway_mod._ENTRYPOINT_SESSION)
        certify_env: dict[str, str] = {
            "PATH": gateway_mod._CHAT_RUNTIME_PATH,
            HANDLER_ISOLATION_ENV_NAME: HANDLER_ISOLATION_NAMESPACE,
            PROCESS_ISOLATION_ENV_NAME: PROCESS_ISOLATION_REQUIRED,
        }
        if overlay is not None:
            certify_env["PYTHONPATH"] = "/work/alk-src"
        step = gateway_mod.SandboxCommandStep(
            env_hub_job.command,
            harness=True,
            env=(
                (HANDLER_ISOLATION_ENV_NAME, HANDLER_ISOLATION_NAMESPACE),
                (PROCESS_ISOLATION_ENV_NAME, PROCESS_ISOLATION_REQUIRED),
            ),
        )
        request = gateway_mod.SandboxCommandRequest(
            command=step.command,
            env=certify_env,
            run_async=True,
            suppress_input_echo=True,
            steps=(step,),
            require_isolation=True,
            recovery_token=attempt.id,
        )
        sandbox.fs.upload_file(b"pending", gateway_mod._ENTRYPOINT_COMMAND_ID_FILE)
        gateway_mod._raise_if_cancelled(cancel_event)
        if not gateway_mod.claim_dispatch(
            attempt,
            expected_cycle=cycle,
            follow_up=None,
            endpoint_base_url=endpoint_base_url,
        ):
            attempt.refresh_from_db()
            return attempt, True
        try:
            command = sandbox.process.execute_session_command(
                gateway_mod._ENTRYPOINT_SESSION, request
            )
        except gateway_mod.SandboxIsolationUnavailable as exc:
            if HostedHarnessAttempt.no_workspace_objects.filter(
                pk=attempt.pk,
                state=HostedHarnessAttempt.State.RUNNING,
                cleanup_verified_at__isnull=True,
            ).update(
                state=HostedHarnessAttempt.State.PROVISIONING,
                updated_at=timezone.now(),
            ):
                attempt.state = HostedHarnessAttempt.State.PROVISIONING
            raise HostedHarnessError(
                SANDBOX_ISOLATION_UNAVAILABLE,
                "Sandbox isolation is unavailable on this runtime.",
                retryable=False,
            ) from exc
        except Exception as exc:
            if not gateway_mod._submission_rejected(exc):
                logger.warning(
                    "env_hub_dispatch_unacknowledged", attempt_id=str(attempt.id)
                )
                command = None
            elif HostedHarnessAttempt.no_workspace_objects.filter(
                pk=attempt.pk,
                state=HostedHarnessAttempt.State.RUNNING,
                cleanup_verified_at__isnull=True,
            ).update(
                state=HostedHarnessAttempt.State.PROVISIONING,
                updated_at=timezone.now(),
            ):
                attempt.state = HostedHarnessAttempt.State.PROVISIONING
                raise
            else:
                attempt.refresh_from_db()
                return attempt, True
        if command is not None:
            try:
                sandbox.fs.upload_file(
                    str(command.cmd_id).encode(),
                    gateway_mod._ENTRYPOINT_COMMAND_ID_FILE,
                )
                gateway_mod._store_entrypoint_command_id(attempt, str(command.cmd_id))
            except (
                gateway_mod.SandboxProviderError,
                OSError,
                gateway_mod.HTTPError,
                gateway_mod.TransportError,
            ):
                logger.warning(
                    "env_hub_dispatch_ack_not_saved", attempt_id=str(attempt.id)
                )
        if not gateway_mod._claim_stands_after_submission(attempt, hold=False):
            logger.warning(
                "env_hub_launch_attempt_replaced",
                job_id=str(job.id),
                attempt_id=str(attempt.id),
                state=str(attempt.state),
            )
            return attempt, True
        return attempt, True
    except gateway_mod.LaunchStopped:
        return (
            gateway._end_stopped_launch(attempt, sandbox, ephemeral_key_id=None),
            True,
        )
    except gateway_mod._LaunchCancelled:
        deleted = False
        if sandbox is not None:
            try:
                gateway.client.delete(sandbox, timeout=120, wait=True)
                deleted = True
            except gateway_mod.SandboxNotFoundError:
                deleted = True
            except Exception:  # noqa: BLE001
                logger.warning(
                    "env_hub_cancelled_launch_sandbox_delete_failed",
                    attempt_id=str(attempt.id),
                    exc_info=True,
                )
        if deleted:
            now = timezone.now()
            HostedHarnessAttempt.no_workspace_objects.filter(
                id=attempt.id, cleanup_verified_at__isnull=True
            ).update(cleanup_verified_at=now, updated_at=now)
            attempt.cleanup_verified_at = now
            if sandbox is not None:
                gateway_mod.release_slot_by_provider_ref(
                    str(sandbox.id), reason="launch_cancelled"
                )
        gateway_mod.forget_attempt_redaction_values(attempt.id)
        raise
    except Exception as exc:
        return gateway._record_launch_failure(attempt, exc, sandbox=sandbox), True


def finish_env_hub_job(
    gateway: Any,
    attempt: HostedHarnessAttempt,
    *,
    exit_code: int,
) -> HostedHarnessJob:
    """Settle an Environment Hub certification job from `/work/result`."""
    from simulate.services import hosted_harness_gateway as gateway_mod

    sandbox = gateway.client.get(
        str(attempt.provider_ref),
        request_timeout=gateway_mod._PROVIDER_POLL_TIMEOUT_SECONDS,
    )
    packed = sandbox.process.exec(
        f"mkdir -p {ENV_HUB_RESULT_DIR} && "
        f"tar -czf /tmp/env-hub-result.tar.gz -C {ENV_HUB_RESULT_DIR} . && "
        '{ test "$(stat -c %s /tmp/env-hub-result.tar.gz)" '
        f"-le {ENV_HUB_RESULT_MAX_BYTES} || (exit {gateway_mod._ADAPTATION_TOO_LARGE_EXIT}); }}",
        timeout=180,
    )
    if packed.exit_code and packed.exit_code != gateway_mod._ADAPTATION_TOO_LARGE_EXIT:
        raise HostedHarnessError(
            "env_hub_result_pack_failed",
            str(packed.result or "")[-500:],
            status_code=502,
            retryable=True,
        )
    with tempfile.TemporaryDirectory() as directory:
        output: Path | None = None
        if not packed.exit_code:
            body = gateway_mod._read_packed_archive(
                attempt,
                sandbox,
                "/tmp/env-hub-result.tar.gz",
                ENV_HUB_RESULT_MAX_BYTES,
            )
            if body is not None and gateway_mod._extract_adaptation(
                body, directory, max_bytes=ENV_HUB_RESULT_MAX_BYTES
            ):
                output = Path(directory)
        job = complete_env_hub_job(attempt.job, output, exit_code=exit_code)
    return gateway._end_adaptation(attempt, job)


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
    "finish_env_hub_job",
    "launch_env_hub_job",
    "private_publish_enabled",
    "reconcile_env_hub_job_failure",
    "start_certification_job",
]
