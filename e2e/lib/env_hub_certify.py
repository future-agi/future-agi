"""Complete or reject an Environment Hub certification job inside the E2E backend container."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from django.conf import settings
from django.db import close_old_connections
from django.test import override_settings
from omega_hub.services import refs as omega_refs
from simulate.models import EnvHubVersion, HostedHarnessJob
from simulate.models.env_hub import EnvHubCertification
from simulate.serializers.env_hub import CatalogHosting, SubmissionCheckStatus
from simulate.services import harness_releases
from simulate.services.env_hub import packages as env_hub_packages
from simulate.services.env_hub.certification import (
    ENV_HUB_CERTIFICATION_SCHEMA,
    CertificationErrorCode,
    CertificationOutcome,
    CertifierExitCode,
    complete_env_hub_job,
    env_hub_job_result_of,
    start_certification_job,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.hosted_harness import HostedHarnessError
from simulate.temporal import client as temporal_client

CERTIFICATION_CHECK_IDS: tuple[str, ...] = (
    "C1",
    "C2",
    "C3",
    "C4",
    "C5",
    "C6",
    "C7",
    "C8",
)
POLL_INTERVAL_SECONDS = 0.25
DEFAULT_REJECTED_REASON = "Reference solver failed certification checks."
DEFAULT_REJECTED_FIX = (
    "Fix the environment or reference solver so three consecutive reference runs pass."
)
DEFAULT_FAILED_CHECKED_LIMIT = 10


class CertifyOperation(StrEnum):
    COMPLETE_CERTIFIED = "complete_certified"
    COMPLETE_REJECTED = "complete_rejected"


def _sanitize_release_name(entry_name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", entry_name.lower()).strip("_")
    return cleaned or "env_hub_release"


def _sample_counts(version: EnvHubVersion) -> tuple[int, int]:
    splits = version.split_counts if isinstance(version.split_counts, Mapping) else {}
    numeric_splits = {
        split_key: count
        for split_key, count in splits.items()
        if not isinstance(count, bool) and isinstance(count, int) and count >= 0
    }
    split_total = sum(numeric_splits.values())
    raw_task_count = version.task_count
    if (
        not isinstance(raw_task_count, bool)
        and isinstance(raw_task_count, int)
        and raw_task_count > 0
    ):
        total = raw_task_count
    elif split_total > 0:
        total = split_total
    else:
        total = 1

    train_count = numeric_splits.get("train")
    if train_count is not None and train_count > 0:
        checked = min(train_count, total)
    else:
        checked = total
    return checked, total


def _hosting_for_version(version: EnvHubVersion) -> str:
    return (
        CatalogHosting.BYO_ONLY.value
        if version.byo_only
        else CatalogHosting.HOSTED.value
    )


def _write_sealed_manifest(
    directory: Path,
    manifest_filename: str,
    files: Mapping[str, bytes],
    manifest_fields: Mapping[str, Any],
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    file_records: list[dict[str, Any]] = []
    for relative_path, content in sorted(files.items()):
        target = directory / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_records.append(
            {
                "path": relative_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    document: dict[str, Any] = {**dict(manifest_fields), "files": file_records}
    document["digest"] = harness_releases._release_digest(document)
    (directory / manifest_filename).write_text(
        json.dumps(document, sort_keys=True), encoding="utf-8"
    )
    return document


def _release_metadata(version: EnvHubVersion, world_runtime: str) -> dict[str, Any]:
    """The package identity the real ALK certifier writes into release.json `metadata`."""
    return {
        "source": harness_releases.ENV_PACKAGE_SOURCE,
        "runtime_kind": world_runtime,
        "package_name": f"@{version.entry.publisher.handle}/{version.entry.name}",
        "package_version": version.version,
        "package_digest": version.package_digest,
        "domain": version.domain,
        "modalities": list(version.modalities or []),
        "hosting": _hosting_for_version(version),
        "answer_exposure": str(version.answer_exposure),
        "license_spdx": version.license_spdx,
    }


def _package_world_files(version: EnvHubVersion) -> dict[str, bytes]:
    """The uploaded package minus withheld files, embedded under world/package/ like the real certifier."""
    withheld = [
        env_hub_packages._compile_withheld_glob(glob)[1]
        for glob in version.withheld_globs or []
    ]
    files = harness_releases.archive_files(
        harness_releases.download_release_archive(version.object_key)
    )
    embedded: dict[str, bytes] = {}
    for raw_path, content in files.items():
        path = raw_path.removeprefix("./")
        if not any(pattern.match(path) for pattern in withheld):
            embedded[f"world/package/{path}"] = content
    return embedded


def _build_env_release_dir(
    target_dir: Path,
    *,
    version: EnvHubVersion,
    release_name: str,
    run_suffix: str,
    world_runtime: str,
) -> dict[str, Any]:
    fields = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": release_name,
        "source": harness_releases.ENV_PACKAGE_SOURCE,
        "world_runtime": world_runtime,
        "metadata": _release_metadata(version, world_runtime),
    }
    files = {
        **_package_world_files(version),
        "tools.json": json.dumps(
            [
                {
                    "name": "assign_route",
                    "description": f"Assign a delivery route ({run_suffix}).",
                    "mutates_state": True,
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        ).encode("utf-8"),
        "policy.json": json.dumps({"rules": []}).encode("utf-8"),
    }
    return _write_sealed_manifest(target_dir, "release.json", files, fields)


def _build_suite_release_dir(
    target_dir: Path,
    *,
    environment_digest: str,
    name: str,
    run_suffix: str,
    scenarios: tuple[tuple[str, str], ...],
    derived_from: str | None = None,
) -> dict[str, Any]:
    scenario_entries: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    personas: list[dict[str, Any]] = []
    splits_map: dict[str, str] = {}
    for scenario_key, split_name in scenarios:
        folder = f"scenarios/{scenario_key}"
        scenario_entries.append(
            {
                "key": scenario_key,
                "origin": "base",
                "path": folder,
                "split": split_name,
            }
        )
        files[f"{folder}/scenario.json"] = json.dumps(
            {
                "id": scenario_key,
                "split": split_name,
                "instruction": f"Complete logistics task {scenario_key} ({run_suffix}).",
            }
        ).encode("utf-8")
        personas.append(
            {
                "scenario_key": scenario_key,
                "name": f"Dispatcher {scenario_key}",
                "situation": f"Assign route for {scenario_key}.",
            }
        )
        splits_map[scenario_key] = split_name

    fixture_digest = (
        "sha256:" + hashlib.sha256(f"env-hub-fixture-{run_suffix}".encode()).hexdigest()
    )
    files["proofs.json"] = json.dumps(
        {
            "parity_proof": {
                "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
                "parity_matched": True,
                "known_failure_matched": True,
                "fixture_digest": fixture_digest,
            }
        },
        sort_keys=True,
    ).encode("utf-8")
    files["provision.json"] = json.dumps({"personas": personas}, sort_keys=True).encode(
        "utf-8"
    )
    files["splits.json"] = json.dumps({"splits": splits_map}, sort_keys=True).encode(
        "utf-8"
    )

    fields: dict[str, Any] = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": name,
        "source": harness_releases.ENV_PACKAGE_SOURCE,
        "environment": {"digest": environment_digest},
        "scenarios": scenario_entries,
    }
    if derived_from is not None:
        fields["provenance"] = {"derived_from": derived_from}
    return _write_sealed_manifest(target_dir, "suite.json", files, fields)


def _template_metadata(job: HostedHarnessJob) -> tuple[str, str]:
    metadata = ((job.payload or {}).get("metadata") or {}).get("env_hub_job") or {}
    template_ref = str(
        metadata.get("template")
        or getattr(settings, "ALK_E2B_TEMPLATE_REFERENCE", "")
        or ""
    ).strip()
    template_build_id = str(
        metadata.get("template_build_id")
        or getattr(settings, "ALK_E2B_TEMPLATE_BUILD_ID", "")
        or ""
    ).strip()
    if not template_ref or not template_build_id:
        raise RuntimeError(
            "Missing ALK_E2B_TEMPLATE_REFERENCE/BUILD_ID on backend: "
            f"ref={template_ref!r}, build_id={template_build_id!r}"
        )
    return template_ref, template_build_id


def _version_queryset():
    return EnvHubVersion.no_workspace_objects.select_related(
        "entry",
        "entry__publisher",
        "entry__owner_org",
        "entry__owner_workspace",
        "certification_job",
    ).filter(deleted=False, entry__deleted=False)


def _find_version(
    *,
    submission_id: str,
    ref: str,
    wait_seconds: float,
) -> EnvHubVersion:
    if not submission_id and not ref:
        raise ValueError(
            "Either --submission-id / ENV_HUB_SUBMISSION_ID or --ref / ENV_HUB_REF is required."
        )
    if wait_seconds < 0:
        raise ValueError(f"wait_seconds must be non-negative, got {wait_seconds!r}")

    parsed_id: uuid.UUID | None = None
    parsed_ref: tuple[str, str, str | None] | None = None
    if submission_id:
        parsed_id = uuid.UUID(submission_id)
    else:
        parsed_ref = omega_refs.parse_ref(ref.removeprefix("@"))

    deadline = time.monotonic() + wait_seconds
    while True:
        close_old_connections()
        queryset = _version_queryset()
        if parsed_id is not None:
            candidate = queryset.filter(id=parsed_id).first()
        else:
            assert parsed_ref is not None
            handle, entry_name, version_str = parsed_ref
            filtered = queryset.filter(
                entry__publisher__handle=handle,
                entry__name=entry_name,
                certification_status__in=(
                    EnvHubCertification.PENDING.value,
                    EnvHubCertification.CERTIFYING.value,
                ),
            )
            if version_str is not None:
                filtered = filtered.filter(version=version_str)
            candidate = filtered.order_by("-created_at", "-id").first()

        if candidate is not None:
            return candidate
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            selector = submission_id or ref
            raise RuntimeError(
                f"No matching EnvHubVersion found for {selector!r} after waiting {wait_seconds:.1f}s."
            )
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


def _ensure_active_job(version: EnvHubVersion) -> HostedHarnessJob:
    if version.certification_status == EnvHubCertification.PENDING.value:
        return start_certification_job(version, dispatch=False)
    if (
        version.certification_status == EnvHubCertification.CERTIFYING.value
        and version.certification_job is not None
    ):
        return version.certification_job
    raise RuntimeError(
        "Expected pending or certifying version with an active job: "
        f"version_id={version.id}, status={version.certification_status!r}, "
        f"job_id={version.certification_job_id!r}"
    )


def _verify_contention(queued_version_id: str) -> tuple[int, str]:
    queued_uuid = uuid.UUID(queued_version_id)
    queued_version = _version_queryset().get(id=queued_uuid)
    contention_status: int | None = None
    contention_code = ""
    try:
        start_certification_job(queued_version, dispatch=False)
    except HostedHarnessError as exc:
        contention_status = exc.status_code
        contention_code = exc.code
    else:
        raise RuntimeError(
            "Expected 409 contention error when starting queued version during active certification"
        )

    queued_version.refresh_from_db()
    if (
        contention_status != 409
        or contention_code != CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value
    ):
        raise RuntimeError(
            f"Unexpected contention error: status={contention_status!r}, code={contention_code!r}"
        )
    if (
        queued_version.certification_status != EnvHubCertification.PENDING.value
        or queued_version.certification_job_id is not None
    ):
        raise RuntimeError(
            "Queued version did not stay pending while first certification was active: "
            f"status={queued_version.certification_status!r}, job_id={queued_version.certification_job_id!r}"
        )
    return contention_status, contention_code


def complete_certified(
    *,
    submission_id: str,
    ref: str,
    wait_seconds: float,
    release_name: str,
    run_suffix: str,
    queued_version_id: str,
) -> dict[str, Any]:
    version = _find_version(
        submission_id=submission_id,
        ref=ref,
        wait_seconds=wait_seconds,
    )
    resolved_release_name = release_name or _sanitize_release_name(version.entry.name)
    resolved_run_suffix = run_suffix or version.id.hex[:8]
    world_runtime = (version.runtime_kind or "env_package_world").strip()[:48]

    job = _ensure_active_job(version)
    template_ref, template_build_id = _template_metadata(job)

    contention_status: int | None = None
    contention_code = ""
    auto_dispatched_jobs: list[dict[str, str]] = []
    if queued_version_id:
        contention_status, contention_code = _verify_contention(queued_version_id)

    checked_count, total_count = _sample_counts(version)
    modalities = [
        item for item in (version.modalities or []) if isinstance(item, str)
    ] or ["text", "tool"]
    category = (version.domain or "logistics").strip() or "logistics"

    with tempfile.TemporaryDirectory(prefix="e2e-env-hub-cert-") as tmp_dir:
        output_dir = Path(tmp_dir)
        env_manifest = _build_env_release_dir(
            output_dir / "environment",
            version=version,
            release_name=resolved_release_name,
            run_suffix=resolved_run_suffix,
            world_runtime=world_runtime,
        )
        suite_manifest = _build_suite_release_dir(
            output_dir / "suite",
            environment_digest=env_manifest["digest"],
            name=f"{resolved_release_name}_base",
            run_suffix=resolved_run_suffix,
            scenarios=(("train-000", "train"), ("test-000", "test")),
        )
        public_suite_manifest = _build_suite_release_dir(
            output_dir / "public_suite",
            environment_digest=env_manifest["digest"],
            name=f"{resolved_release_name}_public",
            run_suffix=resolved_run_suffix,
            scenarios=(("train-000", "train"),),
            derived_from=suite_manifest["digest"],
        )
        preview_doc = {
            "tasks": [
                {
                    "id": "train-000",
                    "title": "Task train-000",
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": f"Assign route for train-000 ({resolved_run_suffix}).",
                    "category": category,
                    "modalities": modalities,
                    "tools": ["assign_route"],
                }
            ]
        }
        (output_dir / "preview.json").write_text(
            json.dumps(preview_doc, sort_keys=True), encoding="utf-8"
        )
        certificate = {
            "schema_version": ENV_HUB_CERTIFICATION_SCHEMA,
            "package": {
                "name": f"@{version.entry.publisher.handle}/{version.entry.name}",
                "version": version.version,
                "kind": str(version.packaging_kind),
                "digest": version.package_digest,
            },
            "status": CertificationOutcome.CERTIFIED.value,
            "checks": [
                {
                    "id": check_id,
                    "status": SubmissionCheckStatus.PASSED.value,
                    "code": "",
                    "detail": f"{check_id} passed in isolated sandbox.",
                }
                for check_id in CERTIFICATION_CHECK_IDS
            ],
            "sample": {
                "checked": checked_count,
                "total": total_count,
                "seed": version.package_digest,
            },
            "releases": {
                "environment": env_manifest["digest"],
                "suite": suite_manifest["digest"],
                "public_suite": public_suite_manifest["digest"],
            },
            "hosting": _hosting_for_version(version),
            "answer_exposure": str(version.answer_exposure),
            "alk": {
                "version": "0.4.0",
                "template": template_ref,
                "build_id": template_build_id,
            },
        }
        (output_dir / "certificate.json").write_text(
            json.dumps(certificate, sort_keys=True), encoding="utf-8"
        )

        if queued_version_id:
            original_start_workflow = (
                temporal_client.start_hosted_harness_gateway_workflow
            )

            def _record_auto_dispatch(
                dispatched_job_id, callback_base_url, *_args, **_kwargs
            ):
                auto_dispatched_jobs.append(
                    {
                        "jobId": str(dispatched_job_id),
                        "baseUrl": str(callback_base_url),
                    }
                )
                return f"e2e-recorded-{dispatched_job_id}"

            temporal_client.start_hosted_harness_gateway_workflow = (
                _record_auto_dispatch
            )
            try:
                with override_settings(ENV_HUB_E2E_MANUAL_CERTIFY=False):
                    settled = complete_env_hub_job(
                        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
                    )
            finally:
                temporal_client.start_hosted_harness_gateway_workflow = (
                    original_start_workflow
                )
        else:
            settled = complete_env_hub_job(
                job, output_dir, exit_code=CertifierExitCode.CERTIFIED
            )

    if settled.state != HostedHarnessJob.State.COMPLETED or settled.failure is not None:
        raise RuntimeError(
            f"complete_env_hub_job failed: state={settled.state!r}, failure={settled.failure!r}"
        )

    version.refresh_from_db()
    result = env_hub_job_result_of(settled) or {}
    payload: dict[str, Any] = {
        "versionId": str(version.id),
        "jobId": str(settled.id),
        "certificationStatus": str(version.certification_status),
        "reviewStatus": str(version.review_status),
        "environmentDigest": result["environment_digest"],
        "suiteDigest": result["suite_digest"],
        "publicSuiteDigest": result["public_suite_digest"],
        "environmentReleaseId": result["environment_release_id"],
        "suiteReleaseId": result["suite_release_id"],
        "publicSuiteReleaseId": result["public_suite_release_id"],
    }
    if queued_version_id:
        payload["contentionStatus"] = contention_status
        payload["contentionCode"] = contention_code
        payload["autoDispatchedJobs"] = auto_dispatched_jobs
    return payload


def complete_rejected(
    *,
    submission_id: str,
    ref: str,
    wait_seconds: float,
    rejected_reason: str,
    rejected_fix: str,
) -> dict[str, Any]:
    version = _find_version(
        submission_id=submission_id,
        ref=ref,
        wait_seconds=wait_seconds,
    )
    job = _ensure_active_job(version)
    template_ref, template_build_id = _template_metadata(job)
    _, total_count = _sample_counts(version)
    failed_checked = min(DEFAULT_FAILED_CHECKED_LIMIT, total_count)
    reason = rejected_reason or DEFAULT_REJECTED_REASON
    fix = rejected_fix or DEFAULT_REJECTED_FIX

    with tempfile.TemporaryDirectory(prefix="e2e-env-hub-rej-") as tmp_dir:
        output_dir = Path(tmp_dir)
        certificate = {
            "schema_version": ENV_HUB_CERTIFICATION_SCHEMA,
            "package": {
                "name": f"@{version.entry.publisher.handle}/{version.entry.name}",
                "version": version.version,
                "kind": str(version.packaging_kind),
                "digest": version.package_digest,
            },
            "status": CertificationOutcome.REJECTED.value,
            "checks": [
                {
                    "id": "C1",
                    "status": SubmissionCheckStatus.PASSED.value,
                    "code": "",
                    "detail": "Tool schemas valid.",
                },
                {
                    "id": "C2",
                    "status": SubmissionCheckStatus.FAILED.value,
                    "code": "reference_fails",
                    "detail": reason,
                    "reason": reason,
                    "fix": fix,
                    "checked": failed_checked,
                    "total": total_count,
                },
                *[
                    {
                        "id": check_id,
                        "status": SubmissionCheckStatus.NOT_CHECKED.value,
                        "code": "",
                        "detail": "",
                    }
                    for check_id in CERTIFICATION_CHECK_IDS[2:]
                ],
            ],
            "sample": {"checked": None, "total": None},
            "hosting": _hosting_for_version(version),
            "answer_exposure": str(version.answer_exposure),
            "alk": {
                "version": "0.4.0",
                "template": template_ref,
                "build_id": template_build_id,
            },
        }
        (output_dir / "certificate.json").write_text(
            json.dumps(certificate, sort_keys=True), encoding="utf-8"
        )
        settled = complete_env_hub_job(
            job, output_dir, exit_code=CertifierExitCode.REJECTED
        )

    if settled.state != HostedHarnessJob.State.COMPLETED or settled.failure is not None:
        raise RuntimeError(
            "complete_env_hub_job rejected failed: "
            f"state={settled.state!r}, failure={settled.failure!r}"
        )

    version.refresh_from_db()
    result = env_hub_job_result_of(settled) or {}
    return {
        "versionId": str(version.id),
        "jobId": str(settled.id),
        "certificationStatus": str(version.certification_status),
        "reviewStatus": str(version.review_status),
        "outcome": result.get("outcome", ""),
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Complete or reject an Environment Hub certification job on the E2E stack."
    )
    parser.add_argument(
        "--operation",
        default=(
            os.environ.get("ENV_HUB_CERTIFY_OPERATION", "").strip()
            or CertifyOperation.COMPLETE_CERTIFIED.value
        ),
        choices=[operation.value for operation in CertifyOperation],
    )
    parser.add_argument(
        "--submission-id",
        default=os.environ.get("ENV_HUB_SUBMISSION_ID", ""),
    )
    parser.add_argument(
        "--ref",
        default=os.environ.get("ENV_HUB_REF", ""),
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=float(os.environ.get("ENV_HUB_WAIT_SECONDS", "0").strip() or "0"),
    )
    parser.add_argument(
        "--release-name",
        default=os.environ.get("ENV_HUB_RELEASE_NAME", ""),
    )
    parser.add_argument(
        "--run-suffix",
        default=os.environ.get("ENV_HUB_RUN_SUFFIX", ""),
    )
    parser.add_argument(
        "--queued-version-id",
        default=os.environ.get("ENV_HUB_QUEUED_VERSION_ID", ""),
    )
    parser.add_argument(
        "--rejected-reason",
        default=os.environ.get("ENV_HUB_REJECTED_REASON", ""),
    )
    parser.add_argument(
        "--rejected-fix",
        default=os.environ.get("ENV_HUB_REJECTED_FIX", ""),
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    operation = CertifyOperation(args.operation)
    if operation is CertifyOperation.COMPLETE_CERTIFIED:
        payload = complete_certified(
            submission_id=args.submission_id.strip(),
            ref=args.ref.strip(),
            wait_seconds=args.wait_seconds,
            release_name=args.release_name.strip(),
            run_suffix=args.run_suffix.strip(),
            queued_version_id=args.queued_version_id.strip(),
        )
    elif operation is CertifyOperation.COMPLETE_REJECTED:
        payload = complete_rejected(
            submission_id=args.submission_id.strip(),
            ref=args.ref.strip(),
            wait_seconds=args.wait_seconds,
            rejected_reason=args.rejected_reason.strip(),
            rejected_fix=args.rejected_fix.strip(),
        )
    else:
        raise ValueError(f"Unsupported operation: {operation!r}")
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
