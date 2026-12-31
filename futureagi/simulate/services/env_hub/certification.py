"""E2B certification launch arm, egress policy, concurrency, and completion for Environment Hub."""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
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
    validate_withheld_summary,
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
from tfc.ee_loader import is_cloud_env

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
_DISALLOWED_CERTIFIED_CHECK_STATUSES = frozenset({"failed", "unmeasured", "error"})
_E2E_MANUAL_CERTIFY_OPEN_ENV_TYPES: tuple[str, ...] = ("local", "test")
_E2E_MANUAL_CERTIFY_CLOSED_ENV_TYPES: tuple[str, ...] = (
    "prod",
    "production",
    "staging",
)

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


def _e2e_manual_certify_enabled() -> bool:
    """Return whether E2E manual certification deferral is unlocked."""
    if getattr(settings, "ENV_HUB_E2E_MANUAL_CERTIFY", False) is not True:
        return False
    env_type = str(getattr(settings, "ENV_TYPE", "") or "").strip().lower()
    if env_type not in _E2E_MANUAL_CERTIFY_OPEN_ENV_TYPES:
        return False
    if (
        os.environ.get("ENV_TYPE", "").strip().lower()
        in _E2E_MANUAL_CERTIFY_CLOSED_ENV_TYPES
    ):
        return False
    return not is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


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
                update_fields=[
                    "certification_status",
                    "certification_job",
                    "updated_at",
                ]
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
            else str(getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") or "")
            .strip()
            .rstrip("/")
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


def _next_queued_version_id(publisher_id: Any) -> uuid.UUID | None:
    if isinstance(publisher_id, uuid.UUID):
        resolved_publisher_id = publisher_id
    elif isinstance(publisher_id, str) and publisher_id.strip():
        try:
            resolved_publisher_id = uuid.UUID(publisher_id.strip())
        except ValueError:
            return None
    else:
        return None
    return (
        EnvHubVersion.no_workspace_objects.filter(
            entry__publisher_id=resolved_publisher_id,
            certification_status=EnvHubCertification.PENDING.value,
            deleted=False,
            entry__deleted=False,
        )
        .exclude(object_key="")
        .order_by("created_at", "id")
        .values_list("id", flat=True)
        .first()
    )


def dispatch_certification_on_commit(
    version_id: Any = None,
    *,
    publisher_id: Any = None,
    endpoint_base_url: str | None = None,
) -> None:
    """Schedule ``start_certification_job`` after the current DB transaction commits."""
    target_version_id = version_id
    target_publisher_id = publisher_id
    callback_base_url = endpoint_base_url
    if target_version_id is None and target_publisher_id is None:
        return

    def _dispatch() -> None:
        if not private_publish_enabled():
            return
        if _e2e_manual_certify_enabled():
            logger.info(
                "env_hub_certification_auto_dispatch_deferred_e2e_manual",
                version_id=(
                    str(target_version_id) if target_version_id is not None else None
                ),
                publisher_id=(
                    str(target_publisher_id)
                    if target_publisher_id is not None
                    else None
                ),
            )
            return
        resolved_version_id = target_version_id
        if resolved_version_id is None and target_publisher_id is not None:
            resolved_version_id = _next_queued_version_id(target_publisher_id)
        if not resolved_version_id:
            return
        version = (
            EnvHubVersion.no_workspace_objects.select_related(
                "entry",
                "entry__publisher",
                "entry__owner_org",
                "entry__owner_workspace",
            )
            .filter(id=resolved_version_id, deleted=False, entry__deleted=False)
            .first()
        )
        if version is None:
            return
        try:
            start_certification_job(
                version,
                endpoint_base_url=callback_base_url,
            )
        except HostedHarnessError as exc:
            logger.warning(
                "env_hub_certification_auto_dispatch_skipped",
                version_id=str(resolved_version_id),
                code=exc.code,
                status_code=exc.status_code,
            )
        except Exception:  # noqa: BLE001 - isolate post-commit dispatch from caller
            logger.exception(
                "env_hub_certification_auto_dispatch_failed",
                version_id=str(resolved_version_id),
            )

    try:
        transaction.on_commit(_dispatch, robust=True)
    except TypeError:
        transaction.on_commit(_dispatch)


def _schedule_upstream_pin_reconcile_on_commit(version_id: Any) -> None:
    """Reconcile any CERTIFYING upstream pin on commit, isolated from sibling hooks."""

    def _reconcile() -> None:
        try:
            from simulate.services.env_hub.importers.materialize import (
                reconcile_certified_version_by_id,
            )

            reconcile_certified_version_by_id(version_id)
        except Exception:  # noqa: BLE001 - isolate post-commit reconcile from sibling hooks
            logger.exception(
                "env_hub_upstream_post_cert_reconcile_failed",
                version_id=str(version_id),
            )

    try:
        transaction.on_commit(_reconcile, robust=True)
    except TypeError:
        transaction.on_commit(_reconcile)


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
        version.entry.publisher_id if version is not None else meta.get("publisher_id")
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
    elif (
        isinstance(meta.get("base_object_key"), str) and meta["base_object_key"].strip()
    ):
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
    dir_matches: list[Path] = []
    archive_matches: list[Path] = []
    for candidate_name in dir_names:
        candidate = output_dir / candidate_name
        if candidate.is_symlink():
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release directory {candidate_name!r} cannot be a symlink.",
                domain="platform_sync",
            )
        if candidate.is_dir():
            dir_matches.append(candidate)
    for candidate_name in archive_names:
        candidate = output_dir / candidate_name
        if candidate.is_symlink():
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release archive {candidate_name!r} cannot be a symlink.",
                domain="platform_sync",
            )
        if candidate.is_file():
            archive_matches.append(candidate)

    if len(dir_matches) > 1 or len(archive_matches) > 1:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Ambiguous duplicate {label} release artifacts in certification output.",
            domain="platform_sync",
        )
    if not dir_matches and not archive_matches:
        if required:
            return None, _failure_envelope(
                CertificationErrorCode.RELEASE_ARTIFACTS_MISSING.value,
                f"Certification output is missing sealed {label} release bytes.",
                domain="platform_sync",
            )
        return None, None

    # ``alk env certify`` emits both the materialized release directory (e.g.
    # ``environment/``) and its tarball (e.g. ``environment_release.tar.gz``).
    # Prefer the single materialized directory when present; its digest is
    # independently verified against ``certificate["releases"]`` downstream.
    if dir_matches:
        kind, path = "dir", dir_matches[0]
    else:
        kind, path = "archive", archive_matches[0]
    if kind == "dir":
        if not path.resolve().is_relative_to(resolved_output):
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release directory {path.name!r} escapes certification output.",
                domain="platform_sync",
            )
        return path, None

    if path.is_symlink() or not path.resolve().is_relative_to(resolved_output):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Release archive {path.name!r} escapes certification output.",
            domain="platform_sync",
        )
    try:
        if path.stat().st_size > ENV_HUB_RESULT_MAX_BYTES:
            return None, _failure_envelope(
                CertificationErrorCode.RESULT_INVALID.value,
                f"Release archive {path.name!r} exceeds size limit.",
                domain="platform_sync",
            )
        body = path.read_bytes()
    except OSError as exc:
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Could not read release archive {path.name!r}: {exc}",
            domain="platform_sync",
        )

    from simulate.services import hosted_harness_gateway as gateway_mod

    target = scratch_root / label
    target.mkdir(parents=True, exist_ok=True)
    if not gateway_mod._extract_adaptation(
        body, str(target), max_bytes=ENV_HUB_RESULT_MAX_BYTES
    ):
        return None, _failure_envelope(
            CertificationErrorCode.RESULT_INVALID.value,
            f"Could not safely unpack release archive {path.name!r}.",
            domain="platform_sync",
        )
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


def _validate_certifier_preview_doc(
    raw_preview: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate an ALK certifier preview document (``tasks`` + optional ``withheld`` summary)."""
    if "withheld" in raw_preview:
        validate_withheld_summary(raw_preview["withheld"])
        stripped = {k: v for k, v in raw_preview.items() if k != "withheld"}
        return dict(validate_preview(stripped))
    return dict(validate_preview(raw_preview))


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
            file_preview = _validate_certifier_preview_doc(parsed)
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
            inline_preview = _validate_certifier_preview_doc(raw_inline)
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
    if (
        locked_version.package_digest
        and reported_digest != locked_version.package_digest
    ):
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
        retry_dispatch_version_id: Any = None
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
            if retryable:
                retry_dispatch_version_id = locked_version.id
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
        if locked_version is not None and locked_version.certification_status in (
            EnvHubCertification.CERTIFIED.value,
            EnvHubCertification.REJECTED.value,
        ):
            _schedule_upstream_pin_reconcile_on_commit(locked_version.id)
        publisher_id = (
            locked_version.entry.publisher_id
            if locked_version is not None
            else meta.get("publisher_id")
        )
        raw_callback_url = meta.get("callback_base_url")
        callback_url = raw_callback_url if isinstance(raw_callback_url, str) else None
        if retry_dispatch_version_id is not None:
            dispatch_certification_on_commit(
                retry_dispatch_version_id,
                endpoint_base_url=callback_url,
            )
        elif publisher_id is not None:
            dispatch_certification_on_commit(
                publisher_id=publisher_id,
                endpoint_base_url=callback_url,
            )
        return locked_job


def reconcile_env_hub_job_failure(job: HostedHarnessJob) -> None:
    """Update the linked ``EnvHubVersion`` when a certification job ends without a result.

    Caller holds the transaction and row lock on ``job`` (invoked from
    ``hosted_harness._settle_job``).
    """
    meta = env_hub_job_of(job)
    if meta is None:
        return
    raw_callback_url = meta.get("callback_base_url")
    resolved_callback_url = (
        raw_callback_url if isinstance(raw_callback_url, str) else None
    )
    version_id = meta.get("version_id")
    locked_version = (
        EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
        .select_related("entry")
        .filter(id=version_id, deleted=False)
        .first()
        if version_id
        else None
    )
    publisher_id = (
        locked_version.entry.publisher_id
        if locked_version is not None
        else meta.get("publisher_id")
    )
    if not _version_is_updatable_by_job(locked_version, job.id):
        if publisher_id is not None:
            dispatch_certification_on_commit(
                publisher_id=publisher_id,
                endpoint_base_url=resolved_callback_url,
            )
        return
    assert locked_version is not None

    raw_failure = job.failure if isinstance(job.failure, Mapping) else {}
    failure_code = str(raw_failure.get("code") or "")
    if failure_code == SANDBOX_ISOLATION_UNAVAILABLE:
        _outcome, _retry_count, retryable, _failure = _apply_unmeasured_retry(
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
        if retryable:
            dispatch_certification_on_commit(
                locked_version.id,
                endpoint_base_url=resolved_callback_url,
            )
        elif publisher_id is not None:
            dispatch_certification_on_commit(
                publisher_id=publisher_id,
                endpoint_base_url=resolved_callback_url,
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
    _schedule_upstream_pin_reconcile_on_commit(locked_version.id)
    if publisher_id is not None:
        dispatch_certification_on_commit(
            publisher_id=publisher_id,
            endpoint_base_url=resolved_callback_url,
        )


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
    settled: HostedHarnessJob = gateway._end_adaptation(attempt, job)
    return settled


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
    "dispatch_certification_on_commit",
    "env_hub_certify_ttl_seconds",
    "env_hub_egress_domains",
    "env_hub_job_of",
    "env_hub_job_payload",
    "env_hub_job_result_of",
    "env_hub_job_settled",
    "env_hub_launch_for",
    "finish_env_hub_job",
    "private_publish_enabled",
    "reconcile_env_hub_job_failure",
    "start_certification_job",
]
