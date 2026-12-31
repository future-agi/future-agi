"""Tests for Environment Hub certification launch arm, egress isolation, concurrency, and completion."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import tarfile
import uuid
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.services import harness_releases, hosted_harness_gateway
from simulate.services.env_hub import certification as env_hub_certification
from simulate.services.env_hub.certification import (
    ENV_HUB_BASE_ARCHIVE,
    ENV_HUB_BASE_DIR,
    ENV_HUB_BASE_ENVIRONMENT_ARCHIVE,
    ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE,
    ENV_HUB_CERTIFICATION_SCHEMA,
    ENV_HUB_JOB_RESULT_SCHEMA,
    ENV_HUB_JOB_SCHEMA,
    ENV_HUB_PACKAGE_ARCHIVE,
    ENV_HUB_PACKAGE_DIR,
    ENV_HUB_RESULT_DIR,
    HANDLER_ISOLATION_ENV_NAME,
    HANDLER_ISOLATION_NAMESPACE,
    MAX_EXIT_3_RETRIES,
    PROCESS_ISOLATION_ENV_NAME,
    PROCESS_ISOLATION_REQUIRED,
    CertificationErrorCode,
    CertificationOutcome,
    CertifierExitCode,
    complete_env_hub_job,
    dispatch_certification_on_commit,
    env_hub_certify_ttl_seconds,
    env_hub_egress_domains,
    env_hub_job_of,
    env_hub_job_payload,
    env_hub_job_result_of,
    env_hub_job_settled,
    env_hub_launch_for,
    start_certification_job,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    record_cleanup,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _SIMULATOR_SECRETS_PATH,
    HostedHarnessGateway,
)
from simulate.services.hosted_sandbox import (
    SANDBOX_ISOLATION_UNAVAILABLE,
    SandboxIsolationUnavailable,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_hosted_harness_gateway import _Daytona

pytestmark = pytest.mark.django_db

PLATFORM_CALLBACK_URL = "https://platform.test.futureagi.com"
PLATFORM_CALLBACK_HOST = "platform.test.futureagi.com"
SHARED_GATEWAY_SECRET = "sk-shared-gateway-secret-do-not-expose"
MODEL_PROVIDER_SECRET = "sk-openai-model-secret-do-not-expose"
CUSTOMER_VAULT_SECRET = "sk-customer-vault-secret-do-not-expose"
SAMPLE_ENV_DIGEST = "sha256:" + ("a" * 64)
SAMPLE_SUITE_DIGEST = "sha256:" + ("b" * 64)
SAMPLE_PUBLIC_SUITE_DIGEST = "sha256:" + ("c" * 64)
SANDBOX_TEMPLATE_NAME = "alk-hosted-v1"
SANDBOX_TEMPLATE_BUILD_ID = "sha256:" + ("d" * 64)
SAMPLE_FIXTURE_DIGEST = "sha256:" + ("f" * 64)


def _archive_bytes(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member_path, payload in sorted(files.items()):
            info = tarfile.TarInfo(name=member_path)
            info.size = len(payload)
            info.mtime = 0
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _tar_directory(directory: Path) -> bytes:
    files = {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }
    return _archive_bytes(files)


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
    document: dict[str, Any] = {
        **dict(manifest_fields),
        "files": file_records,
    }
    document["digest"] = harness_releases._release_digest(document)
    (directory / manifest_filename).write_text(
        json.dumps(document, sort_keys=True), encoding="utf-8"
    )
    return document


def _write_sealed_env_release(
    target_dir: Path,
    *,
    name: str = "parcel_desk",
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
        "world_runtime": "env_package_world",
        "source": harness_releases.ENV_PACKAGE_SOURCE,
    }
    files = {
        "tools.json": json.dumps(
            [
                {
                    "name": "find_parcel",
                    "description": "Look up a parcel by id.",
                    "mutates_state": False,
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        ).encode("utf-8"),
        "policy.json": json.dumps({"rules": []}).encode("utf-8"),
    }
    return _write_sealed_manifest(target_dir, "release.json", files, fields)


def _write_sealed_suite_release(
    target_dir: Path,
    *,
    environment_digest: str,
    name: str,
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
                "instruction": f"Complete task {scenario_key}.",
            }
        ).encode("utf-8")
        personas.append(
            {
                "scenario_key": scenario_key,
                "name": f"Customer {scenario_key}",
                "situation": f"Ask agent to solve {scenario_key}.",
            }
        )
        splits_map[scenario_key] = split_name

    proofs_doc = {
        "parity_proof": {
            "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
            "parity_matched": True,
            "known_failure_matched": True,
            "fixture_digest": SAMPLE_FIXTURE_DIGEST,
        }
    }
    files["proofs.json"] = json.dumps(proofs_doc, sort_keys=True).encode("utf-8")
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


def _write_certified_output(
    output_dir: Path,
    version: EnvHubVersion,
    *,
    build_id: str = SANDBOX_TEMPLATE_BUILD_ID,
    template: str | None = SANDBOX_TEMPLATE_NAME,
    include_public_suite: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = (
        ("train-000", PreviewSplit.TRAIN.value),
        ("test-000", "test"),
    )
    env_manifest = _write_sealed_env_release(output_dir / "environment")
    suite_manifest = _write_sealed_suite_release(
        output_dir / "suite",
        environment_digest=env_manifest["digest"],
        name="parcel_desk_base",
        scenarios=scenarios,
    )

    public_manifest: dict[str, Any] | None = None
    if include_public_suite:
        train_scenarios = tuple(
            (key, split_name)
            for key, split_name in scenarios
            if split_name == PreviewSplit.TRAIN.value
        )
        public_manifest = _write_sealed_suite_release(
            output_dir / "public_suite",
            environment_digest=env_manifest["digest"],
            name="parcel_desk_public",
            scenarios=train_scenarios,
            derived_from=suite_manifest["digest"],
        )

    preview_doc = {
        "tasks": [
            {
                "id": "train-000",
                "title": "Task train-000",
                "split": PreviewSplit.TRAIN.value,
                "instruction": "Reroute parcel for train-000.",
                "category": "logistics",
                "modalities": ["text", "tool"],
                "tools": ["find_parcel"],
            }
        ]
    }
    (output_dir / "preview.json").write_text(
        json.dumps(preview_doc, sort_keys=True), encoding="utf-8"
    )

    certificate = _certificate_document(
        version,
        status=CertificationOutcome.CERTIFIED.value,
        environment_digest=env_manifest["digest"],
        suite_digest=suite_manifest["digest"],
        public_suite_digest=(
            public_manifest["digest"] if public_manifest is not None else None
        ),
        build_id=build_id,
        template=template,
    )
    (output_dir / "certificate.json").write_text(
        json.dumps(certificate, sort_keys=True), encoding="utf-8"
    )
    return env_manifest, suite_manifest, public_manifest


def _certificate_document(
    version: EnvHubVersion,
    *,
    status: str = "certified",
    checks: list[dict[str, Any]] | None = None,
    environment_digest: str = SAMPLE_ENV_DIGEST,
    suite_digest: str = SAMPLE_SUITE_DIGEST,
    public_suite_digest: str | None = SAMPLE_PUBLIC_SUITE_DIGEST,
    schema_version: str = ENV_HUB_CERTIFICATION_SCHEMA,
    package_digest: str | None = None,
    build_id: str = SANDBOX_TEMPLATE_BUILD_ID,
    template: str | None = SANDBOX_TEMPLATE_NAME,
) -> dict[str, Any]:
    releases: dict[str, Any] = {}
    if environment_digest:
        releases["environment"] = environment_digest
    if suite_digest:
        releases["suite"] = suite_digest
    if public_suite_digest:
        releases["public_suite"] = public_suite_digest
    alk_meta: dict[str, Any] = {"version": "0.4.0", "build_id": build_id}
    if template is not None:
        alk_meta["template"] = template
    return {
        "schema_version": schema_version,
        "package": {
            "name": f"@{version.entry.publisher.handle}/{version.entry.name}",
            "version": version.version,
            "kind": str(version.packaging_kind),
            "digest": package_digest
            if package_digest is not None
            else version.package_digest,
        },
        "status": status,
        "checks": checks
        if checks is not None
        else [
            {
                "id": "C1",
                "status": "passed",
                "code": "",
                "detail": "schema and tools matched",
            },
            {
                "id": "C2",
                "status": "passed",
                "code": "",
                "detail": "10 of 10 tasks, 3 runs each",
            },
        ],
        "sample": {
            "checked": 10,
            "total": 10,
            "seed": version.package_digest,
        },
        "releases": releases,
        "hosting": "hosted",
        "answer_exposure": str(version.answer_exposure),
        "alk": alk_meta,
    }


def _result_tarball(
    document: Mapping[str, Any], filename: str = "certificate.json"
) -> bytes:
    encoded = json.dumps(document, sort_keys=True).encode("utf-8")
    return _archive_bytes({filename: encoded})


@pytest.fixture(autouse=True)
def release_archives(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", stored.__getitem__)
    return stored


@pytest.fixture
def dispatch_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from simulate.temporal import client

    started: list[tuple[str, str]] = []

    def _start(job_id, base_url, *_args, **_kwargs):
        started.append((str(job_id), str(base_url)))

    monkeypatch.setattr(client, "start_hosted_harness_gateway_workflow", _start)
    return started


@pytest.fixture
def org_and_workspace() -> tuple[Organization, Workspace]:
    organization = Organization.objects.create(
        name=f"EnvHubCertOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Certification Org",
    )
    workspace = Workspace.objects.create(
        name=f"Default-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=True,
    )
    return organization, workspace


def _create_publisher(
    organization: Organization,
    *,
    handle: str | None = None,
    kind: str = Publisher.Kind.ORGANIZATION,
) -> Publisher:
    resolved_handle = handle or f"pub-{uuid.uuid4().hex[:8]}"
    return Publisher.objects.create(
        handle=resolved_handle,
        kind=kind,
        owner_org=organization if kind == Publisher.Kind.ORGANIZATION else None,
        display_name=resolved_handle.title(),
        tier=Publisher.Tier.COMMUNITY,
    )


def _create_pending_version(
    *,
    publisher: Publisher,
    organization: Organization,
    workspace: Workspace | None,
    release_archives: dict[str, bytes],
    entry: EnvHubEntry | None = None,
    entry_name: str = "parcel-desk",
    version_str: str = "1.0.0",
    visibility: str = EnvHubVisibility.PRIVATE.value,
    parent_version: EnvHubVersion | None = None,
    package_files: Mapping[str, bytes] | None = None,
    certification_status: str = EnvHubCertification.PENDING.value,
) -> EnvHubVersion:
    if entry is None:
        entry = EnvHubEntry.objects.create(
            publisher=publisher,
            name=entry_name,
            visibility=visibility,
            owner_org=(
                organization if visibility == EnvHubVisibility.PRIVATE.value else None
            ),
            owner_workspace=(
                workspace if visibility == EnvHubVisibility.PRIVATE.value else None
            ),
            title="Parcel Desk",
            summary="Test environment package.",
            status=EnvHubEntryStatus.LISTED.value,
        )
    archive = _archive_bytes(
        package_files
        if package_files is not None
        else {"alk-env.toml": f'name = "@{publisher.handle}/{entry.name}"\n'.encode()}
    )
    archive_sha = "sha256:" + hashlib.sha256(archive).hexdigest()
    package_digest = (
        "sha256:"
        + hashlib.sha256(
            f"{publisher.handle}/{entry.name}@{version_str}:{uuid.uuid4().hex}".encode()
        ).hexdigest()
    )
    object_key = (
        f"harness-releases/{organization.id}/env-hub-packages/"
        f"{package_digest.removeprefix('sha256:')}.tar.gz"
    )
    release_archives[object_key] = archive
    return EnvHubVersion.objects.create(
        entry=entry,
        version=version_str,
        semver_key=semver_key(version_str),
        package_digest=package_digest,
        archive_sha256=archive_sha,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL.value,
        runtime_kind="env_package_world",
        parent_version=parent_version,
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="enterprise",
        modalities=["text", "tool"],
        task_count=10,
        split_counts={"train": 8, "test": 2},
        certification_status=certification_status,
        certification_report={
            "static_checks": [
                {"id": "S1", "status": "passed", "detail": "within size limit"}
            ],
            "stripped_files": [],
            "warnings": [],
        },
        answer_exposure=EnvHubAnswerExposure.WITHHELD.value,
        withheld_globs=["held/**"],
        object_key=object_key,
    )


def _gateway_with_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider_name: str = "e2b",
    exit_code: int | None = None,
) -> tuple[HostedHarnessGateway, _Daytona]:
    client = _Daytona()
    client.name = provider_name
    client.runtime_name = SANDBOX_TEMPLATE_NAME
    client.runtime_digest = SANDBOX_TEMPLATE_BUILD_ID
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_args, **_kwargs: SandboxCapacity(
            SANDBOX_TEMPLATE_NAME, 4, 8192, 20, 1
        ),
    )
    if exit_code is not None:
        monkeypatch.setattr(
            gateway, "inspect", lambda _attempt: {"exit_code": exit_code}
        )
        monkeypatch.setattr(
            gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_spend",
            lambda *_args: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_usage",
            lambda *_args: None,
        )
    return gateway, client


# ---------------------------------------------------------------------------
# 1. Feature flag ENV_HUB_PRIVATE_PUBLISH
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=False,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_flag_off_refuses_start_launch_and_egress(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        start_certification_job(version)
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value
    assert dispatch_spy == []

    # Even if an env_hub_job row exists, launch_for returns None, egress is empty,
    # and HostedHarnessGateway.launch fails closed instead of falling through to authoring.
    with override_settings(ENV_HUB_PRIVATE_PUBLISH=True):
        job = start_certification_job(version, dispatch=False)

    assert env_hub_launch_for(job) is None
    assert env_hub_egress_domains(job, endpoint_base_url=PLATFORM_CALLBACK_URL) == []

    gateway, client = _gateway_with_sandbox(monkeypatch)
    with pytest.raises(HostedHarnessError) as launch_exc:
        gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)
    assert (
        launch_exc.value.code == CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value
    )
    assert client.params is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_non_env_hub_jobs_return_none_and_empty_egress(org_and_workspace) -> None:
    organization, workspace = org_and_workspace
    ordinary_job, _ = create_hosted_job(
        organization,
        hosted_job_payload(),
        idempotency_key=f"ordinary-{uuid.uuid4().hex}",
        workspace=workspace,
    )

    assert env_hub_job_of(ordinary_job) is None
    assert env_hub_launch_for(ordinary_job) is None
    assert (
        env_hub_egress_domains(ordinary_job, endpoint_base_url=PLATFORM_CALLBACK_URL)
        == []
    )


# ---------------------------------------------------------------------------
# 2. Launch arm & egress contract (fixed CLI args, optional --base, callback-only egress)
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_env_hub_launch_for_without_base_uses_fixed_certifier_command(
    org_and_workspace,
    release_archives,
    dispatch_spy,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    job = start_certification_job(version)

    assert len(dispatch_spy) == 1
    assert dispatch_spy[0] == (str(job.id), PLATFORM_CALLBACK_URL)
    meta = env_hub_job_of(job)
    assert meta is not None
    assert meta["schema_version"] == ENV_HUB_JOB_SCHEMA
    assert meta["version_id"] == str(version.id)

    launch = env_hub_launch_for(job)
    assert launch is not None
    assert launch.command == (
        f"python -m fi.alk.harness.env_certify "
        f"--package {ENV_HUB_PACKAGE_DIR} --output {ENV_HUB_RESULT_DIR}"
    )
    assert "--job" not in launch.command
    assert "--base" not in launch.command
    assert [path for path, _ in launch.uploads] == [ENV_HUB_PACKAGE_ARCHIVE]
    assert launch.uploads[0][1] == release_archives[version.object_key]
    assert f"mkdir -p {ENV_HUB_PACKAGE_DIR}" in launch.prepare_command
    assert f"mkdir -p {ENV_HUB_RESULT_DIR}" in launch.prepare_command


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_env_hub_launch_for_with_parent_package_stages_base_and_passes_base_flag(
    org_and_workspace,
    release_archives,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    base_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="base-desk",
        version_str="1.0.0",
    )
    EnvHubVersion.objects.filter(id=base_version.id).update(
        certification_status=EnvHubCertification.CERTIFIED.value,
        certified_at=timezone.now(),
        environment_digest=SAMPLE_ENV_DIGEST,
        suite_digest=SAMPLE_SUITE_DIGEST,
    )
    base_version.refresh_from_db()
    fork_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="fork-desk",
        version_str="1.0.0",
        parent_version=base_version,
    )

    job = start_certification_job(fork_version, dispatch=False)
    launch = env_hub_launch_for(job)

    assert launch is not None
    assert launch.command == (
        f"python -m fi.alk.harness.env_certify "
        f"--package {ENV_HUB_PACKAGE_DIR} --base {ENV_HUB_BASE_DIR} "
        f"--output {ENV_HUB_RESULT_DIR}"
    )
    assert "--job" not in launch.command
    assert [path for path, _ in launch.uploads] == [
        ENV_HUB_PACKAGE_ARCHIVE,
        ENV_HUB_BASE_ARCHIVE,
    ]
    assert launch.uploads[1][1] == release_archives[base_version.object_key]
    assert f"mkdir -p {ENV_HUB_BASE_DIR}" in launch.prepare_command


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_env_hub_launch_for_with_seeded_release_pair_base_never_stages_held_out_suite(
    org_and_workspace,
    release_archives,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    env_key = f"harness-releases/{organization.id}/environment/env.tar.gz"
    held_suite_key = f"harness-releases/{organization.id}/suite/held.tar.gz"
    public_suite_key = f"harness-releases/{organization.id}/suite/public.tar.gz"
    release_archives[env_key] = _archive_bytes({"release.json": b"{}"})
    release_archives[held_suite_key] = _archive_bytes(
        {"secret-held.txt": b"TOP_SECRET"}
    )
    release_archives[public_suite_key] = _archive_bytes({"suite.json": b"{}"})

    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        digest=SAMPLE_ENV_DIGEST,
        name="base_env",
        object_key=env_key,
        manifest={"digest": SAMPLE_ENV_DIGEST},
        tools=[],
        policy={},
    )
    held_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=env_release,
        digest=SAMPLE_SUITE_DIGEST,
        name="base_suite_held",
        object_key=held_suite_key,
        manifest={"digest": SAMPLE_SUITE_DIGEST},
        personas=[],
    )
    public_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=env_release,
        digest=SAMPLE_PUBLIC_SUITE_DIGEST,
        name="base_suite_public",
        object_key=public_suite_key,
        manifest={"digest": SAMPLE_PUBLIC_SUITE_DIGEST},
        personas=[],
    )
    base_entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="seeded-base",
        visibility=EnvHubVisibility.PRIVATE.value,
        owner_org=organization,
        owner_workspace=workspace,
        title="Seeded Base",
        summary="Release pair base.",
        status=EnvHubEntryStatus.LISTED.value,
    )
    base_version = EnvHubVersion.objects.create(
        entry=base_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        package_digest="",
        archive_sha256="",
        packaging_kind=EnvHubPackaging.RELEASE_PAIR.value,
        runtime_kind="tau_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="enterprise",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED.value,
        certified_at=timezone.now(),
        answer_exposure=EnvHubAnswerExposure.WITHHELD.value,
        environment_release=env_release,
        suite_release=held_suite_release,
        public_suite_release=public_suite_release,
        environment_digest=SAMPLE_ENV_DIGEST,
        suite_digest=SAMPLE_SUITE_DIGEST,
        object_key="",
    )
    fork_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="fork-of-seeded",
        parent_version=base_version,
    )

    job = start_certification_job(fork_version, dispatch=False)
    launch = env_hub_launch_for(job)

    assert launch is not None
    assert f"--base {ENV_HUB_BASE_DIR}" in launch.command
    uploaded_paths = [path for path, _ in launch.uploads]
    assert uploaded_paths == [
        ENV_HUB_PACKAGE_ARCHIVE,
        ENV_HUB_BASE_ENVIRONMENT_ARCHIVE,
        ENV_HUB_BASE_PUBLIC_SUITE_ARCHIVE,
    ]
    for _path, payload_bytes in launch.uploads:
        assert b"TOP_SECRET" not in payload_bytes


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_HOSTED_BASE_EGRESS_DOMAINS=["ingest.example.com", "pypi.org"],
)
def test_env_hub_egress_domains_returns_platform_callback_host_only(
    org_and_workspace,
    release_archives,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)

    domains = env_hub_egress_domains(job)
    assert domains == [PLATFORM_CALLBACK_HOST]

    override_domains = env_hub_egress_domains(
        job, endpoint_base_url="https://Callback.Custom.FutureAGI.com:8443/v1"
    )
    assert override_domains == ["callback.custom.futureagi.com"]
    for forbidden in (
        "pypi.org",
        "files.pythonhosted.org",
        "github.com",
        "api.openai.com",
        "api.anthropic.com",
        "ingest.example.com",
    ):
        assert forbidden not in domains
        assert forbidden not in override_domains


# ---------------------------------------------------------------------------
# 3. Full HostedHarnessGateway.launch(): isolation, zero secrets, callback egress, TTL
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    ENV_HUB_CERTIFY_TTL_SECONDS=1234,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    CLOUD_DEPLOYMENT="US",
    ALK_HOSTED_BASE_EGRESS_DOMAINS=["ingest.example.com"],
    ALK_HOSTED_EGRESS_UNRESTRICTED=True,
    RL_SESSION_REQUIRE_ISOLATION=False,
    ALK_E2B_MAX_TTL_SECONDS=7200,
    ALK_HOSTED_SANDBOX_TTL_SECONDS=7200,
)
def test_gateway_launch_enforces_isolation_zero_secrets_callback_egress_and_ttl(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    # Attempt to smuggle an extra customer domain in the stored job payload.
    job.payload["security"]["allowed_egress_domains"] = ["pypi.org", "evil.example.com"]
    job.save(update_fields=["payload", "updated_at"])

    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", SHARED_GATEWAY_SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", MODEL_PROVIDER_SECRET)
    secret_resolver_calls: list[Any] = []
    monkeypatch.setattr(
        hosted_harness_gateway.PlatformSecretResolver,
        "resolve",
        lambda _self, _job: (
            secret_resolver_calls.append(_job)
            or {"CUSTOMER_API_KEY": CUSTOMER_VAULT_SECRET}
        ),
    )
    simulator_material_calls: list[Any] = []
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_platform_simulator_material",
        lambda *args, **kwargs: (
            simulator_material_calls.append((args, kwargs))
            or {
                "AGENTCC_BASE_URL": "https://gateway.example.test",
                "AGENTCC_API_KEY": SHARED_GATEWAY_SECRET,
                "ALK_CLAUDE_GATEWAY_API_KEY": SHARED_GATEWAY_SECRET,
                "OPENAI_API_KEY": MODEL_PROVIDER_SECRET,
                "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
            }
        ),
    )
    authoring_key_calls: list[Any] = []
    monkeypatch.setattr(
        "simulate.services.harness_authoring_meter.bind_authoring_key",
        lambda *args, **kwargs: authoring_key_calls.append((args, kwargs)),
    )
    ephemeral_calls: list[Any] = []
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_require_scoped_model_sandbox_env",
        lambda *args, **kwargs: (
            ephemeral_calls.append((args, kwargs)) or ({}, None, None)
        ),
    )
    ephemeral_key_calls: list[Any] = []
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_require_ephemeral_sandbox_key",
        lambda *args, **kwargs: (
            ephemeral_key_calls.append((args, kwargs)) or ({}, None)
        ),
    )
    export_plan_calls: list[Any] = []
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_plan_observability_export",
        lambda *args, **kwargs: (
            export_plan_calls.append((args, kwargs))
            or hosted_harness_gateway._ExportPlan()
        ),
    )

    assert not hasattr(env_hub_certification, "launch_env_hub_job")
    assert "launch_env_hub_job" not in env_hub_certification.__all__

    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    assert attempt is not None
    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert attempt.provider_ref == str(client.sandbox.id)
    assert secret_resolver_calls == []
    assert simulator_material_calls == []
    assert authoring_key_calls == []
    assert ephemeral_calls == []
    assert ephemeral_key_calls == []
    assert export_plan_calls == []
    assert any(
        ENV_HUB_PACKAGE_DIR in command and ENV_HUB_RESULT_DIR in command
        for command in client.sandbox.process.exec_calls
    )

    # SandboxLaunchSpec: callback host ONLY, never unrestricted, exact certify TTL.
    launch_spec = client.params
    assert launch_spec is not None
    assert launch_spec.allowed_domains == (PLATFORM_CALLBACK_HOST,)
    assert launch_spec.allowed_cidrs == ()
    assert launch_spec.unrestricted_egress is False
    assert launch_spec.ttl_seconds == 1234
    job_doc = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert job_doc["security"]["allowed_egress_domains"] == [PLATFORM_CALLBACK_HOST]

    # Fixed certifier command, require_isolation unconditionally True, namespace isolation env.
    request = client.sandbox.process.session_request
    assert request.command == (
        f"python -m fi.alk.harness.env_certify "
        f"--package {ENV_HUB_PACKAGE_DIR} --output {ENV_HUB_RESULT_DIR}"
    )
    assert "hosted_entrypoint" not in request.command
    assert "--job" not in request.command
    assert request.require_isolation is True
    assert len(request.steps) == 1
    assert request.steps[0].harness is True
    step_env = dict(request.steps[0].env)
    assert step_env[HANDLER_ISOLATION_ENV_NAME] == HANDLER_ISOLATION_NAMESPACE
    assert step_env[PROCESS_ISOLATION_ENV_NAME] == PROCESS_ISOLATION_REQUIRED
    assert step_env["ALK_E2B_TEMPLATE_BUILD_ID"] == SANDBOX_TEMPLATE_BUILD_ID
    assert request.env[HANDLER_ISOLATION_ENV_NAME] == HANDLER_ISOLATION_NAMESPACE
    assert request.env[PROCESS_ISOLATION_ENV_NAME] == PROCESS_ISOLATION_REQUIRED
    assert request.env["ALK_E2B_TEMPLATE_BUILD_ID"] == SANDBOX_TEMPLATE_BUILD_ID

    # Zero model keys, gateway keys, or customer secrets in uploads, env, commands, or spec.
    assert json.loads(client.sandbox.fs.uploads["/run/futureagi/secrets.json"]) == {}
    assert json.loads(client.sandbox.fs.uploads[_SIMULATOR_SECRETS_PATH]) == {}
    assert ENV_HUB_PACKAGE_ARCHIVE in client.sandbox.fs.uploads
    for forbidden_env in (
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_AUTHORING_GATEWAY_API_KEY",
        "ALK_HARNESS_MODEL",
        "OPENAI_API_KEY",
        "CUSTOMER_API_KEY",
    ):
        assert forbidden_env not in request.env
    for secret in (
        SHARED_GATEWAY_SECRET,
        MODEL_PROVIDER_SECRET,
        CUSTOMER_VAULT_SECRET,
    ):
        assert secret not in json.dumps(request.env, sort_keys=True)
        assert secret not in request.command
        assert secret not in repr(launch_spec)
        for path, body in client.sandbox.fs.uploads.items():
            assert secret not in body.decode("utf-8", "replace"), path
        for command in client.sandbox.process.exec_calls:
            assert secret not in command


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_default_certify_ttl_is_1800_seconds(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    assert env_hub_certify_ttl_seconds() == 1800

    job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    assert client.params.ttl_seconds == 1800


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_BUILD_ID="build-from-settings-123",
)
def test_gateway_launch_forwards_alk_e2b_template_build_id_setting_for_env_hub_job(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    client.runtime_digest = ""
    gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    request = client.sandbox.process.session_request
    step_env = dict(request.steps[0].env)
    assert request.env["ALK_E2B_TEMPLATE_BUILD_ID"] == "build-from-settings-123"
    assert step_env["ALK_E2B_TEMPLATE_BUILD_ID"] == "build-from-settings-123"


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_gateway_launch_with_fork_base_uses_shared_staged_uploads_and_prepare(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    base_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="shared-base-desk",
        version_str="1.0.0",
    )
    EnvHubVersion.objects.filter(id=base_version.id).update(
        certification_status=EnvHubCertification.CERTIFIED.value,
        certified_at=timezone.now(),
        environment_digest=SAMPLE_ENV_DIGEST,
        suite_digest=SAMPLE_SUITE_DIGEST,
    )
    base_version.refresh_from_db()
    fork_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="shared-fork-desk",
        version_str="1.0.0",
        parent_version=base_version,
    )

    job = start_certification_job(fork_version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert (
        client.sandbox.fs.uploads[ENV_HUB_PACKAGE_ARCHIVE]
        == (release_archives[fork_version.object_key])
    )
    assert (
        client.sandbox.fs.uploads[ENV_HUB_BASE_ARCHIVE]
        == (release_archives[base_version.object_key])
    )
    assert any(
        ENV_HUB_PACKAGE_DIR in command
        and ENV_HUB_BASE_DIR in command
        and ENV_HUB_RESULT_DIR in command
        for command in client.sandbox.process.exec_calls
    )
    request = client.sandbox.process.session_request
    assert request.command == (
        f"python -m fi.alk.harness.env_certify "
        f"--package {ENV_HUB_PACKAGE_DIR} --base {ENV_HUB_BASE_DIR} "
        f"--output {ENV_HUB_RESULT_DIR}"
    )
    assert request.require_isolation is True
    assert client.params.allowed_domains == (PLATFORM_CALLBACK_HOST,)
    assert client.params.ttl_seconds == 1800
    assert json.loads(client.sandbox.fs.uploads["/run/futureagi/secrets.json"]) == {}
    assert json.loads(client.sandbox.fs.uploads[_SIMULATOR_SECRETS_PATH]) == {}


# ---------------------------------------------------------------------------
# 4. Concurrency: one active certification at a time per publisher
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=SANDBOX_TEMPLATE_NAME,
    ALK_E2B_TEMPLATE_BUILD_ID=SANDBOX_TEMPLATE_BUILD_ID,
)
def test_one_certification_at_a_time_per_publisher(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher_a = _create_publisher(organization, handle="pub-alpha")
    publisher_b = _create_publisher(organization, handle="pub-beta")

    version_a1 = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="env-one",
        version_str="1.0.0",
    )
    version_a2 = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="env-two",
        version_str="1.0.0",
    )
    version_b1 = _create_pending_version(
        publisher=publisher_b,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="env-beta",
        version_str="1.0.0",
    )

    job_a1 = start_certification_job(version_a1, dispatch=False)
    version_a1.refresh_from_db()
    assert version_a1.certification_status == EnvHubCertification.CERTIFYING.value
    assert version_a1.certification_job_id == job_a1.id

    # Second certification for same publisher is refused while first is active.
    with pytest.raises(HostedHarnessError) as exc_info:
        start_certification_job(version_a2, dispatch=False)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value

    # Launch arm also guards against a manually constructed concurrent job for publisher A.
    manual_payload = env_hub_job_payload(
        version_a2, callback_base_url=PLATFORM_CALLBACK_URL
    )
    manual_job_a2, _ = create_hosted_job(
        organization,
        manual_payload,
        idempotency_key=f"manual-a2-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    with pytest.raises(HostedHarnessError) as launch_exc:
        env_hub_launch_for(manual_job_a2)
    assert launch_exc.value.status_code == 409
    assert (
        launch_exc.value.code == CertificationErrorCode.CERTIFICATION_IN_PROGRESS.value
    )

    # Different publisher may certify concurrently.
    job_b1 = start_certification_job(version_b1, dispatch=False)
    assert job_b1 is not None
    version_b1.refresh_from_db()
    assert version_b1.certification_status == EnvHubCertification.CERTIFYING.value

    # Once publisher A's active job completes, publisher A may certify version_a2.
    output_dir = tmp_path / "cert-a1"
    _write_certified_output(output_dir, version_a1)
    settled_a1 = complete_env_hub_job(
        job_a1, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled_a1.state == HostedHarnessJob.State.COMPLETED

    job_a2 = start_certification_job(version_a2, dispatch=False)
    version_a2.refresh_from_db()
    assert version_a2.certification_status == EnvHubCertification.CERTIFYING.value
    assert version_a2.certification_job_id == job_a2.id


# ---------------------------------------------------------------------------
# 5. Completion & exit codes (0, 1, 2, 3, missing result, isolation unavailable)
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=SANDBOX_TEMPLATE_NAME,
    ALK_E2B_TEMPLATE_BUILD_ID=SANDBOX_TEMPLATE_BUILD_ID,
)
def test_exit_0_with_certificate_completes_and_certifies_via_gateway(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, exit_code=0)
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    output_dir = tmp_path / "result"
    env_manifest, suite_manifest, public_manifest = _write_certified_output(
        output_dir,
        version,
        build_id=attempt.snapshot_digest,
        template=attempt.snapshot_name,
    )
    assert public_manifest is not None
    tarball = _tar_directory(output_dir)
    client.sandbox.fs.serve_file = lambda path, _timeout: (
        tarball if path == "/tmp/env-hub-result.tar.gz" else b""
    )

    settled = gateway.reconcile_completed(attempt)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert env_hub_job_settled(settled) is True
    job_result = env_hub_job_result_of(settled)
    assert job_result is not None
    assert job_result["schema_version"] == ENV_HUB_JOB_RESULT_SCHEMA
    assert job_result["outcome"] == CertificationOutcome.CERTIFIED.value
    assert job_result["exit_code"] == CertifierExitCode.CERTIFIED.value
    assert job_result["environment_digest"] == env_manifest["digest"]
    assert job_result["suite_digest"] == suite_manifest["digest"]
    assert job_result["public_suite_digest"] == public_manifest["digest"]
    assert client.deleted is True

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.certified_at is not None
    assert version.environment_digest == env_manifest["digest"]
    assert version.suite_digest == suite_manifest["digest"]
    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.public_suite_release is not None
    assert version.certification_report["static_checks"][0]["id"] == "S1"
    assert version.certification_report["checks"][0]["id"] == "C1"

    # Repeating completion on a settled job is idempotent.
    repeated = complete_env_hub_job(settled, None, exit_code=0)
    assert repeated.state == HostedHarnessJob.State.COMPLETED


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_exit_0_without_result_file_marks_job_failed_and_never_certifies(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, exit_code=0)
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    empty_tarball = _archive_bytes({})
    client.sandbox.fs.serve_file = lambda _path, _timeout: empty_tarball

    settled = gateway.reconcile_completed(attempt)

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure is not None
    assert settled.failure["code"] == CertificationErrorCode.RESULT_MISSING.value
    assert env_hub_job_result_of(settled) is None

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_record_cleanup_without_env_hub_job_result_forces_failed_state(
    org_and_workspace,
    release_archives,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    attempt = register_attempt(
        job.id,
        endpoint_base_url=PLATFORM_CALLBACK_URL,
        provider_ref="sbx-no-result",
    ).attempt
    attempt.terminal_stage = "completed"
    attempt.save(update_fields=["terminal_stage", "updated_at"])

    settled = record_cleanup(
        attempt.id,
        provider_ref="sbx-no-result",
        verified_absent=True,
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure is not None
    assert settled.failure["code"] == CertificationErrorCode.RESULT_MISSING.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
@pytest.mark.parametrize(
    "exit_code",
    [CertifierExitCode.REJECTED, CertifierExitCode.INVALID_INPUT],
)
def test_exit_1_and_2_mark_version_rejected_and_record_report(
    org_and_workspace,
    release_archives,
    monkeypatch,
    exit_code: CertifierExitCode,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, exit_code=int(exit_code))
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    rejection_cert = _certificate_document(
        version,
        status="rejected",
        checks=[
            {
                "id": "C3",
                "status": "failed",
                "code": "vacuous_nop",
                "detail": "nop baseline passed",
            }
        ],
        environment_digest="",
        suite_digest="",
        public_suite_digest=None,
    )
    tarball = _result_tarball(rejection_cert)
    client.sandbox.fs.serve_file = lambda _path, _timeout: tarball

    settled = gateway.reconcile_completed(attempt)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    job_result = env_hub_job_result_of(settled)
    assert job_result is not None
    assert job_result["outcome"] == CertificationOutcome.REJECTED.value
    assert job_result["exit_code"] == int(exit_code)

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None
    assert version.certification_report["status"] == CertificationOutcome.REJECTED.value
    assert version.certification_report["exit_code"] == int(exit_code)
    assert version.certification_report["static_checks"][0]["id"] == "S1"
    assert version.certification_report["checks"][0]["code"] == "vacuous_nop"


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_exit_1_with_contradictory_certified_report_fails_and_never_certifies(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    (tmp_path / "certificate.json").write_text(
        json.dumps(_certificate_document(version, status="certified")),
        encoding="utf-8",
    )

    settled = complete_env_hub_job(job, tmp_path, exit_code=CertifierExitCode.REJECTED)

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == CertificationErrorCode.EXIT_STATUS_MISMATCH.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_exit_3_returns_to_pending_at_most_twice_then_stops_retrying(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    # First two exit-3 runs return version to pending and increment retry_count (1, then 2).
    for expected_retry in range(1, MAX_EXIT_3_RETRIES + 1):
        job = start_certification_job(version, dispatch=False)
        gateway, client = _gateway_with_sandbox(
            monkeypatch, exit_code=int(CertifierExitCode.UNMEASURED)
        )
        attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)
        client.sandbox.fs.serve_file = lambda _path, _timeout: _archive_bytes({})

        settled = gateway.reconcile_completed(attempt)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert (
            settled.failure["code"] == CertificationErrorCode.CERTIFY_UNMEASURED.value
        )
        assert settled.failure["retryable"] is True
        job_result = env_hub_job_result_of(settled)
        assert job_result is not None
        assert job_result["outcome"] == CertificationOutcome.PENDING.value
        assert job_result["retry_count"] == expected_retry

        version.refresh_from_db()
        assert version.certification_status == EnvHubCertification.PENDING.value
        assert version.certification_job_id is None
        assert version.certification_report["retry_count"] == expected_retry
        assert version.certification_report["retries_exhausted"] is False

    # Third exit-3 run exhausts retries: stops returning to pending and marks failed/rejected.
    final_job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(
        monkeypatch, exit_code=int(CertifierExitCode.UNMEASURED)
    )
    attempt = gateway.launch(final_job, endpoint_base_url=PLATFORM_CALLBACK_URL)
    client.sandbox.fs.serve_file = lambda _path, _timeout: _archive_bytes({})

    settled_final = gateway.reconcile_completed(attempt)

    assert settled_final.state == HostedHarnessJob.State.FAILED
    assert (
        settled_final.failure["code"] == CertificationErrorCode.RETRIES_EXHAUSTED.value
    )
    assert settled_final.failure["retryable"] is False
    final_result = env_hub_job_result_of(settled_final)
    assert final_result is not None
    assert final_result["outcome"] == CertificationOutcome.FAILED.value
    assert final_result["retryable"] is False

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certification_report["retry_count"] == MAX_EXIT_3_RETRIES
    assert version.certification_report["retries_exhausted"] is True

    # Cannot restart certification after retries are exhausted.
    with pytest.raises(HostedHarnessError) as restart_exc:
        start_certification_job(version, dispatch=False)
    assert restart_exc.value.status_code == 409


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_sandbox_isolation_unavailable_returns_version_to_pending_within_retry_budget(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    for expected_retry in range(1, MAX_EXIT_3_RETRIES + 1):
        job = start_certification_job(version, dispatch=False)
        gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
        monkeypatch.setattr(
            client.sandbox.process,
            "execute_session_command",
            lambda _session_id, _request: (_ for _ in ()).throw(
                SandboxIsolationUnavailable("isolation marker missing")
            ),
        )
        monkeypatch.setattr(
            gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_spend",
            lambda *_args: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_usage",
            lambda *_args: None,
        )

        attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)
        job.refresh_from_db()
        assert attempt is not None
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == SANDBOX_ISOLATION_UNAVAILABLE

        version.refresh_from_db()
        assert version.certification_status == EnvHubCertification.PENDING.value
        assert version.certification_job_id is None
        assert version.certification_report["retry_count"] == expected_retry

    # Third isolation failure exhausts retries and stops returning to pending.
    final_job = start_certification_job(version, dispatch=False)
    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    monkeypatch.setattr(
        client.sandbox.process,
        "execute_session_command",
        lambda _session_id, _request: (_ for _ in ()).throw(
            SandboxIsolationUnavailable("isolation marker missing")
        ),
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *_args: None,
    )

    gateway.launch(final_job, endpoint_base_url=PLATFORM_CALLBACK_URL)
    final_job.refresh_from_db()
    assert final_job.state == HostedHarnessJob.State.FAILED
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certification_report["retries_exhausted"] is True


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_non_certifier_crash_exit_fails_without_build_parking_or_checkpointing(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    gateway, _client = _gateway_with_sandbox(monkeypatch, exit_code=79)
    attempt = gateway.launch(job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    parked_calls: list[Any] = []
    checkpoint_calls: list[Any] = []
    monkeypatch.setattr(
        gateway,
        "_try_park_build_for_input",
        lambda *args, **kwargs: parked_calls.append(args),
    )
    monkeypatch.setattr(
        gateway,
        "_capture_partial_failure_checkpoint",
        lambda *args, **kwargs: checkpoint_calls.append(args),
    )

    settled = gateway.reconcile_completed(attempt)

    assert parked_calls == []
    assert checkpoint_calls == []
    assert settled.state == HostedHarnessJob.State.FAILED
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_dispatch_failure_reverts_version_to_pending_and_releases_publisher_slot(
    org_and_workspace,
    release_archives,
    monkeypatch,
) -> None:
    from simulate.temporal import client as temporal_client

    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    def _fail_dispatch(*_args, **_kwargs):
        raise HostedHarnessError(
            "temporal_unavailable", "workflow dispatch unavailable", status_code=503
        )

    monkeypatch.setattr(
        temporal_client, "start_hosted_harness_gateway_workflow", _fail_dispatch
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        start_certification_job(version)
    assert exc_info.value.code == "temporal_unavailable"

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.certification_job_id is None

    # Publisher slot is free again once dispatch failure reverted the version.
    retried_job = start_certification_job(version, dispatch=False)
    assert retried_job is not None
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFYING.value


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=SANDBOX_TEMPLATE_NAME,
    ALK_E2B_TEMPLATE_BUILD_ID=SANDBOX_TEMPLATE_BUILD_ID,
)
def test_complete_env_hub_job_schedules_sandbox_key_retirement(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)
    retired_job_ids: list[Any] = []
    monkeypatch.setattr(
        "simulate.services.env_hub.certification.schedule_job_sandbox_key_retirement",
        lambda job_id: retired_job_ids.append(job_id),
    )
    _write_certified_output(tmp_path, version)

    settled = complete_env_hub_job(job, tmp_path, exit_code=CertifierExitCode.CERTIFIED)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert retired_job_ids == [job.id]


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_exit_3_dispatches_retry_on_commit_at_most_twice(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )

    current_job = start_certification_job(version)
    seen_job_ids = {current_job.id}
    assert dispatch_spy == [(str(current_job.id), PLATFORM_CALLBACK_URL)]

    for expected_retry in range(1, MAX_EXIT_3_RETRIES + 1):
        gateway, client = _gateway_with_sandbox(
            monkeypatch, exit_code=int(CertifierExitCode.UNMEASURED)
        )
        attempt = gateway.launch(current_job, endpoint_base_url=PLATFORM_CALLBACK_URL)
        client.sandbox.fs.serve_file = lambda _path, _timeout: _archive_bytes({})

        with django_capture_on_commit_callbacks(execute=True):
            settled = gateway.reconcile_completed(attempt)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert (
            settled.failure["code"] == CertificationErrorCode.CERTIFY_UNMEASURED.value
        )

        version.refresh_from_db()
        assert version.certification_status == EnvHubCertification.CERTIFYING.value
        assert version.certification_job_id is not None
        assert version.certification_job_id not in seen_job_ids
        assert version.certification_report["retry_count"] == expected_retry
        assert version.certification_report["retries_exhausted"] is False

        next_job = HostedHarnessJob.no_workspace_objects.get(
            id=version.certification_job_id
        )
        assert env_hub_job_of(next_job) is not None
        seen_job_ids.add(next_job.id)
        assert len(dispatch_spy) == expected_retry + 1
        assert dispatch_spy[-1] == (str(next_job.id), PLATFORM_CALLBACK_URL)
        current_job = next_job

    # Third exit 3 exhausts retry budget: transitions to REJECTED and does NOT re-dispatch.
    gateway, client = _gateway_with_sandbox(
        monkeypatch, exit_code=int(CertifierExitCode.UNMEASURED)
    )
    attempt = gateway.launch(current_job, endpoint_base_url=PLATFORM_CALLBACK_URL)
    client.sandbox.fs.serve_file = lambda _path, _timeout: _archive_bytes({})

    with django_capture_on_commit_callbacks(execute=True):
        settled_final = gateway.reconcile_completed(attempt)

    assert settled_final.state == HostedHarnessJob.State.FAILED
    assert (
        settled_final.failure["code"] == CertificationErrorCode.RETRIES_EXHAUSTED.value
    )
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certification_job_id == current_job.id
    assert version.certification_report["retry_count"] == MAX_EXIT_3_RETRIES
    assert version.certification_report["retries_exhausted"] is True
    assert len(dispatch_spy) == MAX_EXIT_3_RETRIES + 1


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_exit_3_retry_dispatch_error_does_not_crash_completion(
    org_and_workspace,
    release_archives,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    from simulate.temporal import client as temporal_client

    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    job = start_certification_job(version, dispatch=False)

    def _fail_dispatch(*_args, **_kwargs):
        raise HostedHarnessError(
            "temporal_unavailable", "workflow dispatch unavailable", status_code=503
        )

    monkeypatch.setattr(
        temporal_client, "start_hosted_harness_gateway_workflow", _fail_dispatch
    )

    with django_capture_on_commit_callbacks(execute=True):
        settled = complete_env_hub_job(
            job, None, exit_code=CertifierExitCode.UNMEASURED
        )

    assert settled.state == HostedHarnessJob.State.FAILED
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.certification_job_id is None
    assert version.certification_report["retry_count"] == 1


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_sandbox_isolation_unavailable_dispatches_retry_on_commit(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
    )
    first_job = start_certification_job(version)
    gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
    monkeypatch.setattr(
        client.sandbox.process,
        "execute_session_command",
        lambda _session_id, _request: (_ for _ in ()).throw(
            SandboxIsolationUnavailable("isolation marker missing")
        ),
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *_args: None,
    )

    with django_capture_on_commit_callbacks(execute=True):
        gateway.launch(first_job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFYING.value
    assert version.certification_job_id is not None
    assert version.certification_job_id != first_job.id
    assert version.certification_report["retry_count"] == 1
    assert len(dispatch_spy) == 2
    assert dispatch_spy[1] == (str(version.certification_job_id), PLATFORM_CALLBACK_URL)


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_dispatch_certification_on_commit_queues_and_handles_contention(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version_one = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="dispatch-helper-one",
    )
    version_two = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="dispatch-helper-two",
    )

    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(version_one.id)

    version_one.refresh_from_db()
    assert version_one.certification_status == EnvHubCertification.CERTIFYING.value
    assert version_one.certification_job_id is not None
    assert dispatch_spy == [
        (str(version_one.certification_job_id), PLATFORM_CALLBACK_URL)
    ]

    # Second version for same publisher is skipped cleanly without raising.
    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(version_two.id)

    version_two.refresh_from_db()
    assert version_two.certification_status == EnvHubCertification.PENDING.value
    assert version_two.certification_job_id is None
    assert len(dispatch_spy) == 1


# ---------------------------------------------------------------------------
# 6. Queued publisher certification auto-dispatch after settlement
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_dispatch_certification_on_commit_selects_oldest_eligible_queued_version(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher_a = _create_publisher(organization, handle="queue-alpha")
    publisher_b = _create_publisher(organization, handle="queue-beta")
    base_time = timezone.now() - timedelta(hours=2)

    missing_archive_version = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-no-archive",
    )
    EnvHubVersion.no_workspace_objects.filter(id=missing_archive_version.id).update(
        object_key="",
        created_at=base_time,
    )

    deleted_version = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-deleted-version",
    )
    EnvHubVersion.all_objects.filter(id=deleted_version.id).update(
        deleted=True,
        created_at=base_time + timedelta(minutes=1),
    )

    deleted_entry_version = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-deleted-entry",
    )
    EnvHubEntry.all_objects.filter(id=deleted_entry_version.entry_id).update(
        deleted=True
    )
    EnvHubVersion.all_objects.filter(id=deleted_entry_version.id).update(
        created_at=base_time + timedelta(minutes=2)
    )

    rejected_version = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-rejected",
        certification_status=EnvHubCertification.REJECTED.value,
    )
    EnvHubVersion.no_workspace_objects.filter(id=rejected_version.id).update(
        created_at=base_time + timedelta(minutes=3)
    )

    other_publisher_version = _create_pending_version(
        publisher=publisher_b,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-other-pub",
    )
    EnvHubVersion.no_workspace_objects.filter(id=other_publisher_version.id).update(
        created_at=base_time + timedelta(minutes=4)
    )

    older_eligible = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-eligible-older",
    )
    newer_eligible = _create_pending_version(
        publisher=publisher_a,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="queue-eligible-newer",
    )
    EnvHubVersion.no_workspace_objects.filter(id=older_eligible.id).update(
        created_at=base_time + timedelta(minutes=10)
    )
    EnvHubVersion.no_workspace_objects.filter(id=newer_eligible.id).update(
        created_at=base_time + timedelta(minutes=20)
    )

    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(publisher_id=None)
        dispatch_certification_on_commit(publisher_id="")
        dispatch_certification_on_commit(publisher_id="not-a-uuid")
    assert dispatch_spy == []

    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(publisher_id=str(publisher_a.id))

    older_eligible.refresh_from_db()
    newer_eligible.refresh_from_db()
    other_publisher_version.refresh_from_db()
    missing_archive_version.refresh_from_db()

    assert older_eligible.certification_status == EnvHubCertification.CERTIFYING.value
    assert older_eligible.certification_job_id is not None
    assert dispatch_spy == [
        (str(older_eligible.certification_job_id), PLATFORM_CALLBACK_URL)
    ]
    assert newer_eligible.certification_status == EnvHubCertification.PENDING.value
    assert newer_eligible.certification_job_id is None
    assert (
        other_publisher_version.certification_status
        == EnvHubCertification.PENDING.value
    )
    assert (
        missing_archive_version.certification_status
        == EnvHubCertification.PENDING.value
    )


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_dispatch_certification_on_commit_orders_same_timestamp_by_id(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-tiebreak")
    shared_created_at = timezone.now() - timedelta(minutes=5)

    first_created = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="tiebreak-one",
    )
    second_created = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="tiebreak-two",
    )
    EnvHubVersion.no_workspace_objects.filter(
        id__in=[first_created.id, second_created.id]
    ).update(created_at=shared_created_at)

    expected_first = min(first_created, second_created, key=lambda version: version.id)
    expected_second = (
        second_created if expected_first.id == first_created.id else first_created
    )

    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(publisher_id=publisher.id)

    expected_first.refresh_from_db()
    expected_second.refresh_from_db()
    assert expected_first.certification_status == EnvHubCertification.CERTIFYING.value
    assert expected_first.certification_job_id is not None
    assert expected_second.certification_status == EnvHubCertification.PENDING.value
    assert expected_second.certification_job_id is None
    assert dispatch_spy == [
        (str(expected_first.certification_job_id), PLATFORM_CALLBACK_URL)
    ]


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=SANDBOX_TEMPLATE_NAME,
    ALK_E2B_TEMPLATE_BUILD_ID=SANDBOX_TEMPLATE_BUILD_ID,
)
def test_complete_env_hub_job_dispatches_next_queued_version_on_certified(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-cert")
    base_time = timezone.now() - timedelta(minutes=30)

    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="cert-first",
    )
    second_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="cert-second",
    )
    third_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="cert-third",
    )
    EnvHubVersion.no_workspace_objects.filter(id=second_version.id).update(
        created_at=base_time + timedelta(minutes=1)
    )
    EnvHubVersion.no_workspace_objects.filter(id=third_version.id).update(
        created_at=base_time + timedelta(minutes=2)
    )

    first_job = start_certification_job(first_version)
    output_dir = tmp_path / "cert-first"
    _write_certified_output(output_dir, first_version)

    with django_capture_on_commit_callbacks(execute=True):
        settled = complete_env_hub_job(
            first_job, output_dir, exit_code=CertifierExitCode.CERTIFIED
        )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    first_version.refresh_from_db()
    second_version.refresh_from_db()
    third_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.CERTIFIED.value
    assert second_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert second_version.certification_job_id is not None
    assert second_version.certification_job_id != first_job.id
    assert third_version.certification_status == EnvHubCertification.PENDING.value
    assert third_version.certification_job_id is None
    assert dispatch_spy == [
        (str(first_job.id), PLATFORM_CALLBACK_URL),
        (str(second_version.certification_job_id), PLATFORM_CALLBACK_URL),
    ]


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
@pytest.mark.parametrize(
    "exit_code",
    [CertifierExitCode.REJECTED, CertifierExitCode.INVALID_INPUT],
)
def test_complete_env_hub_job_dispatches_next_queued_version_on_rejected(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    tmp_path: Path,
    exit_code: CertifierExitCode,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reject-first",
    )
    queued_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reject-queued",
    )
    first_job = start_certification_job(first_version)
    rejection_cert = _certificate_document(
        first_version,
        status=CertificationOutcome.REJECTED.value,
        checks=[
            {
                "id": "C3",
                "status": "failed",
                "code": "vacuous_nop",
                "detail": "nop baseline passed",
            }
        ],
        environment_digest="",
        suite_digest="",
        public_suite_digest=None,
    )
    (tmp_path / "certificate.json").write_text(
        json.dumps(rejection_cert), encoding="utf-8"
    )

    with django_capture_on_commit_callbacks(execute=True):
        settled = complete_env_hub_job(first_job, tmp_path, exit_code=exit_code)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    first_version.refresh_from_db()
    queued_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert queued_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert queued_version.certification_job_id is not None
    assert queued_version.certification_job_id != first_job.id
    assert dispatch_spy == [
        (str(first_job.id), PLATFORM_CALLBACK_URL),
        (str(queued_version.certification_job_id), PLATFORM_CALLBACK_URL),
    ]


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_complete_env_hub_job_exit_3_retries_same_version_then_dispatches_queued(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-exit3")
    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="exit3-first",
    )
    queued_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="exit3-queued",
    )

    current_job = start_certification_job(first_version)
    seen_job_ids = {current_job.id}

    for expected_retry in range(1, MAX_EXIT_3_RETRIES + 1):
        with django_capture_on_commit_callbacks(execute=True):
            settled = complete_env_hub_job(
                current_job, None, exit_code=CertifierExitCode.UNMEASURED
            )
        assert settled.state == HostedHarnessJob.State.FAILED
        first_version.refresh_from_db()
        queued_version.refresh_from_db()
        assert (
            first_version.certification_status == EnvHubCertification.CERTIFYING.value
        )
        assert first_version.certification_job_id is not None
        assert first_version.certification_job_id not in seen_job_ids
        assert first_version.certification_report["retry_count"] == expected_retry
        assert queued_version.certification_status == EnvHubCertification.PENDING.value
        assert queued_version.certification_job_id is None
        seen_job_ids.add(first_version.certification_job_id)
        current_job = HostedHarnessJob.no_workspace_objects.get(
            id=first_version.certification_job_id
        )

    with django_capture_on_commit_callbacks(execute=True):
        settled_final = complete_env_hub_job(
            current_job, None, exit_code=CertifierExitCode.UNMEASURED
        )

    assert settled_final.state == HostedHarnessJob.State.FAILED
    assert (
        settled_final.failure["code"] == CertificationErrorCode.RETRIES_EXHAUSTED.value
    )
    first_version.refresh_from_db()
    queued_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert first_version.certification_report["retries_exhausted"] is True
    assert queued_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert queued_version.certification_job_id is not None
    assert queued_version.certification_job_id not in seen_job_ids
    assert dispatch_spy[-1] == (
        str(queued_version.certification_job_id),
        PLATFORM_CALLBACK_URL,
    )


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_complete_env_hub_job_dispatches_next_queued_version_on_canceled_and_superseded(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-cancel-superseded")
    base_time = timezone.now() - timedelta(minutes=20)

    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="cancel-first",
    )
    second_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="superseded-second",
    )
    third_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="deleted-third",
    )
    fourth_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="final-fourth",
    )
    for offset, candidate in enumerate(
        (first_version, second_version, third_version, fourth_version), start=1
    ):
        EnvHubVersion.no_workspace_objects.filter(id=candidate.id).update(
            created_at=base_time + timedelta(minutes=offset)
        )

    # 1. Canceled job dispatches second_version.
    first_job = start_certification_job(first_version)
    first_job.cancel_requested_at = timezone.now()
    first_job.save(update_fields=["cancel_requested_at", "updated_at"])

    with django_capture_on_commit_callbacks(execute=True):
        settled_canceled = complete_env_hub_job(
            first_job, None, exit_code=CertifierExitCode.CERTIFIED
        )

    assert settled_canceled.state == HostedHarnessJob.State.CANCELED
    first_version.refresh_from_db()
    second_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert second_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert second_version.certification_job_id is not None
    second_job = HostedHarnessJob.no_workspace_objects.get(
        id=second_version.certification_job_id
    )
    assert dispatch_spy[-1] == (str(second_job.id), PLATFORM_CALLBACK_URL)

    # 2. Superseded job (version already certified) dispatches third_version.
    EnvHubVersion.no_workspace_objects.filter(id=second_version.id).update(
        certification_status=EnvHubCertification.CERTIFIED.value,
        certified_at=timezone.now(),
        environment_digest=SAMPLE_ENV_DIGEST,
        suite_digest=SAMPLE_SUITE_DIGEST,
    )
    with django_capture_on_commit_callbacks(execute=True):
        settled_superseded = complete_env_hub_job(
            second_job, None, exit_code=CertifierExitCode.CERTIFIED
        )

    assert settled_superseded.state == HostedHarnessJob.State.FAILED
    third_version.refresh_from_db()
    assert third_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert third_version.certification_job_id is not None
    third_job = HostedHarnessJob.no_workspace_objects.get(
        id=third_version.certification_job_id
    )
    assert dispatch_spy[-1] == (str(third_job.id), PLATFORM_CALLBACK_URL)

    # 3. Missing/deleted version falls back to job metadata publisher_id and dispatches fourth_version.
    EnvHubVersion.all_objects.filter(id=third_version.id).update(deleted=True)
    with django_capture_on_commit_callbacks(execute=True):
        settled_deleted = complete_env_hub_job(
            third_job, None, exit_code=CertifierExitCode.CERTIFIED
        )

    assert settled_deleted.state == HostedHarnessJob.State.FAILED
    fourth_version.refresh_from_db()
    assert fourth_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert fourth_version.certification_job_id is not None
    assert dispatch_spy[-1] == (
        str(fourth_version.certification_job_id),
        PLATFORM_CALLBACK_URL,
    )


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_reconcile_env_hub_job_failure_dispatches_queued_on_failure_canceled_and_missing(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-reconcile")
    base_time = timezone.now() - timedelta(minutes=20)

    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reconcile-missing",
    )
    second_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reconcile-canceled",
    )
    third_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reconcile-deleted",
    )
    fourth_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="reconcile-next",
    )
    for offset, candidate in enumerate(
        (first_version, second_version, third_version, fourth_version), start=1
    ):
        EnvHubVersion.no_workspace_objects.filter(id=candidate.id).update(
            created_at=base_time + timedelta(minutes=offset)
        )

    # 1. Missing result / failure settles first_job -> dispatches second_version.
    first_job = start_certification_job(first_version)
    first_attempt = register_attempt(
        first_job.id,
        endpoint_base_url=PLATFORM_CALLBACK_URL,
        provider_ref="sbx-reconcile-missing",
    ).attempt
    first_attempt.terminal_stage = "completed"
    first_attempt.save(update_fields=["terminal_stage", "updated_at"])

    with django_capture_on_commit_callbacks(execute=True):
        settled_missing = record_cleanup(
            first_attempt.id,
            provider_ref="sbx-reconcile-missing",
            verified_absent=True,
        )

    assert settled_missing.state == HostedHarnessJob.State.FAILED
    first_version.refresh_from_db()
    second_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert second_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert second_version.certification_job_id is not None
    second_job = HostedHarnessJob.no_workspace_objects.get(
        id=second_version.certification_job_id
    )
    assert dispatch_spy[-1] == (str(second_job.id), PLATFORM_CALLBACK_URL)

    # 2. Canceled failure settles second_job -> dispatches third_version.
    second_attempt = register_attempt(
        second_job.id,
        endpoint_base_url=PLATFORM_CALLBACK_URL,
        provider_ref="sbx-reconcile-canceled",
    ).attempt
    second_job.cancel_requested_at = timezone.now()
    second_job.save(update_fields=["cancel_requested_at", "updated_at"])
    second_attempt.terminal_stage = "failed"
    second_attempt.save(update_fields=["terminal_stage", "updated_at"])

    with django_capture_on_commit_callbacks(execute=True):
        settled_canceled = record_cleanup(
            second_attempt.id,
            provider_ref="sbx-reconcile-canceled",
            verified_absent=True,
        )

    assert settled_canceled.state == HostedHarnessJob.State.CANCELED
    second_version.refresh_from_db()
    third_version.refresh_from_db()
    assert second_version.certification_status == EnvHubCertification.REJECTED.value
    assert third_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert third_version.certification_job_id is not None
    third_job = HostedHarnessJob.no_workspace_objects.get(
        id=third_version.certification_job_id
    )
    assert dispatch_spy[-1] == (str(third_job.id), PLATFORM_CALLBACK_URL)

    # 3. Missing/deleted version falls back to metadata publisher_id -> dispatches fourth_version.
    third_attempt = register_attempt(
        third_job.id,
        endpoint_base_url=PLATFORM_CALLBACK_URL,
        provider_ref="sbx-reconcile-deleted",
    ).attempt
    third_attempt.terminal_stage = "failed"
    third_attempt.save(update_fields=["terminal_stage", "updated_at"])
    EnvHubVersion.all_objects.filter(id=third_version.id).update(deleted=True)

    with django_capture_on_commit_callbacks(execute=True):
        settled_deleted = record_cleanup(
            third_attempt.id,
            provider_ref="sbx-reconcile-deleted",
            verified_absent=True,
        )

    assert settled_deleted.state == HostedHarnessJob.State.FAILED
    fourth_version.refresh_from_db()
    assert fourth_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert fourth_version.certification_job_id is not None
    assert dispatch_spy[-1] == (
        str(fourth_version.certification_job_id),
        PLATFORM_CALLBACK_URL,
    )


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_reconcile_isolation_unavailable_retries_same_version_then_dispatches_queued(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="queue-iso")
    first_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="iso-first",
    )
    queued_version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="iso-queued",
    )

    current_job = start_certification_job(first_version)
    seen_job_ids = {current_job.id}

    def _launch_with_isolation_unavailable(target_job: HostedHarnessJob) -> None:
        gateway, client = _gateway_with_sandbox(monkeypatch, provider_name="e2b")
        monkeypatch.setattr(
            client.sandbox.process,
            "execute_session_command",
            lambda _session_id, _request: (_ for _ in ()).throw(
                SandboxIsolationUnavailable("isolation marker missing")
            ),
        )
        monkeypatch.setattr(
            gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_spend",
            lambda *_args: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_usage",
            lambda *_args: None,
        )
        with django_capture_on_commit_callbacks(execute=True):
            gateway.launch(target_job, endpoint_base_url=PLATFORM_CALLBACK_URL)

    for expected_retry in range(1, MAX_EXIT_3_RETRIES + 1):
        _launch_with_isolation_unavailable(current_job)
        first_version.refresh_from_db()
        queued_version.refresh_from_db()
        assert (
            first_version.certification_status == EnvHubCertification.CERTIFYING.value
        )
        assert first_version.certification_job_id is not None
        assert first_version.certification_job_id not in seen_job_ids
        assert first_version.certification_report["retry_count"] == expected_retry
        assert queued_version.certification_status == EnvHubCertification.PENDING.value
        assert queued_version.certification_job_id is None
        seen_job_ids.add(first_version.certification_job_id)
        current_job = HostedHarnessJob.no_workspace_objects.get(
            id=first_version.certification_job_id
        )

    _launch_with_isolation_unavailable(current_job)
    first_version.refresh_from_db()
    queued_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert first_version.certification_report["retries_exhausted"] is True
    assert queued_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert queued_version.certification_job_id is not None
    assert queued_version.certification_job_id not in seen_job_ids
    assert dispatch_spy[-1] == (
        str(queued_version.certification_job_id),
        PLATFORM_CALLBACK_URL,
    )


# ---------------------------------------------------------------------------
# 7. E2E manual-certify auto-dispatch deferral (fail-closed)
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
)
def test_dispatch_certification_on_commit_dispatches_by_default_without_e2e_manual_certify(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    monkeypatch.delenv("ENV_TYPE", raising=False)
    assert not hasattr(settings, "ENV_HUB_E2E_MANUAL_CERTIFY")
    assert env_hub_certification._e2e_manual_certify_enabled() is False

    organization, workspace = org_and_workspace
    default_publisher = _create_publisher(organization, handle="manual-default-pub")
    default_version = _create_pending_version(
        publisher=default_publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="manual-default-env",
    )

    with django_capture_on_commit_callbacks(execute=True):
        dispatch_certification_on_commit(default_version.id)

    default_version.refresh_from_db()
    assert default_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert default_version.certification_job_id is not None
    assert dispatch_spy == [
        (str(default_version.certification_job_id), PLATFORM_CALLBACK_URL)
    ]

    explicit_false_publisher = _create_publisher(
        organization, handle="manual-false-pub"
    )
    explicit_false_version = _create_pending_version(
        publisher=explicit_false_publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="manual-false-env",
    )

    with (
        override_settings(
            ENV_HUB_E2E_MANUAL_CERTIFY=False,
            ENV_TYPE="test",
            CLOUD_DEPLOYMENT="",
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert env_hub_certification._e2e_manual_certify_enabled() is False
        dispatch_certification_on_commit(explicit_false_version.id)

    explicit_false_version.refresh_from_db()
    assert (
        explicit_false_version.certification_status
        == EnvHubCertification.CERTIFYING.value
    )
    assert explicit_false_version.certification_job_id is not None
    assert dispatch_spy[-1] == (
        str(explicit_false_version.certification_job_id),
        PLATFORM_CALLBACK_URL,
    )


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ENV_HUB_E2E_MANUAL_CERTIFY=True,
    ENV_TYPE="test",
    CLOUD_DEPLOYMENT="",
)
def test_dispatch_certification_on_commit_defers_when_e2e_manual_certify_enabled(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
) -> None:
    monkeypatch.delenv("ENV_TYPE", raising=False)
    assert env_hub_certification._e2e_manual_certify_enabled() is True
    with override_settings(ENV_TYPE="local"):
        assert env_hub_certification._e2e_manual_certify_enabled() is True

    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization, handle="manual-enabled-pub")
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="manual-enabled-env",
    )

    with (
        capture_logs() as version_logs,
        django_capture_on_commit_callbacks(execute=True),
    ):
        dispatch_certification_on_commit(version.id)

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.certification_job_id is None
    assert dispatch_spy == []
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    assert any(
        entry.get("event") == "env_hub_certification_auto_dispatch_deferred_e2e_manual"
        and entry.get("version_id") == str(version.id)
        for entry in version_logs
    )

    with (
        capture_logs() as publisher_logs,
        django_capture_on_commit_callbacks(execute=True),
    ):
        dispatch_certification_on_commit(publisher_id=publisher.id)

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.certification_job_id is None
    assert dispatch_spy == []
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    assert any(
        entry.get("event") == "env_hub_certification_auto_dispatch_deferred_e2e_manual"
        and entry.get("publisher_id") == str(publisher.id)
        for entry in publisher_logs
    )


@pytest.mark.parametrize(
    ("flag_value", "settings_env_type", "process_env_type", "cloud_deployment"),
    [
        (True, "production", None, ""),
        (True, "staging", None, ""),
        (True, "", None, ""),
        (True, "test", "prod", ""),
        (True, "test", "production", ""),
        (True, "local", "staging", ""),
        (True, "local", " Prod ", ""),
        (True, "test", None, "US"),
        (True, "test", None, "eu"),
        (True, "test", None, "DEV"),
        ("1", "test", None, ""),
        (1, "test", None, ""),
    ],
    ids=[
        "settings_env_production",
        "settings_env_staging",
        "settings_env_empty",
        "process_env_prod",
        "process_env_production",
        "process_env_staging",
        "process_env_prod_padded",
        "cloud_us",
        "cloud_eu",
        "cloud_dev",
        "flag_string_truthy",
        "flag_int_truthy",
    ],
)
def test_e2e_manual_certify_fail_closed_locks_do_not_skip_dispatch(
    org_and_workspace,
    release_archives,
    dispatch_spy,
    django_capture_on_commit_callbacks,
    monkeypatch,
    flag_value: Any,
    settings_env_type: str,
    process_env_type: str | None,
    cloud_deployment: str,
) -> None:
    if process_env_type is None:
        monkeypatch.delenv("ENV_TYPE", raising=False)
    else:
        monkeypatch.setenv("ENV_TYPE", process_env_type)

    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name=f"manual-locked-{uuid.uuid4().hex[:6]}",
    )

    with (
        override_settings(
            ENV_HUB_PRIVATE_PUBLISH=True,
            HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
            ENV_HUB_E2E_MANUAL_CERTIFY=flag_value,
            ENV_TYPE=settings_env_type,
            CLOUD_DEPLOYMENT=cloud_deployment,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert env_hub_certification._e2e_manual_certify_enabled() is False
        dispatch_certification_on_commit(version.id)

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFYING.value
    assert version.certification_job_id is not None
    assert dispatch_spy == [(str(version.certification_job_id), PLATFORM_CALLBACK_URL)]


def test_e2e_manual_certify_setting_defined_only_in_settings_e2e() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    production_settings_path = (
        repo_root / "futureagi" / "tfc" / "settings" / "settings.py"
    )
    production_source = production_settings_path.read_text(encoding="utf-8")
    assert "ENV_HUB_E2E_MANUAL_CERTIFY" not in production_source

    e2e_settings_path = repo_root / "e2e" / "stack" / "backend" / "settings_e2e.py"
    e2e_module = ast.parse(
        e2e_settings_path.read_text(encoding="utf-8"),
        filename=str(e2e_settings_path),
    )
    assignments = [
        node
        for node in e2e_module.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "ENV_HUB_E2E_MANUAL_CERTIFY"
            for target in node.targets
        )
    ]
    assert len(assignments) == 1

    compiled_expression = compile(
        ast.fix_missing_locations(ast.Expression(body=assignments[0].value)),
        str(e2e_settings_path),
        "eval",
    )

    def _evaluate(environ: dict[str, str]) -> Any:
        return eval(
            compiled_expression,
            {"__builtins__": {}},
            {"os": SimpleNamespace(environ=environ)},
        )

    for falsy_environ in (
        {},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": ""},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "false"},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "0"},
    ):
        assert _evaluate(falsy_environ) is False

    for truthy_environ in (
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "1"},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "true"},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": " True "},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "yes"},
        {"ENV_HUB_E2E_MANUAL_CERTIFY": "on"},
    ):
        assert _evaluate(truthy_environ) is True
