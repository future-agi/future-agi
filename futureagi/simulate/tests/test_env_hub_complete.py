"""Tests for complete_env_hub_job artifact verification, release registration, and caller-restricted proof engine."""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import tarfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from omega_hub.models import Publisher
from omega_hub.services import blocklist
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.services import (
    harness_designs,
    harness_releases,
    hosted_harness_gateway,
    rl_sessions,
)
from simulate.services.env_hub import certification as certification_service
from simulate.services.env_hub import preview as preview_service
from simulate.services.env_hub import publishing
from simulate.services.env_hub.certification import (
    ENV_HUB_CERTIFICATION_SCHEMA,
    ENV_HUB_JOB_RESULT_SCHEMA,
    CertificationErrorCode,
    CertificationOutcome,
    CertifierExitCode,
    complete_env_hub_job,
    env_hub_job_result_of,
    env_hub_job_settled,
    start_certification_job,
)
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_hosted_harness_gateway import _Daytona

pytestmark = pytest.mark.django_db

PLATFORM_CALLBACK_URL = "https://platform.test.futureagi.com"
TEMPLATE_BUILD_ID = "alk-hosted-build-42"
TEMPLATE_REFERENCE = f"alk-hosted:{TEMPLATE_BUILD_ID}"
FIXTURE_DIGEST = "sha256:" + ("f" * 64)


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


def _build_env_release_dir(
    target_dir: Path,
    *,
    name: str = "parcel_desk",
    source: str | None = harness_releases.ENV_PACKAGE_SOURCE,
    world_runtime: str = "env_package_world",
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
        "world_runtime": world_runtime,
    }
    if source is not None:
        fields["source"] = source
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


def _build_suite_release_dir(
    target_dir: Path,
    *,
    environment_digest: str,
    name: str = "parcel_desk_base",
    source: str | None = harness_releases.ENV_PACKAGE_SOURCE,
    proof_kind: str = "env_package_contrast_parity",
    scenarios: tuple[tuple[str, str], ...] = (
        ("train-000", "train"),
        ("test-000", "test"),
    ),
    derived_from: str | None = None,
    parent_digest: str | None = None,
    parity_matched: bool = True,
    known_failure_matched: bool = True,
    fixture_digest: str | None = FIXTURE_DIGEST,
) -> dict[str, Any]:
    scenario_entries: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    personas: list[dict[str, Any]] = []
    splits_map: dict[str, str] = {}

    for scenario_key, split in scenarios:
        folder = f"scenarios/{scenario_key}"
        scenario_entries.append(
            {
                "key": scenario_key,
                "origin": "base",
                "path": folder,
                "split": split,
            }
        )
        files[f"{folder}/scenario.json"] = json.dumps(
            {
                "id": scenario_key,
                "split": split,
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
        splits_map[scenario_key] = split

    if proof_kind == "env_package_contrast_parity":
        parity_proof: dict[str, Any] = {
            "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
            "parity_matched": parity_matched,
            "known_failure_matched": known_failure_matched,
        }
        if fixture_digest is not None:
            parity_proof["fixture_digest"] = fixture_digest
        proofs_doc: dict[str, Any] = {"parity_proof": parity_proof}
    elif proof_kind == "env_package_contrast_runtime":
        proofs_doc = {
            "runtime": {
                "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
                "scenarios": {key: {"holds": parity_matched} for key, _ in scenarios},
            }
        }
    elif proof_kind == "postgres":
        proofs_doc = {
            "runtime": {
                "engine": harness_releases.RUNTIME_ENGINE,
                "scenarios": {key: {"holds": True} for key, _ in scenarios},
            }
        }
    elif proof_kind == "benchmark_grader":
        proofs_doc = {
            "parity_proof": {
                "engine": "benchmark_grader",
                "parity_matched": True,
                "known_failure_matched": True,
                "fixture_digest": FIXTURE_DIGEST,
            }
        }
    else:
        raise ValueError(f"Unsupported proof_kind: {proof_kind}")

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
        "environment": {"digest": environment_digest},
        "scenarios": scenario_entries,
    }
    if source is not None:
        fields["source"] = source
    if derived_from is not None:
        fields["provenance"] = {"derived_from": derived_from}
    if parent_digest is not None:
        fields["parent"] = {"digest": parent_digest}

    return _write_sealed_manifest(target_dir, "suite.json", files, fields)


def _valid_preview(task_ids: tuple[str, ...] = ("train-000",)) -> dict[str, Any]:
    return {
        "tasks": [
            {
                "id": task_id,
                "title": f"Task {task_id}",
                "split": preview_service.PreviewSplit.TRAIN.value,
                "instruction": f"Reroute parcel for {task_id}.",
                "category": "logistics",
                "modalities": ["text", "tool"],
                "tools": ["find_parcel"],
            }
            for task_id in task_ids
        ]
    }


def _certificate_document(
    version: EnvHubVersion,
    *,
    environment_digest: str,
    suite_digest: str,
    public_suite_digest: str | None = None,
    status: str = CertificationOutcome.CERTIFIED.value,
    build_id: str | None = TEMPLATE_BUILD_ID,
    template: str | None = TEMPLATE_REFERENCE,
    package_name: str | None = None,
    package_version: str | None = None,
    package_digest: str | None = None,
    package_kind: str | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    releases: dict[str, str] = {
        "environment": environment_digest,
        "suite": suite_digest,
    }
    if public_suite_digest is not None:
        releases["public_suite"] = public_suite_digest
    alk_meta: dict[str, Any] = {"version": "0.4.0"}
    if build_id is not None:
        alk_meta["build_id"] = build_id
    if template is not None:
        alk_meta["template"] = template
    return {
        "schema_version": ENV_HUB_CERTIFICATION_SCHEMA,
        "package": {
            "name": (
                package_name
                if package_name is not None
                else f"@{version.entry.publisher.handle}/{version.entry.name}"
            ),
            "version": (
                package_version if package_version is not None else version.version
            ),
            "kind": (
                package_kind
                if package_kind is not None
                else str(version.packaging_kind)
            ),
            "digest": (
                package_digest if package_digest is not None else version.package_digest
            ),
        },
        "status": status,
        "checks": (
            checks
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
                    "detail": "2 of 2 tasks, 3 runs each",
                },
            ]
        ),
        "sample": {"checked": 2, "total": 2, "seed": version.package_digest},
        "releases": releases,
        "hosting": "hosted",
        "answer_exposure": str(version.answer_exposure),
        "alk": alk_meta,
    }


def _build_complete_output(
    output_dir: Path,
    version: EnvHubVersion,
    *,
    as_archives: bool = False,
    include_public_suite: bool = True,
    env_source: str | None = harness_releases.ENV_PACKAGE_SOURCE,
    suite_source: str | None = harness_releases.ENV_PACKAGE_SOURCE,
    public_suite_source: str | None = harness_releases.ENV_PACKAGE_SOURCE,
    proof_kind: str = "env_package_contrast_parity",
    public_derived_from_override: str | None = None,
    public_parent_digest: str | None = None,
    preview_doc: Mapping[str, Any] | None = None,
    write_preview_file: bool = True,
    certificate_overrides: Mapping[str, Any] | None = None,
    build_id: str | None = TEMPLATE_BUILD_ID,
    template: str | None = TEMPLATE_REFERENCE,
    scenarios: tuple[tuple[str, str], ...] = (
        ("train-000", "train"),
        ("test-000", "test"),
    ),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    staging = output_dir / "_staging" if as_archives else output_dir

    env_dir = staging / "environment"
    suite_dir = staging / "suite"
    env_manifest = _build_env_release_dir(env_dir, source=env_source)
    suite_manifest = _build_suite_release_dir(
        suite_dir,
        environment_digest=env_manifest["digest"],
        source=suite_source,
        proof_kind=proof_kind,
        scenarios=scenarios,
    )

    public_manifest: dict[str, Any] | None = None
    if include_public_suite:
        train_scenarios = tuple(
            (key, split) for key, split in scenarios if split == "train"
        )
        public_suite_dir = staging / "public_suite"
        public_manifest = _build_suite_release_dir(
            public_suite_dir,
            environment_digest=env_manifest["digest"],
            name="parcel_desk_public",
            source=public_suite_source,
            proof_kind=proof_kind,
            scenarios=train_scenarios,
            derived_from=(
                public_derived_from_override
                if public_derived_from_override is not None
                else suite_manifest["digest"]
            ),
            parent_digest=public_parent_digest,
        )

    if as_archives:
        (output_dir / "environment.tar.gz").write_bytes(_tar_directory(env_dir))
        (output_dir / "suite.tar.gz").write_bytes(_tar_directory(suite_dir))
        if public_manifest is not None:
            (output_dir / "public_suite.tar.gz").write_bytes(
                _tar_directory(staging / "public_suite")
            )
        import shutil

        shutil.rmtree(staging)

    resolved_preview = (
        dict(preview_doc)
        if preview_doc is not None
        else _valid_preview(tuple(key for key, split in scenarios if split == "train"))
    )
    if write_preview_file:
        (output_dir / "preview.json").write_text(
            json.dumps(resolved_preview, sort_keys=True), encoding="utf-8"
        )

    certificate = _certificate_document(
        version,
        environment_digest=env_manifest["digest"],
        suite_digest=suite_manifest["digest"],
        public_suite_digest=(
            public_manifest["digest"] if public_manifest is not None else None
        ),
        build_id=build_id,
        template=template,
    )
    if certificate_overrides:
        certificate.update(dict(certificate_overrides))
    (output_dir / "certificate.json").write_text(
        json.dumps(certificate, sort_keys=True), encoding="utf-8"
    )
    return env_manifest, suite_manifest, public_manifest


@pytest.fixture(autouse=True)
def release_archives(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", stored.__getitem__)
    return stored


@pytest.fixture
def org_and_workspace() -> tuple[Organization, Workspace]:
    organization = Organization.objects.create(
        name=f"EnvHubCompleteOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Complete Org",
    )
    workspace = Workspace.objects.create(
        name=f"Default-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=True,
    )
    return organization, workspace


def _create_publisher(
    organization: Organization | None,
    *,
    handle: str | None = None,
    kind: str = Publisher.Kind.ORGANIZATION,
    tier: str = Publisher.Tier.COMMUNITY,
) -> Publisher:
    resolved_handle = handle or f"pub-{uuid.uuid4().hex[:8]}"
    return Publisher.objects.create(
        handle=resolved_handle,
        kind=kind,
        owner_org=organization if kind == Publisher.Kind.ORGANIZATION else None,
        display_name=resolved_handle.title(),
        tier=tier,
    )


def _create_pending_version(
    *,
    publisher: Publisher,
    organization: Organization,
    workspace: Workspace | None,
    release_archives: dict[str, bytes],
    entry_name: str = "parcel-desk",
    version_str: str = "1.0.0",
    visibility: str = EnvHubVisibility.PRIVATE.value,
) -> EnvHubVersion:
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
        {"alk-env.toml": f'name = "@{publisher.handle}/{entry.name}"\n'.encode()}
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
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="enterprise",
        modalities=["text", "tool"],
        task_count=2,
        split_counts={"train": 1, "test": 1},
        certification_status=EnvHubCertification.PENDING.value,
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


def _create_system_ready_suite(
    release_archives: dict[str, bytes],
) -> HarnessSuiteRelease:
    """Create one genuine system ready suite (organization=None) so ready_suites() is non-empty."""
    env_digest = (
        "sha256:" + hashlib.sha256(f"ready-env-{uuid.uuid4().hex}".encode()).hexdigest()
    )
    suite_digest = (
        "sha256:"
        + hashlib.sha256(f"ready-suite-{uuid.uuid4().hex}".encode()).hexdigest()
    )
    env_key = f"harness-releases/system/environment/{env_digest.removeprefix('sha256:')}.tar.gz"
    suite_key = (
        f"harness-releases/system/suite/{suite_digest.removeprefix('sha256:')}.tar.gz"
    )
    scenarios = [
        {
            "key": f"t{index:02d}",
            "origin": "authored",
            "path": f"scenarios/t{index:02d}",
        }
        for index in range(20)
    ]
    release_archives[env_key] = _archive_bytes({"release.json": b"{}"})
    release_archives[suite_key] = _archive_bytes({"suite.json": b"{}"})
    with harness_releases.owned_by_organization(None):
        env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=env_digest,
            name=f"ready_env_{uuid.uuid4().hex[:6]}",
            object_key=env_key,
            manifest={"digest": env_digest},
            tools=[],
            policy={},
        )
        return HarnessSuiteRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            environment=env_release,
            digest=suite_digest,
            name=f"{env_release.name}_base",
            object_key=suite_key,
            manifest={"digest": suite_digest, "scenarios": scenarios},
            personas=[],
        )


def _gateway_with_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    *,
    exit_code: int = 0,
) -> tuple[HostedHarnessGateway, _Daytona]:
    client = _Daytona()
    client.name = "e2b"
    client.runtime_name = TEMPLATE_REFERENCE
    client.runtime_digest = TEMPLATE_BUILD_ID
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *_args, **_kwargs: SandboxCapacity(TEMPLATE_REFERENCE, 4, 8192, 20, 1),
    )
    monkeypatch.setattr(gateway, "inspect", lambda _attempt: {"exit_code": exit_code})
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_args, **_kwargs: None)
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
# 1. Happy paths: private (dir & tar.gz, contrast & postgres), test-only, gateway
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize("as_archives", [False, True])
@pytest.mark.parametrize(
    "proof_kind",
    ["env_package_contrast_parity", "env_package_contrast_runtime", "postgres"],
)
def test_complete_private_package_recomputes_registers_to_owner_and_publishes(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    as_archives: bool,
    proof_kind: str,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        visibility=EnvHubVisibility.PRIVATE.value,
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "result"
    env_manifest, suite_manifest, public_manifest = _build_complete_output(
        output_dir,
        version,
        as_archives=as_archives,
        include_public_suite=True,
        proof_kind=proof_kind,
    )
    assert public_manifest is not None

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert settled.failure is None
    assert env_hub_job_settled(settled) is True
    job_result = env_hub_job_result_of(settled)
    assert job_result is not None
    assert job_result["schema_version"] == ENV_HUB_JOB_RESULT_SCHEMA
    assert job_result["outcome"] == CertificationOutcome.CERTIFIED.value
    assert job_result["environment_digest"] == env_manifest["digest"]
    assert job_result["suite_digest"] == suite_manifest["digest"]
    assert job_result["public_suite_digest"] == public_manifest["digest"]

    version.refresh_from_db()
    version.entry.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.certified_at is not None
    assert version.published_at is not None
    assert version.entry.latest_version_id == version.id
    assert version.environment_digest == env_manifest["digest"]
    assert version.suite_digest == suite_manifest["digest"]
    assert version.preview == _valid_preview(("train-000",))

    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.public_suite_release is not None
    assert version.environment_release.organization_id == organization.id
    assert version.environment_release.workspace_id == workspace.id
    assert version.suite_release.organization_id == organization.id
    assert version.suite_release.workspace_id == workspace.id
    assert version.public_suite_release.organization_id == organization.id
    assert version.public_suite_release.workspace_id == workspace.id
    assert version.public_suite_release.parent_id is None
    assert version.environment_release.object_key in release_archives
    assert version.suite_release.object_key in release_archives
    assert version.public_suite_release.object_key in release_archives


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_complete_test_only_package_without_public_suite_succeeds(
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
    output_dir = tmp_path / "result"
    env_manifest, suite_manifest, public_manifest = _build_complete_output(
        output_dir,
        version,
        include_public_suite=False,
        scenarios=(("test-000", "test"),),
        preview_doc={"tasks": []},
    )
    assert public_manifest is None

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.environment_digest == env_manifest["digest"]
    assert version.suite_digest == suite_manifest["digest"]
    assert version.public_suite_release is None
    assert version.preview == {"tasks": []}


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_gateway_reconcile_completed_verifies_and_registers_releases(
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

    output_dir = tmp_path / "sandbox_result"
    env_manifest, suite_manifest, _ = _build_complete_output(output_dir, version)
    packed_result = _tar_directory(output_dir)
    client.sandbox.fs.serve_file = lambda path, _timeout: (
        packed_result if path == "/tmp/env-hub-result.tar.gz" else b""
    )

    settled = gateway.reconcile_completed(attempt)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert client.deleted is True
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.environment_digest == env_manifest["digest"]
    assert version.suite_digest == suite_manifest["digest"]
    assert version.published_at is not None


# ---------------------------------------------------------------------------
# 2. Community/public packages: never organization=None, ready_suites() unchanged
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_certified_community_package_never_creates_system_release_and_keeps_ready_suites_unchanged(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    publisher_org, _ = org_and_workspace
    existing_ready = _create_system_ready_suite(release_archives)
    ready_ids_before = [suite.id for suite in rl_sessions.ready_suites()]
    assert existing_ready.id in ready_ids_before

    publisher = _create_publisher(
        publisher_org,
        tier=Publisher.Tier.COMMUNITY,
    )
    version = _create_pending_version(
        publisher=publisher,
        organization=publisher_org,
        workspace=None,
        release_archives=release_archives,
        visibility=EnvHubVisibility.PUBLIC.value,
    )
    assert version.entry.owner_org is None
    assert version.entry.owner_workspace is None

    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "community_result"
    # Give the community suite 20 scenarios so it would qualify for ready_suites()
    # if it were ever mistakenly registered with organization=None.
    community_scenarios = tuple(
        (f"train-{index:02d}", "train") for index in range(14)
    ) + tuple((f"test-{index:02d}", "test") for index in range(6))
    _build_complete_output(output_dir, version, scenarios=community_scenarios)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    version.refresh_from_db()
    version.entry.refresh_from_db()

    # Community public version is certified, linked to publisher_org, and waits for human review.
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.certified_at is not None
    assert version.published_at is None
    assert version.entry.latest_version is None
    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.public_suite_release is not None
    assert version.environment_release.organization_id == publisher_org.id
    assert version.suite_release.organization_id == publisher_org.id
    assert version.public_suite_release.organization_id == publisher_org.id

    # No registered row for this package has organization=None, and ready_suites() is unchanged.
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=version.environment_digest, organization__isnull=True
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=version.suite_digest, organization__isnull=True
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=version.public_suite_release.digest, organization__isnull=True
    ).exists()
    assert [suite.id for suite in rl_sessions.ready_suites()] == ready_ids_before


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_certified_verified_public_package_publishes_via_publish_version_without_system_release(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    publisher_org, _ = org_and_workspace
    ready_ids_before = [suite.id for suite in rl_sessions.ready_suites()]
    publisher = _create_publisher(
        publisher_org,
        tier=Publisher.Tier.VERIFIED,
    )
    version = _create_pending_version(
        publisher=publisher,
        organization=publisher_org,
        workspace=None,
        release_archives=release_archives,
        visibility=EnvHubVisibility.PUBLIC.value,
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "verified_result"
    _build_complete_output(output_dir, version)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    version.refresh_from_db()
    version.entry.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.published_at is not None
    assert version.entry.latest_version_id == version.id
    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.environment_release.organization_id == publisher_org.id
    assert version.suite_release.organization_id == publisher_org.id
    assert [suite.id for suite in rl_sessions.ready_suites()] == ready_ids_before


# ---------------------------------------------------------------------------
# 3. Digest recomputation from bytes & release artifact integrity
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_missing_release_bytes_refused_even_when_certificate_lists_digests(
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
    output_dir = tmp_path / "bare_cert"
    output_dir.mkdir()
    (output_dir / "preview.json").write_text(
        json.dumps(_valid_preview()), encoding="utf-8"
    )
    (output_dir / "certificate.json").write_text(
        json.dumps(
            _certificate_document(
                version,
                environment_digest="sha256:" + ("a" * 64),
                suite_digest="sha256:" + ("b" * 64),
            )
        ),
        encoding="utf-8",
    )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert (
        settled.failure["code"]
        == CertificationErrorCode.RELEASE_ARTIFACTS_MISSING.value
    )
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None
    assert version.published_at is None
    assert version.environment_release is None
    assert version.suite_release is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize(
    "tamper_target",
    [
        "environment_digest",
        "suite_digest",
        "public_suite_digest",
        "env_file_bytes",
        "suite_file_bytes",
    ],
)
def test_tampered_digest_or_release_bytes_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    tamper_target: str,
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
    output_dir = tmp_path / f"tamper_{tamper_target}"
    env_manifest, suite_manifest, public_manifest = _build_complete_output(
        output_dir, version
    )
    assert public_manifest is not None

    cert_path = output_dir / "certificate.json"
    cert = json.loads(cert_path.read_text(encoding="utf-8"))
    if tamper_target == "environment_digest":
        cert["releases"]["environment"] = "sha256:" + ("0" * 64)
        cert_path.write_text(json.dumps(cert), encoding="utf-8")
    elif tamper_target == "suite_digest":
        cert["releases"]["suite"] = "sha256:" + ("0" * 64)
        cert_path.write_text(json.dumps(cert), encoding="utf-8")
    elif tamper_target == "public_suite_digest":
        cert["releases"]["public_suite"] = "sha256:" + ("0" * 64)
        cert_path.write_text(json.dumps(cert), encoding="utf-8")
    elif tamper_target == "env_file_bytes":
        (output_dir / "environment" / "policy.json").write_text(
            '{"rules": ["tampered"]}', encoding="utf-8"
        )
    elif tamper_target == "suite_file_bytes":
        (output_dir / "suite" / "scenarios" / "train-000" / "scenario.json").write_text(
            '{"tampered": true}', encoding="utf-8"
        )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert (
        settled.failure["code"] == CertificationErrorCode.RELEASE_DIGEST_MISMATCH.value
    )
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_manifest["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_manifest["digest"]
    ).exists()


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_public_suite_wrong_derived_from_or_parent_set_is_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)

    # Case 1: derived_from does not match full_suite_digest.
    version_a = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="bad-derived",
    )
    job_a = start_certification_job(version_a, dispatch=False)
    output_a = tmp_path / "bad_derived"
    env_a, suite_a, _ = _build_complete_output(
        output_a,
        version_a,
        public_derived_from_override="sha256:" + ("9" * 64),
    )

    settled_a = complete_env_hub_job(
        job_a, output_a, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled_a.state == HostedHarnessJob.State.FAILED
    assert (
        settled_a.failure["code"]
        == CertificationErrorCode.RELEASE_LINEAGE_INVALID.value
    )
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_a["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_a["digest"]
    ).exists()

    # Case 2: public suite sets `parent`, which exposes held-out splits.
    version_b = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="bad-parent",
    )
    job_b = start_certification_job(version_b, dispatch=False)
    output_b = tmp_path / "bad_parent"
    _build_complete_output(
        output_b,
        version_b,
        public_parent_digest="sha256:" + ("8" * 64),
    )

    settled_b = complete_env_hub_job(
        job_b, output_b, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled_b.state == HostedHarnessJob.State.FAILED
    assert (
        settled_b.failure["code"]
        == CertificationErrorCode.RELEASE_LINEAGE_INVALID.value
    )


# ---------------------------------------------------------------------------
# 4. Version and template identity checks
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize(
    "bad_field,expected_code",
    [
        ("wrong_name", CertificationErrorCode.RESULT_IDENTITY_MISMATCH),
        ("wrong_version", CertificationErrorCode.RESULT_IDENTITY_MISMATCH),
        ("wrong_digest", CertificationErrorCode.RESULT_IDENTITY_MISMATCH),
        ("missing_package", CertificationErrorCode.RESULT_IDENTITY_MISMATCH),
        ("wrong_build_id", CertificationErrorCode.RESULT_TEMPLATE_MISMATCH),
        ("missing_build_id", CertificationErrorCode.RESULT_TEMPLATE_MISMATCH),
        ("wrong_template", CertificationErrorCode.RESULT_TEMPLATE_MISMATCH),
        ("missing_alk", CertificationErrorCode.RESULT_TEMPLATE_MISMATCH),
    ],
)
def test_report_version_and_template_identity_mismatches_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    bad_field: str,
    expected_code: CertificationErrorCode,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name=f"ident-{bad_field.replace('_', '-')}",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / bad_field
    _build_complete_output(output_dir, version)

    cert_path = output_dir / "certificate.json"
    cert = json.loads(cert_path.read_text(encoding="utf-8"))
    if bad_field == "wrong_name":
        cert["package"]["name"] = "@other-org/wrong-env"
    elif bad_field == "wrong_version":
        cert["package"]["version"] = "9.9.9"
    elif bad_field == "wrong_digest":
        cert["package"]["digest"] = "sha256:" + ("0" * 64)
    elif bad_field == "missing_package":
        cert.pop("package", None)
    elif bad_field == "wrong_build_id":
        cert["alk"]["build_id"] = "alk-hosted-build-wrong"
    elif bad_field == "missing_build_id":
        cert["alk"].pop("build_id", None)
    elif bad_field == "wrong_template":
        cert["alk"]["template"] = "rogue-template:alk-hosted-build-42"
    elif bad_field == "missing_alk":
        cert.pop("alk", None)
    cert_path.write_text(json.dumps(cert), encoding="utf-8")

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == expected_code.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE="",
    ALK_E2B_TEMPLATE_BUILD_ID="",
)
def test_missing_expected_template_fails_closed(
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
    output_dir = tmp_path / "no_expected_template"
    _build_complete_output(output_dir, version)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert (
        settled.failure["code"] == CertificationErrorCode.RESULT_TEMPLATE_MISMATCH.value
    )
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value


# ---------------------------------------------------------------------------
# 5. Preview validation through preview.py
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize(
    "bad_preview_case",
    [
        "missing_preview",
        "test_split_card",
        "disallowed_key",
        "too_many_tasks",
        "exceeds_256kib",
        "held_out_task_id_masquerading_as_train",
    ],
)
def test_invalid_or_leaking_preview_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    bad_preview_case: str,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name=f"prev-{bad_preview_case[:20].replace('_', '-')}",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / bad_preview_case

    write_preview_file = bad_preview_case != "missing_preview"
    preview_doc: dict[str, Any] = _valid_preview()
    if bad_preview_case == "test_split_card":
        preview_doc["tasks"][0]["split"] = "test"
    elif bad_preview_case == "disallowed_key":
        preview_doc["tasks"][0]["private"] = {"answer": "secret"}
    elif bad_preview_case == "too_many_tasks":
        preview_doc = {
            "tasks": [
                {
                    "id": f"train-{index:03d}",
                    "title": f"Task {index}",
                    "split": "train",
                    "instruction": "Solve task.",
                    "category": "logistics",
                    "modalities": ["text"],
                    "tools": [],
                }
                for index in range(preview_service.MAX_PREVIEW_TASKS + 1)
            ]
        }
    elif bad_preview_case == "exceeds_256kib":
        preview_doc = {
            "tasks": [
                {
                    "id": f"train-{index:03d}",
                    "title": f"Task {index}",
                    "split": "train",
                    "instruction": "x" * preview_service.MAX_INSTRUCTION_CHARS,
                    "category": "logistics",
                    "modalities": ["text"],
                    "tools": [],
                }
                for index in range(40)
            ]
        }
        assert (
            preview_service.preview_json_bytes(preview_doc)
            > preview_service.MAX_PREVIEW_BYTES
        )
    elif bad_preview_case == "held_out_task_id_masquerading_as_train":
        preview_doc["tasks"][0]["id"] = "test-000"

    env_manifest, suite_manifest, _ = _build_complete_output(
        output_dir,
        version,
        preview_doc=preview_doc,
        write_preview_file=write_preview_file,
    )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == CertificationErrorCode.PREVIEW_INVALID.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_manifest["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_manifest["digest"]
    ).exists()


# ---------------------------------------------------------------------------
# 6. Refuse any environment or suite whose source != env_package
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize(
    "env_source,suite_source,public_suite_source,proof_kind",
    [
        (
            "public_benchmark",
            "env_package",
            "env_package",
            "env_package_contrast_parity",
        ),
        ("env_package", "public_benchmark", "env_package", "benchmark_grader"),
        (
            "public_benchmark",
            "public_benchmark",
            "public_benchmark",
            "benchmark_grader",
        ),
        (None, "env_package", "env_package", "postgres"),
        ("env_package", "custom_source", "env_package", "postgres"),
        (
            "env_package",
            "env_package",
            "public_benchmark",
            "env_package_contrast_parity",
        ),
    ],
)
def test_non_env_package_source_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    env_source: str | None,
    suite_source: str | None,
    public_suite_source: str | None,
    proof_kind: str,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name=f"src-{uuid.uuid4().hex[:8]}",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "bad_source"
    env_manifest, suite_manifest, _ = _build_complete_output(
        output_dir,
        version,
        env_source=env_source,
        suite_source=suite_source,
        public_suite_source=public_suite_source,
        proof_kind=proof_kind,
    )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert (
        settled.failure["code"] == CertificationErrorCode.RELEASE_SOURCE_INVALID.value
    )
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.certified_at is None
    assert version.published_at is None
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_manifest["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_manifest["digest"]
    ).exists()


# ---------------------------------------------------------------------------
# 7. Refuse organization=None in complete_env_hub_job and register_release
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_complete_refuses_when_publisher_has_no_organization(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
) -> None:
    organization, _ = org_and_workspace
    publisher = _create_publisher(organization, tier=Publisher.Tier.COMMUNITY)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=None,
        release_archives=release_archives,
        visibility=EnvHubVisibility.PUBLIC.value,
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "no_org"
    env_manifest, suite_manifest, _ = _build_complete_output(output_dir, version)

    # Simulate publisher erased/owner_org cleared before completion arrives.
    from django.utils import timezone

    Publisher.objects.filter(id=publisher.id).update(
        owner_org=None,
        erased_at=timezone.now(),
    )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] in {
        CertificationErrorCode.PUBLISHER_INACTIVE.value,
        CertificationErrorCode.ORGANIZATION_REQUIRED.value,
    }
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_manifest["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_manifest["digest"]
    ).exists()


def test_register_release_refuses_organization_none_with_env_package_proof(
    tmp_path: Path,
) -> None:
    env_dir = tmp_path / "environment"
    suite_dir = tmp_path / "suite"
    env_manifest = _build_env_release_dir(env_dir)
    _build_suite_release_dir(
        suite_dir,
        environment_digest=env_manifest["digest"],
        proof_kind="env_package_contrast_parity",
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases.register_release(
            env_dir,
            suite_dir,
            organization=None,
            allow_env_package_proof=True,
        )

    assert exc_info.value.code == "release_invalid"
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_manifest["digest"]
    ).exists()


# ---------------------------------------------------------------------------
# 8. Caller-restricted proof engine (env_package_contrast)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "proof_kind",
    ["env_package_contrast_parity", "env_package_contrast_runtime"],
)
def test_register_release_default_refuses_env_package_contrast_for_every_other_caller(
    org_and_workspace,
    tmp_path: Path,
    proof_kind: str,
) -> None:
    organization, workspace = org_and_workspace
    env_dir = tmp_path / "environment"
    suite_dir = tmp_path / "suite"
    env_manifest = _build_env_release_dir(env_dir)
    suite_manifest = _build_suite_release_dir(
        suite_dir,
        environment_digest=env_manifest["digest"],
        proof_kind=proof_kind,
    )

    # Signature enforces keyword-only parameter defaulting to False.
    signature = inspect.signature(harness_releases.register_release)
    param = signature.parameters["allow_env_package_proof"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is False

    # Direct register_release caller without opt-in is refused.
    with pytest.raises(HostedHarnessError) as direct_exc:
        harness_releases.register_release(
            env_dir,
            suite_dir,
            organization=organization,
            workspace=workspace,
        )
    assert direct_exc.value.code == "suite_runtime_unproved"

    # publishing.register_hub_release caller is refused.
    with pytest.raises(HostedHarnessError) as hub_exc:
        publishing.register_hub_release(
            env_dir,
            suite_dir,
            organization=organization,
            workspace=workspace,
        )
    assert hub_exc.value.code == "suite_runtime_unproved"

    # Design completion caller is refused.
    attempt_id = uuid.uuid4()
    (tmp_path / "result.json").write_text(
        json.dumps(
            {
                "attempt_id": str(attempt_id),
                "status": "completed",
                "environment": {"digest": env_manifest["digest"]},
                "suite": {"digest": suite_manifest["digest"]},
            }
        ),
        encoding="utf-8",
    )
    design_job = HostedHarnessJob(
        organization=organization,
        workspace=workspace,
        payload={"metadata": {"design": {}}},
    )
    with pytest.raises(HostedHarnessError) as design_exc:
        harness_designs._register(design_job, tmp_path, attempt_id)
    assert design_exc.value.code == "suite_runtime_unproved"


def test_register_release_refuses_unproved_or_public_benchmark_env_package_contrast(
    org_and_workspace,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace

    # Even with allow_env_package_proof=True, source="public_benchmark" cannot use env_package_contrast.
    env_dir = tmp_path / "pb_env"
    suite_dir = tmp_path / "pb_suite"
    env_manifest = _build_env_release_dir(env_dir, source="public_benchmark")
    _build_suite_release_dir(
        suite_dir,
        environment_digest=env_manifest["digest"],
        source="public_benchmark",
        proof_kind="env_package_contrast_parity",
    )
    with pytest.raises(HostedHarnessError) as pb_exc:
        harness_releases.register_release(
            env_dir,
            suite_dir,
            organization=organization,
            workspace=workspace,
            allow_env_package_proof=True,
        )
    assert pb_exc.value.code == "suite_runtime_unproved"

    # Failing parity_matched or known_failure_matched is refused even with allow_env_package_proof=True.
    env_dir_bad = tmp_path / "bad_env"
    suite_dir_bad = tmp_path / "bad_suite"
    env_manifest_bad = _build_env_release_dir(env_dir_bad)
    _build_suite_release_dir(
        suite_dir_bad,
        environment_digest=env_manifest_bad["digest"],
        proof_kind="env_package_contrast_parity",
        known_failure_matched=False,
    )
    with pytest.raises(HostedHarnessError) as bad_exc:
        harness_releases.register_release(
            env_dir_bad,
            suite_dir_bad,
            organization=organization,
            workspace=workspace,
            allow_env_package_proof=True,
        )
    assert bad_exc.value.code == "suite_runtime_unproved"


@pytest.mark.parametrize(
    "bad_fixture_digest",
    [None, "", "not-a-digest", "sha256:1234"],
)
def test_register_release_refuses_missing_or_invalid_env_package_fixture_digest(
    org_and_workspace,
    tmp_path: Path,
    bad_fixture_digest: str | None,
) -> None:
    organization, workspace = org_and_workspace
    env_dir = tmp_path / "env"
    suite_dir = tmp_path / "suite"
    env_manifest = _build_env_release_dir(env_dir)
    _build_suite_release_dir(
        suite_dir,
        environment_digest=env_manifest["digest"],
        proof_kind="env_package_contrast_parity",
        fixture_digest=bad_fixture_digest,
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases.register_release(
            env_dir,
            suite_dir,
            organization=organization,
            workspace=workspace,
            allow_env_package_proof=True,
        )

    assert exc_info.value.code == "suite_runtime_unproved"


def test_only_env_hub_certification_passes_allow_env_package_proof() -> None:
    """No production code outside env_hub/certification.py opts into env_package_contrast."""
    futureagi_root = Path(__file__).resolve().parents[2]
    assert futureagi_root.name == "futureagi"
    for expected_app in ("simulate", "omega_hub", "accounts", "tracer"):
        assert (futureagi_root / expected_app).is_dir()

    allowed_paths = {
        (futureagi_root / "simulate" / "services" / "harness_releases.py").resolve(),
        (
            futureagi_root / "simulate" / "services" / "env_hub" / "certification.py"
        ).resolve(),
    }
    skipped_dirs = {"tests", "__pycache__", ".git", ".venv", "venv", "node_modules"}
    scanned_count = 0
    found_allowed: set[Path] = set()
    offenders: list[str] = []
    for dirpath, dirnames, filenames in os.walk(futureagi_root):
        dirnames[:] = [name for name in dirnames if name not in skipped_dirs]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            scanned_count += 1
            py_file = Path(dirpath) / filename
            if b"allow_env_package_proof" not in py_file.read_bytes():
                continue
            resolved = py_file.resolve()
            if resolved in allowed_paths:
                found_allowed.add(resolved)
            else:
                offenders.append(str(py_file.relative_to(futureagi_root)))

    assert scanned_count > 100
    assert found_allowed == allowed_paths
    assert offenders == []


# ---------------------------------------------------------------------------
# 9. Idempotency, feature flag OFF, and BlockedDigest refusal
# ---------------------------------------------------------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_repeating_completion_is_idempotent_and_changes_nothing(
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
    output_dir = tmp_path / "idempotent"
    _build_complete_output(output_dir, version)

    first = complete_env_hub_job(job, output_dir, exit_code=CertifierExitCode.CERTIFIED)
    version.refresh_from_db()
    first_snapshot = (
        first.state,
        first.terminal_at,
        first.updated_at,
        version.certification_status,
        version.certified_at,
        version.published_at,
        version.updated_at,
        version.environment_release_id,
        version.suite_release_id,
        version.public_suite_release_id,
        version.environment_digest,
        version.suite_digest,
        version.preview,
        HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization=organization
        ).count(),
        HarnessSuiteRelease.no_workspace_objects.filter(
            organization=organization
        ).count(),
    )

    second = complete_env_hub_job(
        first, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )
    third = complete_env_hub_job(second, None, exit_code=CertifierExitCode.REJECTED)
    version.refresh_from_db()
    after_snapshot = (
        third.state,
        third.terminal_at,
        third.updated_at,
        version.certification_status,
        version.certified_at,
        version.published_at,
        version.updated_at,
        version.environment_release_id,
        version.suite_release_id,
        version.public_suite_release_id,
        version.environment_digest,
        version.suite_digest,
        version.preview,
        HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization=organization
        ).count(),
        HarnessSuiteRelease.no_workspace_objects.filter(
            organization=organization
        ).count(),
    )

    assert after_snapshot == first_snapshot


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_flag_off_and_blocked_release_digest_refuse_certification(
    org_and_workspace,
    release_archives,
    user,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)

    # Flag OFF refuses certification and registers nothing.
    version_flag = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="flag-off-env",
    )
    job_flag = start_certification_job(version_flag, dispatch=False)
    output_flag = tmp_path / "flag_off"
    env_flag, _, _ = _build_complete_output(output_flag, version_flag)

    with override_settings(ENV_HUB_PRIVATE_PUBLISH=False):
        settled_flag = complete_env_hub_job(
            job_flag, output_flag, exit_code=CertifierExitCode.CERTIFIED
        )
    assert settled_flag.state == HostedHarnessJob.State.FAILED
    assert (
        settled_flag.failure["code"]
        == CertificationErrorCode.PRIVATE_PUBLISH_DISABLED.value
    )
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_flag["digest"]
    ).exists()

    # Blocked sealed suite digest is refused.
    version_blocked = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="blocked-digest-env",
    )
    job_blocked = start_certification_job(version_blocked, dispatch=False)
    output_blocked = tmp_path / "blocked_digest"
    env_blocked, suite_blocked, _ = _build_complete_output(
        output_blocked, version_blocked
    )
    blocklist.add_bare(
        user,
        digest=suite_blocked["digest"],
        category="security issue",
        note="Blocked sealed suite release for certification test.",
    )

    settled_blocked = complete_env_hub_job(
        job_blocked, output_blocked, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled_blocked.state == HostedHarnessJob.State.FAILED
    assert (
        settled_blocked.failure["code"] == CertificationErrorCode.RELEASE_BLOCKED.value
    )
    assert not HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=env_blocked["digest"]
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        digest=suite_blocked["digest"]
    ).exists()


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_symlink_in_release_archive_is_refused(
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
        entry_name="symlink-escape",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "symlink_result"
    _build_complete_output(output_dir, version, as_archives=True)

    # Replace environment.tar.gz with an archive containing a symlink member.
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        sym = tarfile.TarInfo(name="escape.txt")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        archive.addfile(sym)
    (output_dir / "environment.tar.gz").write_bytes(buffer.getvalue())

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == CertificationErrorCode.RESULT_INVALID.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.environment_release is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_nested_release_archives_unpack_via_shared_extract_adaptation(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(certification_service, "_extract_tarball_safely")

    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name="shared-unpack",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "archive_result"
    _build_complete_output(output_dir, version, as_archives=True)

    observed_calls: list[tuple[str, int | None]] = []
    real_extract = hosted_harness_gateway._extract_adaptation

    def _spy_extract(
        body: bytes, directory: str, *, max_bytes: int | None = None
    ) -> bool:
        observed_calls.append((Path(directory).name, max_bytes))
        return real_extract(body, directory, max_bytes=max_bytes)

    monkeypatch.setattr(hosted_harness_gateway, "_extract_adaptation", _spy_extract)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert observed_calls == [
        ("environment", certification_service.ENV_HUB_RESULT_MAX_BYTES),
        ("suite", certification_service.ENV_HUB_RESULT_MAX_BYTES),
        ("public_suite", certification_service.ENV_HUB_RESULT_MAX_BYTES),
    ]


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
@pytest.mark.parametrize(
    "bad_archive_case",
    ["traversal", "corrupt", "oversized_unpacked", "oversized_file"],
)
def test_unsafe_or_corrupt_nested_release_archive_is_refused(
    org_and_workspace,
    release_archives,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_archive_case: str,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_publisher(organization)
    version = _create_pending_version(
        publisher=publisher,
        organization=organization,
        workspace=workspace,
        release_archives=release_archives,
        entry_name=f"bad-arch-{bad_archive_case[:12].replace('_', '-')}",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / f"bad_archive_{bad_archive_case}"
    _build_complete_output(output_dir, version, as_archives=True)

    target_archive = output_dir / "environment.tar.gz"
    if bad_archive_case == "traversal":
        target_archive.write_bytes(_archive_bytes({"../escape.txt": b"escape"}))
    elif bad_archive_case == "corrupt":
        target_archive.write_bytes(b"not-a-valid-gzip-tarball")
    elif bad_archive_case == "oversized_unpacked":
        target_archive.write_bytes(_archive_bytes({"bomb.txt": b"a" * 4096}))
        monkeypatch.setattr(certification_service, "ENV_HUB_RESULT_MAX_BYTES", 1024)
    elif bad_archive_case == "oversized_file":
        monkeypatch.setattr(certification_service, "ENV_HUB_RESULT_MAX_BYTES", 16)

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == CertificationErrorCode.RESULT_INVALID.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.environment_release is None


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_paired_dir_and_archive_and_withheld_preview_summary_succeed(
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
        entry_name="paired-withheld-ok",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "paired_ok"
    _build_complete_output(
        output_dir,
        version,
        as_archives=False,
        preview_doc={
            "tasks": [
                {
                    "id": "train-000",
                    "split": "train",
                    "title": "Sample train task",
                    "instruction": "Solve the task.",
                    "category": "general",
                    "modalities": ["text"],
                    "tools": ["find_parcel"],
                }
            ],
            "withheld": {
                "test_tasks": 1,
                "kinds": ["held-out tasks", "verifier code"],
                "answer_exposure": "public_upstream",
            },
        },
    )
    # Mirror ``alk env certify`` emitting both materialized dirs and paired tarballs.
    for dir_name, archive_name in (
        ("environment", "environment_release.tar.gz"),
        ("suite", "suite_release.tar.gz"),
        ("public_suite", "public_suite_release.tar.gz"),
    ):
        (output_dir / archive_name).write_bytes(_tar_directory(output_dir / dir_name))

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.COMPLETED, settled.failure
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.environment_release is not None
    assert version.suite_release is not None
    assert version.public_suite_release is not None
    assert "withheld" not in (version.preview or {})
    assert len((version.preview or {}).get("tasks") or []) == 1


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_invalid_withheld_summary_in_preview_is_refused(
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
        entry_name="bad-withheld-preview",
    )
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "bad_withheld"
    _build_complete_output(
        output_dir,
        version,
        as_archives=False,
        preview_doc={
            "tasks": [
                {
                    "id": "train-000",
                    "split": "train",
                    "title": "Sample train task",
                    "instruction": "Solve the task.",
                    "category": "general",
                    "modalities": ["text"],
                    "tools": ["find_parcel"],
                }
            ],
            "withheld": {
                "test_tasks": 1,
                "kinds": ["held-out tasks"],
                "answer_exposure": "public_upstream",
                "secret_answers": ["leaked"],
            },
        },
    )

    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )

    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == CertificationErrorCode.PREVIEW_INVALID.value
    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.REJECTED.value
    assert version.environment_release is None
