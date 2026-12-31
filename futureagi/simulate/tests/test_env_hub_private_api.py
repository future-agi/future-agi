"""Tests for R2 Private Environment Hub APIs, Flow B9 tenant isolation, and catalogue source filters."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import uuid
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from omega_hub.models import AuditEvent, EmailVerification, Publisher
from omega_hub.services import blocklist
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.serializers.harness_release import HarnessCatalogueListResponseSerializer
from simulate.services import harness_catalogue, harness_releases, harness_storage
from simulate.services.env_hub.publishing import (
    OFFICIAL_PUBLISHER_HANDLE,
    ensure_official_publisher,
    publish_version,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

CATALOGUE_URL = "/simulate/api/harness-releases/catalogue/"
PUBLISHERS_URL = "/simulate/api/hub/publishers/"
SQL_WRITE_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b",
    re.IGNORECASE,
)


def _submission_url(submission_id: uuid.UUID | str) -> str:
    return f"/simulate/api/hub/submissions/{submission_id}/"


def _pull_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/pull/"


def _fork_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/fork/"


def _moderate_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/moderate/"


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _tar_bytes(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member_path, payload in sorted(files.items()):
            info = tarfile.TarInfo(name=member_path)
            info.size = len(payload)
            info.mtime = 0
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _sealed_manifest_archive(
    manifest_filename: str,
    files: Mapping[str, bytes],
    manifest_fields: Mapping[str, Any],
) -> tuple[dict[str, Any], bytes]:
    file_records: list[dict[str, Any]] = []
    archive_files: dict[str, bytes] = {}
    for relative_path, content in sorted(files.items()):
        archive_files[relative_path] = content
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
    archive_files[manifest_filename] = json.dumps(document, sort_keys=True).encode(
        "utf-8"
    )
    return document, _tar_bytes(archive_files)


def _create_sealed_release_pair(
    *,
    organization: Organization | None,
    workspace: Workspace | None,
    name: str,
    archive_store: dict[str, bytes],
    source: str = harness_releases.ENV_PACKAGE_SOURCE,
    include_public_suite: bool = True,
    train_scenarios: tuple[str, ...] = ("train-001", "train-002"),
    test_scenarios: tuple[str, ...] = ("test-001",),
) -> tuple[
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HarnessSuiteRelease | None,
]:
    env_files = {
        "tools.json": json.dumps(
            [
                {
                    "name": "lookup_order",
                    "description": "Look up an order by id.",
                    "mutates_state": False,
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        ).encode("utf-8"),
        "policy.json": json.dumps({"rules": []}).encode("utf-8"),
    }
    env_fields: dict[str, Any] = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
    }
    # A manifest `world_runtime` marks a bench release; Postgres releases carry none.
    if source == harness_releases.ENV_PACKAGE_SOURCE:
        env_fields["world_runtime"] = "env_package_world"
    if source:
        env_fields["source"] = source
    env_manifest, env_archive = _sealed_manifest_archive(
        "release.json", env_files, env_fields
    )
    env_key = harness_releases._key(organization, "environment", env_manifest["digest"])
    archive_store[env_key] = env_archive

    with harness_releases.owned_by_organization(organization):
        env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=env_manifest["digest"],
            name=name,
            object_key=env_key,
            manifest=env_manifest,
            tools=json.loads(env_files["tools.json"]),
            policy=json.loads(env_files["policy.json"]),
        )

    def _make_suite(
        suite_name: str,
        scenario_specs: list[tuple[str, str]],
        *,
        derived_from: str | None = None,
    ) -> HarnessSuiteRelease:
        scenario_entries: list[dict[str, Any]] = []
        suite_files: dict[str, bytes] = {}
        personas: list[dict[str, Any]] = []
        splits_map: dict[str, str] = {}
        for scenario_key, split in scenario_specs:
            folder = f"scenarios/{scenario_key}"
            scenario_entries.append(
                {
                    "key": scenario_key,
                    "origin": "base",
                    "path": folder,
                    "split": split,
                }
            )
            suite_files[f"{folder}/scenario.json"] = json.dumps(
                {
                    "id": scenario_key,
                    "split": split,
                    "instruction": f"Complete {scenario_key}",
                }
            ).encode("utf-8")
            personas.append(
                {
                    "scenario_key": scenario_key,
                    "name": f"User {scenario_key}",
                    "situation": f"Solve {scenario_key}",
                }
            )
            splits_map[scenario_key] = split

        if source == harness_releases.ENV_PACKAGE_SOURCE:
            proofs_doc: dict[str, Any] = {
                "parity_proof": {
                    "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
                    "parity_matched": True,
                    "known_failure_matched": True,
                    "fixture_digest": _digest(f"fixture:{suite_name}"),
                }
            }
        else:
            proofs_doc = {
                "runtime": {
                    "engine": harness_releases.RUNTIME_ENGINE,
                    "scenarios": {key: {"holds": True} for key, _ in scenario_specs},
                }
            }

        suite_files["proofs.json"] = json.dumps(proofs_doc, sort_keys=True).encode(
            "utf-8"
        )
        suite_files["provision.json"] = json.dumps(
            {"personas": personas}, sort_keys=True
        ).encode("utf-8")
        suite_files["splits.json"] = json.dumps(
            {"splits": splits_map}, sort_keys=True
        ).encode("utf-8")

        suite_fields: dict[str, Any] = {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": suite_name,
            "environment": {"digest": env_release.digest},
            "scenarios": scenario_entries,
        }
        if source:
            suite_fields["source"] = source
        if derived_from is not None:
            suite_fields["provenance"] = {"derived_from": derived_from}

        suite_manifest, suite_archive = _sealed_manifest_archive(
            "suite.json", suite_files, suite_fields
        )
        suite_key = harness_releases._key(
            organization, "suite", suite_manifest["digest"]
        )
        archive_store[suite_key] = suite_archive

        with harness_releases.owned_by_organization(organization):
            return HarnessSuiteRelease.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                digest=suite_manifest["digest"],
                name=suite_name,
                environment=env_release,
                object_key=suite_key,
                manifest=suite_manifest,
                personas=personas,
                splits=splits_map,
            )

    full_specs = [(key, "train") for key in train_scenarios] + [
        (key, "test") for key in test_scenarios
    ]
    full_suite = _make_suite(f"{name}_base", full_specs)

    public_suite: HarnessSuiteRelease | None = None
    if include_public_suite and train_scenarios:
        public_specs = [(key, "train") for key in train_scenarios]
        public_suite = _make_suite(
            f"{name}_public",
            public_specs,
            derived_from=f"release:{full_suite.digest}",
        )

    return env_release, full_suite, public_suite


def _create_org_and_workspaces(
    prefix: str,
) -> tuple[Organization, Workspace, Workspace]:
    org = Organization.objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:6]}",
        display_name=f"{prefix} Org",
    )
    default_ws = Workspace.objects.create(
        organization=org,
        name="Default",
        is_default=True,
    )
    secondary_ws = Workspace.objects.create(
        organization=org,
        name="Secondary",
        is_default=False,
    )
    return org, default_ws, secondary_ws


def _create_publisher(
    organization: Organization,
    *,
    handle: str,
    tier: str = Publisher.Tier.COMMUNITY,
    display_name: str | None = None,
) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name=display_name or f"{handle.title()} Labs",
        tier=tier,
        website=f"https://{handle}.example.com",
    )


def _verify_email(user) -> None:
    EmailVerification.objects.update_or_create(
        user=user,
        defaults={
            "email": user.email,
            "method": EmailVerification.Method.LINK,
            "verified_at": timezone.now(),
        },
    )


def _create_hub_version_entry(
    *,
    publisher: Publisher,
    name: str,
    visibility: str = EnvHubVisibility.PRIVATE,
    owner_org: Organization | None = None,
    owner_workspace: Workspace | None = None,
    version: str = "1.0.0",
    title: str | None = None,
    summary: str = "Private RL environment.",
    status_value: str = EnvHubEntryStatus.LISTED,
    certification_status: str = EnvHubCertification.CERTIFIED,
    certification_report: dict[str, Any] | None = None,
    environment_release: HarnessEnvironmentRelease | None = None,
    suite_release: HarnessSuiteRelease | None = None,
    public_suite_release: HarnessSuiteRelease | None = None,
    split_counts: dict[str, int] | None = None,
    task_count: int | None = 3,
    publish: bool = True,
    package_digest: str | None = None,
    archive_sha256: str | None = None,
    object_key: str = "",
    domain: str = "logistics",
    modalities: list[str] | None = None,
) -> tuple[EnvHubEntry, EnvHubVersion]:
    entry, _ = EnvHubEntry.no_workspace_objects.get_or_create(
        publisher=publisher,
        name=name,
        defaults={
            "visibility": visibility,
            "owner_org": owner_org if visibility == EnvHubVisibility.PRIVATE else None,
            "owner_workspace": (
                owner_workspace if visibility == EnvHubVisibility.PRIVATE else None
            ),
            "title": title or name.replace("-", " ").title(),
            "summary": summary,
            "status": status_value,
        },
    )
    if entry.status != status_value:
        entry.status = status_value
        entry.save(update_fields=["status", "updated_at"])

    env_digest = (
        environment_release.digest
        if environment_release is not None
        else (
            _digest(f"env:{publisher.handle}:{name}:{version}")
            if certification_status == EnvHubCertification.CERTIFIED
            else ""
        )
    )
    suite_digest = (
        suite_release.digest
        if suite_release is not None
        else (
            _digest(f"suite:{publisher.handle}:{name}:{version}")
            if certification_status == EnvHubCertification.CERTIFIED
            else ""
        )
    )
    resolved_pkg_digest = (
        package_digest
        if package_digest is not None
        else _digest(f"pkg:{publisher.handle}:{name}:{version}")
    )
    resolved_archive_sha = (
        archive_sha256
        if archive_sha256 is not None
        else _digest(f"archive:{publisher.handle}:{name}:{version}")
    )

    hub_version = EnvHubVersion.no_workspace_objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        package_digest=resolved_pkg_digest,
        archive_sha256=resolved_archive_sha,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL,
        runtime_kind="env_package_world",
        license_spdx="Apache-2.0",
        license_notice="Licensed under Apache-2.0.",
        data_licenses=[],
        commercial_safe=True,
        byo_only=False,
        domain=domain,
        modalities=modalities if modalities is not None else ["text", "tools"],
        task_count=task_count,
        split_counts=(
            split_counts if split_counts is not None else {"train": 2, "test": 1}
        ),
        certification_status=certification_status,
        certification_report=certification_report,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=["tests/held/**"],
        preview={
            "tasks": [
                {
                    "id": "train-001",
                    "title": "Train task 1",
                    "split": "train",
                    "instruction": "Solve train-001.",
                    "category": "logistics",
                    "modalities": ["text"],
                    "tools": ["lookup_order"],
                }
            ]
        },
        environment_release=environment_release,
        suite_release=suite_release,
        public_suite_release=public_suite_release,
        environment_digest=env_digest,
        suite_digest=suite_digest,
        object_key=object_key,
        certified_at=(
            timezone.now()
            if certification_status == EnvHubCertification.CERTIFIED
            else None
        ),
        published_at=None,
    )
    if publish and entry.status in (
        EnvHubEntryStatus.LISTED,
        EnvHubEntryStatus.UNLISTED,
    ):
        publish_version(hub_version)
        entry.refresh_from_db()
        hub_version.refresh_from_db()
    return entry, hub_version


@pytest.fixture
def release_archive_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    store: dict[str, bytes] = {}

    def _upload(object_key: str, body: bytes) -> None:
        store[object_key] = body

    def _download(object_key: str) -> bytes:
        if object_key not in store:
            raise harness_releases._error(
                "release_archive_missing", "The release archive is missing.", 422
            )
        return store[object_key]

    monkeypatch.setattr(harness_releases, "upload_release_archive", _upload)
    monkeypatch.setattr(harness_releases, "download_release_archive", _download)
    monkeypatch.setattr(harness_releases, "_upload", _upload)
    monkeypatch.setattr(harness_releases, "_download", _download)
    return store


@pytest.fixture
def presign_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, timedelta]]:
    calls: list[tuple[str, timedelta]] = []

    def _fake_presign(key: str, *, expires: timedelta = timedelta(seconds=600)) -> str:
        calls.append((key, expires))
        return (
            f"https://signed.storage.test/{key}?expires={int(expires.total_seconds())}"
        )

    monkeypatch.setattr(harness_storage, "presigned_private_url", _fake_presign)
    return calls


# ---------------------------------------------------------------------------
# 1. Feature flag ENV_HUB_PRIVATE_PUBLISH OFF (404 on every new route + catalogue)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=False, ENV_HUB_PUBLIC_PUBLISH=False)
def test_flag_off_returns_404_on_all_new_hub_endpoints_and_hides_private_catalogue(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("FlagOffA")
    pub_a = _create_publisher(org_a, handle="flagofforg")
    env_rel, full_suite, pub_suite = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="flagoff_env",
        archive_store=release_archive_store,
    )
    _, version = _create_hub_version_entry(
        publisher=pub_a,
        name="flagoff-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=env_rel,
        suite_release=full_suite,
        public_suite_release=pub_suite,
    )
    admin_client = _admin_client(org_a, ws_a)

    assert admin_client.get(_submission_url(version.id)).status_code == 404
    assert (
        admin_client.post(
            _pull_url("flagofforg", "flagoff-env"), {}, format="json"
        ).status_code
        == 404
    )
    assert (
        admin_client.post(
            _fork_url("flagofforg", "flagoff-env"),
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY="flag-off-fork",
        ).status_code
        == 404
    )
    assert (
        admin_client.post(
            _moderate_url("flagofforg", "flagoff-env"),
            {"action": "unlist"},
            format="json",
        ).status_code
        == 404
    )
    assert (
        admin_client.post(
            PUBLISHERS_URL,
            {"handle": "newpub", "display_name": "New Pub"},
            format="json",
        ).status_code
        == 404
    )

    cat_resp = admin_client.get(CATALOGUE_URL, {"source": "organization"})
    assert cat_resp.status_code == 200, cat_resp.data
    assert cat_resp.data["features"] == {
        "private_registry": False,
        "community_hub": False,
        "benchmark_import": True,
    }
    assert cat_resp.data["results"] == []
    assert all(
        item.get("hub_ref") != "@flagofforg/flagoff-env"
        for item in admin_client.get(CATALOGUE_URL).data["results"]
    )


# ---------------------------------------------------------------------------
# 2. Flow B9: Tenant Isolation & Workspace Isolation
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_flow_b9_org_b_gets_identical_404_as_missing_on_every_endpoint(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("TenantA")
    org_b, ws_b, _ = _create_org_and_workspaces("TenantB")
    pub_a = _create_publisher(org_a, handle="orgalpha")
    _create_publisher(org_b, handle="orgbeta")

    env_rel, full_suite, pub_suite = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="alpha_secret",
        archive_store=release_archive_store,
    )
    _, version_a = _create_hub_version_entry(
        publisher=pub_a,
        name="alpha-secret",
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=env_rel,
        suite_release=full_suite,
        public_suite_release=pub_suite,
    )

    # Also test Org A's quarantined private entry: Org B must still get 404, never 410.
    _create_hub_version_entry(
        publisher=pub_a,
        name="alpha-quarantined",
        owner_org=org_a,
        owner_workspace=ws_a,
        status_value=EnvHubEntryStatus.QUARANTINED,
        publish=False,
    )

    client_b = _admin_client(org_b, ws_b)
    missing_uuid = uuid.uuid4()

    # 1. GET submissions/{id}/
    sub_cross = client_b.get(_submission_url(version_a.id))
    sub_missing = client_b.get(_submission_url(missing_uuid))
    assert sub_cross.status_code == status.HTTP_404_NOT_FOUND
    assert sub_missing.status_code == status.HTTP_404_NOT_FOUND
    assert sub_cross.json() == sub_missing.json()

    # 2. POST .../pull/ (listed AND quarantined)
    pull_cross = client_b.post(_pull_url("orgalpha", "alpha-secret"), {}, format="json")
    pull_quarantined = client_b.post(
        _pull_url("orgalpha", "alpha-quarantined"), {}, format="json"
    )
    pull_missing = client_b.post(
        _pull_url("no-such-org", "no-such-env"), {}, format="json"
    )
    assert pull_cross.status_code == status.HTTP_404_NOT_FOUND
    assert pull_quarantined.status_code == status.HTTP_404_NOT_FOUND
    assert pull_missing.status_code == status.HTTP_404_NOT_FOUND
    assert pull_cross.json() == pull_missing.json()
    assert pull_quarantined.json() == pull_missing.json()

    # 3. POST .../fork/
    fork_cross = client_b.post(
        _fork_url("orgalpha", "alpha-secret"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="b9-fork-cross",
    )
    fork_missing = client_b.post(
        _fork_url("no-such-org", "no-such-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="b9-fork-missing",
    )
    assert fork_cross.status_code == status.HTTP_404_NOT_FOUND
    assert fork_missing.status_code == status.HTTP_404_NOT_FOUND
    assert fork_cross.json() == fork_missing.json()

    # 4. POST .../moderate/ (both yank and unlist)
    for action_payload in (
        {"action": "unlist"},
        {"action": "yank", "version": "1.0.0", "reason": "attempt"},
    ):
        mod_cross = client_b.post(
            _moderate_url("orgalpha", "alpha-secret"),
            action_payload,
            format="json",
        )
        mod_missing = client_b.post(
            _moderate_url("no-such-org", "no-such-env"),
            action_payload,
            format="json",
        )
        assert mod_cross.status_code == status.HTTP_404_NOT_FOUND
        assert mod_missing.status_code == status.HTTP_404_NOT_FOUND
        assert mod_cross.json() == mod_missing.json()

    # 5. GET harness-releases/catalogue/?source=organization
    cat_b = client_b.get(CATALOGUE_URL, {"source": "organization"})
    assert cat_b.status_code == status.HTTP_200_OK
    assert cat_b.data["results"] == []


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_private_reads_filter_owner_org_and_workspace_in_sql(
    release_archive_store: dict[str, bytes],
    presign_spy: list[tuple[str, timedelta]],
) -> None:
    org_a, ws_default, ws_secondary = _create_org_and_workspaces("WsScope")
    pub_a = _create_publisher(org_a, handle="wsorg")

    env_def, suite_def, pub_def = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_default,
        name="ws_default_env",
        archive_store=release_archive_store,
    )
    _, ver_def = _create_hub_version_entry(
        publisher=pub_a,
        name="ws-default-env",
        owner_org=org_a,
        owner_workspace=ws_default,
        environment_release=env_def,
        suite_release=suite_def,
        public_suite_release=pub_def,
    )

    env_sec, suite_sec, pub_sec = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_secondary,
        name="ws_secondary_env",
        archive_store=release_archive_store,
    )
    _, ver_sec = _create_hub_version_entry(
        publisher=pub_a,
        name="ws-secondary-env",
        owner_org=org_a,
        owner_workspace=ws_secondary,
        environment_release=env_sec,
        suite_release=suite_sec,
        public_suite_release=pub_sec,
    )

    env_null, suite_null, pub_null = _create_sealed_release_pair(
        organization=org_a,
        workspace=None,
        name="ws_orgwide_env",
        archive_store=release_archive_store,
    )
    _, ver_null = _create_hub_version_entry(
        publisher=pub_a,
        name="ws-orgwide-env",
        owner_org=org_a,
        owner_workspace=None,
        environment_release=env_null,
        suite_release=suite_null,
        public_suite_release=pub_null,
    )

    client_default = _admin_client(org_a, ws_default)
    client_secondary = _admin_client(org_a, ws_secondary)

    # Default workspace sees its own + null workspace, NOT secondary workspace
    with CaptureQueriesContext(connection) as captured:
        cat_default = client_default.get(CATALOGUE_URL, {"source": "organization"})
    assert cat_default.status_code == 200
    default_refs = {item["hub_ref"] for item in cat_default.data["results"]}
    assert default_refs == {"@wsorg/ws-default-env", "@wsorg/ws-orgwide-env"}

    private_hub_sql = [
        q["sql"].lower()
        for q in captured.captured_queries
        if "simulate_env_hub_entry" in q["sql"].lower()
        and "'private'" in q["sql"].lower()
    ]
    assert len(private_hub_sql) == 1
    assert "owner_org_id" in private_hub_sql[0]
    assert "owner_workspace_id" in private_hub_sql[0]

    # Secondary workspace sees ONLY secondary workspace entry (not default, not null)
    cat_secondary = client_secondary.get(CATALOGUE_URL, {"source": "organization"})
    assert cat_secondary.status_code == 200
    secondary_refs = {item["hub_ref"] for item in cat_secondary.data["results"]}
    assert secondary_refs == {"@wsorg/ws-secondary-env"}

    # Cross-workspace submission/pull/moderate return exact same 404 as missing
    missing_pull = client_secondary.post(
        _pull_url("wsorg", "does-not-exist"), {}, format="json"
    )
    ws_pull = client_secondary.post(
        _pull_url("wsorg", "ws-default-env"), {}, format="json"
    )
    assert ws_pull.status_code == 404
    assert ws_pull.json() == missing_pull.json()

    assert client_secondary.get(_submission_url(ver_def.id)).status_code == 404
    assert client_default.get(_submission_url(ver_sec.id)).status_code == 404
    assert client_default.get(_submission_url(ver_null.id)).status_code == 200
    assert client_secondary.get(_submission_url(ver_null.id)).status_code == 404
    assert (
        client_secondary.post(
            _pull_url("wsorg", "ws-secondary-env"), {}, format="json"
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# 3. GET submissions/{id}/ (S1-S10 & C1-C8 structured state, null not 0, publisher-only)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_submission_status_returns_structured_s1_s10_and_c1_c8_states() -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("SubStatus")
    pub_a = _create_publisher(org_a, handle="suborg")
    admin_client = _admin_client(org_a, ws_a)
    member_client = _member_client(org_a, ws_a)

    static_checks = [
        {"id": f"S{idx}", "status": "passed", "detail": f"Static S{idx} ok"}
        for idx in range(1, 11)
        if idx != 7
    ] + [{"id": "S7", "status": "skipped", "detail": "Skipped for private submission."}]

    # A. Pending submission: S1-S10 passed/not_checked, C1-C8 waiting, unmeasured is null
    _, pending_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="pending-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        certification_status=EnvHubCertification.PENDING,
        certification_report={
            "static_checks": static_checks,
            "stripped_files": ["proofs.json"],
            "warnings": ["Wheel foo has unlisted license."],
        },
        publish=False,
    )

    with CaptureQueriesContext(connection) as read_queries:
        pending_resp = admin_client.get(_submission_url(pending_ver.id))
    assert pending_resp.status_code == status.HTTP_200_OK, pending_resp.json()
    assert not any(
        SQL_WRITE_PATTERN.search(q["sql"]) for q in read_queries.captured_queries
    )

    body = pending_resp.json()
    assert body["id"] == str(pending_ver.id)
    assert body["ref"] == "@suborg/pending-env"
    assert body["certification_status"] == EnvHubCertification.PENDING.value
    assert body["features"] == {"private_registry": True, "community_hub": False}
    assert body["sample"] == {"checked": None, "total": None}
    assert body["failure"] is None
    assert body["stripped_files"] == ["proofs.json"]
    assert body["warnings"] == ["Wheel foo has unlisted license."]
    assert [c["id"] for c in body["static_checks"]] == [f"S{i}" for i in range(1, 11)]
    assert [c["id"] for c in body["certification_checks"]] == [
        f"C{i}" for i in range(1, 9)
    ]
    s7 = next(c for c in body["static_checks"] if c["id"] == "S7")
    assert s7["status"] == "not_checked"
    for c_check in body["certification_checks"]:
        assert c_check["status"] == "waiting"
        assert c_check["checked"] is None
        assert c_check["total"] is None
        assert c_check["reason"] is None
        assert c_check["fix"] is None

    # Non-admin member in same org cannot view publisher-only submission status
    member_resp = member_client.get(_submission_url(pending_ver.id))
    assert member_resp.status_code == status.HTTP_403_FORBIDDEN

    # B. Rejected submission: failed check carries reason and fix, unmeasured checks are null
    _, rejected_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="rejected-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        certification_status=EnvHubCertification.REJECTED,
        certification_report={
            "static_checks": static_checks,
            "checks": [
                {"id": "C1", "status": "passed", "code": "", "detail": "tools ok"},
                {
                    "id": "C2",
                    "status": "failed",
                    "code": "reference_fails",
                    "detail": "Reference failed on 2 of 10 tasks.",
                },
                {
                    "id": "C5",
                    "status": "not_checked",
                    "code": "",
                    "detail": "Short answers could not be checked.",
                },
            ],
            "sample": {"checked": 10, "total": 25},
            "failure": {
                "code": "reference_fails",
                "message": "Reference failed on 2 of 10 tasks.",
            },
        },
        publish=False,
    )
    rej_resp = admin_client.get(_submission_url(rejected_ver.id))
    assert rej_resp.status_code == status.HTTP_200_OK
    rej = rej_resp.json()
    assert rej["certification_status"] == EnvHubCertification.REJECTED.value
    assert rej["sample"] == {"checked": 10, "total": 25}
    assert rej["failure"]["code"] == "reference_fails"
    assert "Reference failed" in rej["failure"]["reason"]
    assert rej["failure"]["fix"]
    c2 = next(c for c in rej["certification_checks"] if c["id"] == "C2")
    assert c2["status"] == "failed"
    assert "Reference failed" in c2["reason"]
    assert c2["fix"]
    assert c2["checked"] == 10
    assert c2["total"] == 25
    c5 = next(c for c in rej["certification_checks"] if c["id"] == "C5")
    assert c5["status"] == "not_checked"
    assert c5["checked"] is None
    assert c5["total"] is None
    c8 = next(c for c in rej["certification_checks"] if c["id"] == "C8")
    assert c8["status"] == "not_checked"
    assert c8["checked"] is None
    assert c8["total"] is None

    # C. Certified submission: C1-C8 passed, sample measured, digests populated, failure is None
    _, cert_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="certified-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        certification_status=EnvHubCertification.CERTIFIED,
        certification_report={
            "static_checks": static_checks,
            "checks": [
                {
                    "id": f"C{idx}",
                    "status": "passed",
                    "code": "",
                    "detail": f"C{idx} ok",
                }
                for idx in range(1, 9)
            ],
            "sample": {"checked": 200, "total": 500},
        },
        publish=True,
    )
    cert_resp = admin_client.get(_submission_url(cert_ver.id))
    assert cert_resp.status_code == status.HTTP_200_OK
    cert_body = cert_resp.json()
    assert cert_body["certification_status"] == EnvHubCertification.CERTIFIED.value
    assert cert_body["failure"] is None
    assert cert_body["sample"] == {"checked": 200, "total": 500}
    assert all(c["status"] == "passed" for c in cert_body["certification_checks"])
    assert cert_body["digests"]["environment_digest"] == cert_ver.environment_digest
    assert cert_body["digests"]["suite_digest"] == cert_ver.suite_digest

    # D. Unauthenticated requests get 401 across all private endpoints when flag is ON
    anon = APIClient()
    assert (
        anon.get(_submission_url(cert_ver.id)).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        anon.post(_pull_url("suborg", "certified-env"), {}, format="json").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        anon.post(
            _fork_url("suborg", "certified-env"),
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY="anon-fork",
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        anon.post(
            _moderate_url("suborg", "certified-env"),
            {"action": "unlist"},
            format="json",
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        anon.post(
            PUBLISHERS_URL,
            {"handle": "anonpub", "display_name": "Anon Pub"},
            format="json",
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )


# ---------------------------------------------------------------------------
# 4. POST .../pull/ (10-min signed URLs, train-only suite, 409 evaluation_only,
#    yanked pin warning, 410 quarantined/removed/blocked, org API key & viewer)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_pull_returns_ten_minute_signed_urls_for_train_only_suite(
    release_archive_store: dict[str, bytes],
    presign_spy: list[tuple[str, timedelta]],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("PullOrg")
    pub_a = _create_publisher(org_a, handle="pullorg")
    env_rel, full_suite, pub_suite = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="pullable_env",
        archive_store=release_archive_store,
    )
    assert pub_suite is not None
    raw_package_key = f"harness-releases/{org_a.id}/env-hub-packages/raw-secret.tar.gz"
    _, ver = _create_hub_version_entry(
        publisher=pub_a,
        name="pullable-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=env_rel,
        suite_release=full_suite,
        public_suite_release=pub_suite,
        object_key=raw_package_key,
    )

    # Signed-in member and workspace viewer can pull
    for client in (_member_client(org_a, ws_a), _viewer_client(org_a, ws_a)):
        presign_spy.clear()
        resp = client.post(_pull_url("pullorg", "pullable-env"), {}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        data = resp.json()
        assert data["ref"] == "@pullorg/pullable-env"
        assert data["version"] == "1.0.0"
        assert data["expires_in"] == 600
        assert data["expires_at"]
        assert data["yanked"] is False
        assert data["yanked_reason"] == ""
        assert data["warning"] is None
        assert data["digests"]["environment_digest"] == env_rel.digest
        assert data["digests"]["suite_digest"] == pub_suite.digest
        assert data["digests"]["suite_digest"] != full_suite.digest
        assert data["digests"]["package_digest"] == ver.package_digest
        assert data["digests"]["archive_sha256"] == ver.archive_sha256

        # CRITICAL: signed ONLY environment_release and public_suite_release, NEVER full_suite or raw package
        assert presign_spy == [
            (env_rel.object_key, timedelta(seconds=600)),
            (pub_suite.object_key, timedelta(seconds=600)),
        ]
        assert full_suite.object_key not in data["urls"]["suite"]
        assert raw_package_key not in data["urls"]["environment"]
        assert raw_package_key not in data["urls"]["suite"]

    # Org API key can also pull
    admin_user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="pull-apikey",
    )
    api_key = OrgApiKey.objects.create(
        organization=org_a,
        workspace=ws_a,
        user=admin_user,
        type="user",
        name="pull-key",
        enabled=True,
    )
    key_client = APIClient()
    key_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    key_resp = key_client.post(_pull_url("@pullorg", "pullable-env"), {}, format="json")
    assert key_resp.status_code == status.HTTP_200_OK
    assert key_resp.json()["expires_in"] == 600


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_pull_evaluation_only_quarantined_blocked_and_yanked_pin(
    release_archive_store: dict[str, bytes],
    presign_spy: list[tuple[str, timedelta]],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("PullEdge")
    pub_a = _create_publisher(org_a, handle="pulledge")
    admin_client = _admin_client(org_a, ws_a)

    # 1. Test-only environment (no public_suite_release) -> 409 evaluation_only
    eval_env, eval_suite, _ = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="eval_only_env",
        archive_store=release_archive_store,
        include_public_suite=False,
        train_scenarios=(),
        test_scenarios=("test-001", "test-002"),
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="eval-only-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=eval_env,
        suite_release=eval_suite,
        public_suite_release=None,
        split_counts={"train": 0, "test": 2},
        task_count=2,
    )
    eval_resp = admin_client.post(
        _pull_url("pulledge", "eval-only-env"), {}, format="json"
    )
    assert eval_resp.status_code == status.HTTP_409_CONFLICT
    assert eval_resp.json()["code"] == "evaluation_only"
    assert presign_spy == []

    # 2. Quarantined public entry -> 410 with category, never private note
    _create_hub_version_entry(
        publisher=pub_a,
        name="quarantined-pub",
        visibility=EnvHubVisibility.PUBLIC,
        status_value=EnvHubEntryStatus.QUARANTINED,
        publish=False,
    )
    q_resp = admin_client.post(
        _pull_url("pulledge", "quarantined-pub"), {}, format="json"
    )
    assert q_resp.status_code == status.HTTP_410_GONE
    assert q_resp.json()["category"] == EnvHubEntryStatus.QUARANTINED.value

    # 3. Blocked digest -> 410 package_blocked
    blk_env, blk_suite, blk_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="blocked_env",
        archive_store=release_archive_store,
    )
    _, blk_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="blocked-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=blk_env,
        suite_release=blk_suite,
        public_suite_release=blk_pub,
    )
    admin_user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="blk-admin",
    )
    blocklist.add_bare(
        admin_user,
        digest=blk_ver.package_digest,
        category="security issue",
        note="SUPER_SECRET_INTERNAL_MOD_NOTE",
    )
    blk_resp = admin_client.post(
        _pull_url("pulledge", "blocked-env"), {}, format="json"
    )
    assert blk_resp.status_code == status.HTTP_410_GONE
    assert blk_resp.json()["code"] == "package_blocked"
    assert "SUPER_SECRET_INTERNAL_MOD_NOTE" not in json.dumps(blk_resp.json())

    # 4. Yanked version resolves when explicitly pinned with warning
    y_env, y_suite, y_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="yanked_pull_env",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="yanked-pull-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        version="1.0.0",
        environment_release=y_env,
        suite_release=y_suite,
        public_suite_release=y_pub,
    )
    yank_mod = admin_client.post(
        _moderate_url("pulledge", "yanked-pull-env"),
        {"action": "yank", "version": "1.0.0", "reason": "Use 1.1.0 instead"},
        format="json",
    )
    assert yank_mod.status_code == status.HTTP_200_OK

    # Unpinned pull fails (no non-yanked version left), pinned pull succeeds with warning
    unpinned = admin_client.post(
        _pull_url("pulledge", "yanked-pull-env"), {}, format="json"
    )
    assert unpinned.status_code == status.HTTP_404_NOT_FOUND

    pinned = admin_client.post(
        _pull_url("pulledge", "yanked-pull-env"),
        {"version": "1.0.0"},
        format="json",
    )
    assert pinned.status_code == status.HTTP_200_OK, pinned.json()
    assert pinned.json()["yanked"] is True
    assert pinned.json()["yanked_reason"] == "Use 1.1.0 instead"
    assert pinned.json()["warning"]


# ---------------------------------------------------------------------------
# 5. POST .../fork/ (Idempotency-Key required + replay, same digests,
#    cross-org public-suite-only vs same-org full-suite, parent_version, viewer denied)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_fork_cross_org_registers_public_suite_only_with_idempotency_and_parent(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("ForkSource")
    org_b, ws_b, _ = _create_org_and_workspaces("ForkCaller")
    pub_a = _create_publisher(org_a, handle="upstreamorg")
    pub_b = _create_publisher(org_b, handle="callerorg")

    env_rel, full_suite, pub_suite = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="upstream_env",
        archive_store=release_archive_store,
        source=harness_releases.ENV_PACKAGE_SOURCE,
    )
    assert pub_suite is not None
    assert full_suite.digest != pub_suite.digest

    _, source_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="upstream-env",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=env_rel,
        suite_release=full_suite,
        public_suite_release=pub_suite,
        split_counts={"train": 2, "test": 1},
        task_count=3,
        object_key=f"harness-releases/{org_a.id}/env-hub-packages/withheld.tar.gz",
    )

    # Viewer is refused
    viewer_b = _viewer_client(org_b, ws_b)
    viewer_resp = viewer_b.post(
        _fork_url("upstreamorg", "upstream-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="viewer-fork",
    )
    assert viewer_resp.status_code == status.HTTP_403_FORBIDDEN

    # Missing Idempotency-Key header is refused with 400
    member_b = _member_client(org_b, ws_b)
    no_key_resp = member_b.post(
        _fork_url("upstreamorg", "upstream-env"), {}, format="json"
    )
    assert no_key_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert no_key_resp.json()["code"] == "idempotency_key_required"

    # Org member forks with Idempotency-Key -> 201 Created
    first_resp = member_b.post(
        _fork_url("upstreamorg", "upstream-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="fork-idem-1",
    )
    assert first_resp.status_code == status.HTTP_201_CREATED, first_resp.json()
    first = first_resp.json()
    assert first["created"] is True
    assert first["ref"] == "@callerorg/upstream-env"
    assert first["visibility"] == EnvHubVisibility.PRIVATE.value
    assert first["parent_version_id"] == str(source_ver.id)
    assert first["forked_from"]["ref"] == "@upstreamorg/upstream-env"
    assert first["digests"]["environment_digest"] == env_rel.digest
    assert first["digests"]["suite_digest"] == pub_suite.digest
    assert first["digests"]["suite_digest"] != full_suite.digest

    # Verify DB rows for Org B: ONLY public train-only suite registered, NEVER held-out full suite!
    forked_ver = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "environment_release", "suite_release", "public_suite_release"
    ).get(id=first["version_id"])
    assert forked_ver.parent_version_id == source_ver.id
    assert forked_ver.published_at is not None
    assert forked_ver.entry.latest_version_id == forked_ver.id
    assert forked_ver.entry.owner_org_id == org_b.id
    assert forked_ver.entry.owner_workspace_id == ws_b.id
    assert forked_ver.entry.publisher_id == pub_b.id
    assert forked_ver.object_key == ""
    assert forked_ver.withheld_globs == []
    assert forked_ver.split_counts == {"train": 2, "test": 0}
    assert forked_ver.environment_release is not None
    assert forked_ver.environment_release.organization_id == org_b.id
    assert forked_ver.environment_release.workspace_id == ws_b.id
    assert forked_ver.environment_release.digest == env_rel.digest
    assert forked_ver.suite_release is not None
    assert forked_ver.suite_release.organization_id == org_b.id
    assert forked_ver.suite_release.digest == pub_suite.digest
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        organization=org_b, digest=full_suite.digest
    ).exists()

    # Replaying the exact same Idempotency-Key returns the same forked version without duplicating rows
    replay_resp = member_b.post(
        _fork_url("upstreamorg", "upstream-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="fork-idem-1",
    )
    assert replay_resp.status_code == status.HTTP_200_OK, replay_resp.json()
    replay = replay_resp.json()
    assert replay["created"] is False
    assert replay["entry_id"] == first["entry_id"]
    assert replay["version_id"] == first["version_id"]
    assert EnvHubEntry.no_workspace_objects.filter(owner_org=org_b).count() == 1
    assert (
        EnvHubVersion.no_workspace_objects.filter(entry__owner_org=org_b).count() == 1
    )

    # Reusing the same Idempotency-Key with a different target name -> 409 conflict
    conflict_resp = member_b.post(
        _fork_url("upstreamorg", "upstream-env"),
        {"name": "different-fork-name"},
        format="json",
        HTTP_IDEMPOTENCY_KEY="fork-idem-1",
    )
    assert conflict_resp.status_code == status.HTTP_409_CONFLICT
    assert conflict_resp.json()["code"] == "idempotency_conflict"

    # Audit event recorded
    assert AuditEvent.objects.filter(
        action="env_hub.version.forked", target_id=str(forked_ver.id)
    ).exists()


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_fork_same_org_preserves_full_suite_and_blocks_blocked_or_eval_only_cross_org(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("SameOrgFork")
    org_b, ws_b, _ = _create_org_and_workspaces("CrossOrgFork")
    pub_a = _create_publisher(org_a, handle="sameorg")
    _create_publisher(org_b, handle="otherorg")

    env_rel, full_suite, pub_suite = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="own_env",
        archive_store=release_archive_store,
        source="",  # PostgreSQL-proved release pair
    )
    _, source_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="own-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=env_rel,
        suite_release=full_suite,
        public_suite_release=pub_suite,
        split_counts={"train": 2, "test": 1},
        task_count=3,
    )

    member_a = _member_client(org_a, ws_a)
    same_org_resp = member_a.post(
        _fork_url("sameorg", "own-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="same-org-fork-1",
    )
    assert same_org_resp.status_code == status.HTTP_201_CREATED, same_org_resp.json()
    same_data = same_org_resp.json()
    assert same_data["name"] == "own-env-fork"
    assert same_data["parent_version_id"] == str(source_ver.id)
    assert same_data["digests"]["environment_digest"] == env_rel.digest
    assert same_data["digests"]["suite_digest"] == full_suite.digest
    assert pub_suite is not None
    assert same_data["digests"]["public_suite_digest"] == pub_suite.digest

    # Cross-org fork of a test-only public entry is refused with 409 evaluation_only
    eval_env, eval_suite, _ = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="pub_eval_only",
        archive_store=release_archive_store,
        include_public_suite=False,
        train_scenarios=(),
        test_scenarios=("test-1",),
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="pub-eval-only",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=eval_env,
        suite_release=eval_suite,
        public_suite_release=None,
        split_counts={"train": 0, "test": 1},
        task_count=1,
    )
    member_b = _member_client(org_b, ws_b)
    eval_fork = member_b.post(
        _fork_url("sameorg", "pub-eval-only"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="eval-fork-1",
    )
    assert eval_fork.status_code == status.HTTP_409_CONFLICT
    assert eval_fork.json()["code"] == "evaluation_only"

    # Cross-org fork of blocked digest or quarantined source is refused with 410
    blk_env, blk_suite, blk_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="pub_blocked",
        archive_store=release_archive_store,
    )
    _, blk_ver = _create_hub_version_entry(
        publisher=pub_a,
        name="pub-blocked",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=blk_env,
        suite_release=blk_suite,
        public_suite_release=blk_pub,
    )
    admin_user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="fork-blk",
    )
    blocklist.add_bare(
        admin_user,
        digest=blk_env.digest,
        category="licence issue",
        note="PRIVATE_NOTE_DO_NOT_SHOW",
    )
    blk_fork = member_b.post(
        _fork_url("sameorg", "pub-blocked"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="blk-fork-1",
    )
    assert blk_fork.status_code == status.HTTP_410_GONE
    assert blk_fork.json()["code"] == "package_blocked"
    assert "PRIVATE_NOTE_DO_NOT_SHOW" not in json.dumps(blk_fork.json())


# ---------------------------------------------------------------------------
# 6. POST .../moderate/ (yank, unlist, audit events, NO make_public)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_moderate_supports_yank_and_unlist_with_audit_and_forbids_make_public(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("ModOrg")
    pub_a = _create_publisher(org_a, handle="modorg")

    env_v1, suite_v1, pub_v1 = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="mod_env_v1",
        archive_store=release_archive_store,
    )
    entry, v1 = _create_hub_version_entry(
        publisher=pub_a,
        name="mod-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        version="1.0.0",
        environment_release=env_v1,
        suite_release=suite_v1,
        public_suite_release=pub_v1,
    )
    env_v2, suite_v2, pub_v2 = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="mod_env_v2",
        archive_store=release_archive_store,
    )
    _, v2 = _create_hub_version_entry(
        publisher=pub_a,
        name="mod-env",
        owner_org=org_a,
        owner_workspace=ws_a,
        version="1.1.0",
        environment_release=env_v2,
        suite_release=suite_v2,
        public_suite_release=pub_v2,
    )
    entry.refresh_from_db()
    assert entry.latest_version_id == v2.id

    # Viewer and regular member are refused
    assert (
        _viewer_client(org_a, ws_a)
        .post(_moderate_url("modorg", "mod-env"), {"action": "unlist"}, format="json")
        .status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        _member_client(org_a, ws_a)
        .post(_moderate_url("modorg", "mod-env"), {"action": "unlist"}, format="json")
        .status_code
        == status.HTTP_403_FORBIDDEN
    )

    admin_client = _admin_client(org_a, ws_a)

    # No "make_public" / "publish_public" / R3 actions exist -> 400
    for forbidden_action in (
        "make_public",
        "publish_public",
        "publish",
        "remove",
        "quarantine",
    ):
        bad = admin_client.post(
            _moderate_url("modorg", "mod-env"),
            {"action": forbidden_action},
            format="json",
        )
        assert bad.status_code == status.HTTP_400_BAD_REQUEST, (
            forbidden_action,
            bad.json(),
        )
    entry.refresh_from_db()
    assert entry.visibility == EnvHubVisibility.PRIVATE.value

    # Yank v2 -> latest_version reverts to v1 + AuditEvent written
    yank_v2 = admin_client.post(
        _moderate_url("modorg", "mod-env"),
        {"action": "yank", "version": "1.1.0", "reason": "Regression in grader"},
        format="json",
    )
    assert yank_v2.status_code == status.HTTP_200_OK, yank_v2.json()
    assert yank_v2.json()["version"] == "1.1.0"
    assert yank_v2.json()["yanked_reason"] == "Regression in grader"
    assert yank_v2.json()["latest_version"] == "1.0.0"

    v2.refresh_from_db()
    entry.refresh_from_db()
    assert v2.yanked_at is not None
    assert v2.yanked_reason == "Regression in grader"
    assert entry.latest_version_id == v1.id
    assert AuditEvent.objects.filter(
        action="env_hub.version.yanked", target_id=str(v2.id)
    ).exists()

    # Unlist -> status becomes UNLISTED, hidden from catalogue?source=organization, AuditEvent written
    assert any(
        item["hub_ref"] == "@modorg/mod-env"
        for item in admin_client.get(CATALOGUE_URL, {"source": "organization"}).data[
            "results"
        ]
    )
    unlist_resp = admin_client.post(
        _moderate_url("modorg", "mod-env"),
        {"action": "unlist", "reason": "Internal only"},
        format="json",
    )
    assert unlist_resp.status_code == status.HTTP_200_OK, unlist_resp.json()
    assert unlist_resp.json()["status"] == EnvHubEntryStatus.UNLISTED.value

    entry.refresh_from_db()
    assert entry.status == EnvHubEntryStatus.UNLISTED.value
    assert AuditEvent.objects.filter(
        action="env_hub.entry.unlisted", target_id=str(entry.id)
    ).exists()
    assert not any(
        item["hub_ref"] == "@modorg/mod-env"
        for item in admin_client.get(CATALOGUE_URL, {"source": "organization"}).data[
            "results"
        ]
    )

    # Unlisted entry still resolves directly for owning org on pull, while Org B gets 404
    org_b, ws_b, _ = _create_org_and_workspaces("ModOther")
    missing_b = _admin_client(org_b, ws_b).post(
        _pull_url("no-org", "no-env"), {}, format="json"
    )
    unlisted_b = _admin_client(org_b, ws_b).post(
        _pull_url("modorg", "mod-env"), {}, format="json"
    )
    assert unlisted_b.status_code == status.HTTP_404_NOT_FOUND
    assert unlisted_b.json() == missing_b.json()

    # Yanking the last remaining published version (v1) sets entry.latest_version to None
    yank_v1 = admin_client.post(
        _moderate_url("modorg", "mod-env"),
        {"action": "yank", "reason": "Retiring v1"},
        format="json",
    )
    assert yank_v1.status_code == status.HTTP_200_OK, yank_v1.json()
    assert yank_v1.json()["version"] == "1.0.0"
    assert yank_v1.json()["latest_version"] is None
    entry.refresh_from_db()
    assert entry.latest_version_id is None


# ---------------------------------------------------------------------------
# 7. POST /simulate/api/hub/publishers/ (thin wrapper over create_publisher)
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_publisher_claim_delegates_to_omega_hub_create_publisher() -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("PubClaim")

    # Viewer refused
    assert (
        _viewer_client(org_a, ws_a)
        .post(
            PUBLISHERS_URL,
            {"handle": "acmeclaim", "display_name": "Acme Claim"},
            format="json",
        )
        .status_code
        == status.HTTP_403_FORBIDDEN
    )

    # Unverified Org Admin refused by omega_hub email_verification check
    admin_user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="claim-admin",
    )
    admin_client = _jwt_client(admin_user, org_a, ws_a)
    unverified_resp = admin_client.post(
        PUBLISHERS_URL,
        {"handle": "acmeclaim", "display_name": "Acme Claim"},
        format="json",
    )
    assert unverified_resp.status_code == status.HTTP_403_FORBIDDEN
    assert unverified_resp.json()["code"] == "OMEGA_HUB_EMAIL_UNVERIFIED"

    # Verify email -> reserved handle refused, personal kind refused, valid handle succeeds
    _verify_email(admin_user)

    reserved_resp = admin_client.post(
        PUBLISHERS_URL,
        {"handle": "futureagi", "display_name": "Not Future AGI"},
        format="json",
    )
    assert reserved_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert reserved_resp.json()["code"] == "OMEGA_HUB_HANDLE_RESERVED"

    personal_resp = admin_client.post(
        PUBLISHERS_URL,
        {"handle": "personalpub", "display_name": "Personal", "kind": "user"},
        format="json",
    )
    assert personal_resp.status_code == status.HTTP_400_BAD_REQUEST

    ok_resp = admin_client.post(
        PUBLISHERS_URL,
        {"handle": "acmeclaim", "display_name": "Acme Claim"},
        format="json",
    )
    assert ok_resp.status_code == status.HTTP_201_CREATED, ok_resp.json()
    claimed = ok_resp.json()
    assert claimed["handle"] == "acmeclaim"
    assert claimed["display_name"] == "Acme Claim"
    assert claimed["kind"] == Publisher.Kind.ORGANIZATION.value
    assert claimed["organization_id"] == str(org_a.id)

    publisher = Publisher.objects.get(handle="acmeclaim")
    assert publisher.owner_org_id == org_a.id
    assert AuditEvent.objects.filter(
        action="publisher.created", target_id=str(publisher.pk)
    ).exists()

    # Duplicate handle -> 409 from omega_hub
    dup_resp = admin_client.post(
        PUBLISHERS_URL,
        {"handle": "acmeclaim", "display_name": "Acme Claim 2"},
        format="json",
    )
    assert dup_resp.status_code == status.HTTP_409_CONFLICT
    assert dup_resp.json()["code"] == "OMEGA_HUB_HANDLE_TAKEN"

    # Regular org member (verified email, below Admin) -> 403 from create_publisher
    member_user = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="claim-member",
    )
    _verify_email(member_user)
    member_resp = _jwt_client(member_user, org_a, ws_a).post(
        PUBLISHERS_URL,
        {"handle": "memberhandle", "display_name": "Member Handle"},
        format="json",
    )
    assert member_resp.status_code == status.HTTP_403_FORBIDDEN

    # Org API key cannot claim a publisher handle (session required)
    org_api_key = OrgApiKey.objects.create(
        organization=org_a,
        workspace=ws_a,
        user=admin_user,
        type="user",
        name="claim-apikey",
        enabled=True,
    )
    apikey_client = APIClient()
    apikey_client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key,
        HTTP_X_SECRET_KEY=org_api_key.secret_key,
    )
    apikey_resp = apikey_client.post(
        PUBLISHERS_URL,
        {"handle": "apikeyhandle", "display_name": "ApiKey Handle"},
        format="json",
    )
    assert apikey_resp.status_code == status.HTTP_403_FORBIDDEN
    assert apikey_resp.json()["code"] == "OMEGA_HUB_SESSION_REQUIRED"


# ---------------------------------------------------------------------------
# 8. Catalogue source=organization, source=community, digest deduplication, Hub fields
# ---------------------------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_catalogue_source_organization_community_and_digest_deduplication(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("CatOrgA")
    org_b, ws_b, _ = _create_org_and_workspaces("CatOrgB")
    pub_a = _create_publisher(org_a, handle="catorga")
    pub_b = _create_publisher(org_b, handle="catorgb")
    official_pub = ensure_official_publisher()

    # 1. Official @futureagi entry (system release)
    sys_env, sys_suite, sys_pub = _create_sealed_release_pair(
        organization=None,
        workspace=None,
        name="retail",
        archive_store=release_archive_store,
        source="",
    )
    with harness_releases.owned_by_organization(None):
        _create_hub_version_entry(
            publisher=official_pub,
            name="retail",
            visibility=EnvHubVisibility.PUBLIC,
            environment_release=sys_env,
            suite_release=sys_suite,
            public_suite_release=sys_pub,
            publish=False,
        )
    official_ver = EnvHubVersion.no_workspace_objects.get(
        entry__publisher=official_pub, entry__name="retail"
    )
    official_ver.published_at = timezone.now()
    official_ver.save(update_fields=["published_at", "updated_at"])
    official_ver.entry.latest_version = official_ver
    official_ver.entry.save(update_fields=["latest_version", "updated_at"])

    # 2. Org A private entry (backed by Org A release)
    org_a_env, org_a_suite, org_a_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="org_a_private",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="org-a-private",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=org_a_env,
        suite_release=org_a_suite,
        public_suite_release=org_a_pub,
        title="Org A Private",
    )

    # 3. Org B public community entry (backed by Org B release, visible to Org A under source=community)
    comm_env, comm_suite, comm_pub = _create_sealed_release_pair(
        organization=org_b,
        workspace=ws_b,
        name="comm_shared",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_b,
        name="comm-shared",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=comm_env,
        suite_release=comm_suite,
        public_suite_release=comm_pub,
        title="Community Shared Env",
    )

    # 4. Duplicate community entry sharing official retail's environment_digest -> must be deduplicated!
    _create_hub_version_entry(
        publisher=pub_b,
        name="retail-clone",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=None,
        suite_release=None,
        public_suite_release=None,
        publish=False,
    )
    clone_ver = EnvHubVersion.no_workspace_objects.get(
        entry__publisher=pub_b, entry__name="retail-clone"
    )
    clone_ver.environment_digest = sys_env.digest
    clone_ver.published_at = timezone.now()
    clone_ver.save(update_fields=["environment_digest", "published_at", "updated_at"])
    clone_ver.entry.latest_version = clone_ver
    clone_ver.entry.save(update_fields=["latest_version", "updated_at"])

    client_a = _member_client(org_a, ws_a)

    # Full catalogue validates against HarnessCatalogueListResponseSerializer and exposes features
    full_resp = client_a.get(CATALOGUE_URL)
    assert full_resp.status_code == status.HTTP_200_OK, full_resp.data
    serializer = HarnessCatalogueListResponseSerializer(data=full_resp.data)
    assert serializer.is_valid(), serializer.errors
    assert full_resp.data["features"] == {
        "private_registry": True,
        "community_hub": True,
        "benchmark_import": True,
    }
    assert full_resp.data["total"] == 3 + 22
    source_facet_sum = sum(opt["count"] for opt in full_resp.data["facets"]["source"])
    assert source_facet_sum == full_resp.data["total"]

    # Retail digest appears ONCE (official wins over community clone)
    retail_matches = [
        item
        for item in full_resp.data["results"]
        if (item["release"] and item["release"]["digest"] == sys_env.digest)
        or item.get("hub_ref") in ("@futureagi/retail", "@catorgb/retail-clone")
    ]
    assert len(retail_matches) == 1
    assert retail_matches[0]["source_kind"] == "futureagi"
    assert retail_matches[0]["hub_ref"] == "@futureagi/retail"

    # source=organization returns ONLY Org A's private entry, with Hub metadata & primary_action=use (no redundant same-org fork)
    org_resp = client_a.get(CATALOGUE_URL, {"source": "organization"})
    assert org_resp.status_code == status.HTTP_200_OK
    assert [item["hub_ref"] for item in org_resp.data["results"]] == [
        "@catorga/org-a-private"
    ]
    org_item = org_resp.data["results"][0]
    assert org_item["source_kind"] == "organization"
    assert org_item["source_label"] == "Organization"
    assert org_item["hub_handle"] == "catorga"
    assert org_item["hub_name"] == "org-a-private"
    assert org_item["hub_version"] == "1.0.0"
    assert org_item["can_fork"] is False
    assert org_item["primary_action"] == "use"
    assert org_item["release"]["digest"] == org_a_env.digest

    # source=community returns ONLY non-official public community entry (not @futureagi/retail!)
    comm_resp = client_a.get(CATALOGUE_URL, {"source": "community"})
    assert comm_resp.status_code == status.HTTP_200_OK
    assert [item["hub_ref"] for item in comm_resp.data["results"]] == [
        "@catorgb/comm-shared"
    ]
    comm_item = comm_resp.data["results"][0]
    assert comm_item["source_kind"] == "community"
    assert comm_item["source_label"] == "Community"
    assert comm_item["hub_handle"] == "catorgb"
    assert comm_item["hub_name"] == "comm-shared"
    assert comm_item["hub_version"] == "1.0.0"
    assert comm_item["can_fork"] is True
    assert comm_item["primary_action"] == "add"
    assert comm_item["release"] is None

    # Now Org A forks @catorgb/comm-shared -> shares comm_env.digest -> STILL appears ONCE!
    fork_resp = client_a.post(
        _fork_url("catorgb", "comm-shared"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="cat-dedup-fork",
    )
    assert fork_resp.status_code == status.HTTP_201_CREATED, fork_resp.json()

    after_fork = client_a.get(CATALOGUE_URL)
    assert after_fork.status_code == status.HTTP_200_OK
    assert after_fork.data["total"] == 3 + 22
    comm_digest_items = [
        item
        for item in after_fork.data["results"]
        if (item["release"] and item["release"]["digest"] == comm_env.digest)
        or item.get("hub_ref") in ("@catorga/comm-shared", "@catorgb/comm-shared")
    ]
    assert len(comm_digest_items) == 1
    assert comm_digest_items[0]["source_kind"] == "organization"
    assert comm_digest_items[0]["hub_ref"] == "@catorga/comm-shared"


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_catalogue_shows_same_org_fork_alongside_original_and_accepts_interest(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("SameOrgForkA")
    org_b, ws_b, _ = _create_org_and_workspaces("SameOrgForkB")
    pub_a = _create_publisher(org_a, handle="forkorg")
    pub_b = _create_publisher(org_b, handle="commorg")

    org_env, org_suite, org_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="ops_world",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="ops-world",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org_a,
        owner_workspace=ws_a,
        environment_release=org_env,
        suite_release=org_suite,
        public_suite_release=org_pub,
        title="Org Ops World",
        summary="Operations workflow environment.",
        split_counts={"train": 2, "test": 1},
    )

    comm_env, comm_suite, comm_pub = _create_sealed_release_pair(
        organization=org_b,
        workspace=ws_b,
        name="shared_comm",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_b,
        name="shared-comm",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=comm_env,
        suite_release=comm_suite,
        public_suite_release=comm_pub,
        title="Shared Community World",
    )

    client_a = _member_client(org_a, ws_a)
    client_b = _member_client(org_b, ws_b)

    before_org = client_a.get(CATALOGUE_URL, {"source": "organization"})
    assert before_org.status_code == status.HTTP_200_OK, before_org.data
    assert [item["hub_ref"] for item in before_org.data["results"]] == [
        "@forkorg/ops-world"
    ]

    # Same-org fork shares environment_digest and suite_digest with @forkorg/ops-world.
    same_org_fork = client_a.post(
        _fork_url("forkorg", "ops-world"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="same-org-cat-fork",
    )
    assert same_org_fork.status_code == status.HTTP_201_CREATED, same_org_fork.json()
    assert same_org_fork.json()["ref"] == "@forkorg/ops-world-fork"
    assert same_org_fork.json()["digests"]["environment_digest"] == org_env.digest
    assert same_org_fork.json()["digests"]["suite_digest"] == org_suite.digest

    after_same_org_fork = client_a.get(CATALOGUE_URL, {"source": "organization"})
    assert after_same_org_fork.status_code == status.HTTP_200_OK, (
        after_same_org_fork.data
    )
    serializer = HarnessCatalogueListResponseSerializer(data=after_same_org_fork.data)
    assert serializer.is_valid(), serializer.errors

    by_ref = {item["hub_ref"]: item for item in after_same_org_fork.data["results"]}
    assert set(by_ref) == {"@forkorg/ops-world", "@forkorg/ops-world-fork"}
    assert after_same_org_fork.data["filtered_total"] == 2
    source_facet = {
        opt["value"]: opt["count"]
        for opt in after_same_org_fork.data["facets"]["source"]
    }
    assert source_facet["organization"] == 2
    assert sum(source_facet.values()) == after_same_org_fork.data["total"]

    orig_item = by_ref["@forkorg/ops-world"]
    fork_item = by_ref["@forkorg/ops-world-fork"]
    assert orig_item["entry_key"] != fork_item["entry_key"]
    assert orig_item["entry_key"] == f"release:{org_env.digest}"
    assert fork_item["entry_key"] == "hub:forkorg/ops-world-fork"
    for item in (orig_item, fork_item):
        assert item["source_kind"] == "organization"
        assert item["source_label"] == "Organization"
        assert item["can_run"] is True
        assert item["support_status"] == "ready_to_run"
        assert item["support_label"] == "Ready to run"
        assert item["tasks_count"] == 3
        assert item["splits"] == ["train", "test"]
        assert item["split_counts"] == {"train": 2, "test": 1}
        assert item["release"] is not None
        assert item["release"]["digest"] == org_env.digest
        assert item["can_fork"] is False
        assert item["primary_action"] == "use"
    assert fork_item["hub_handle"] == "forkorg"
    assert fork_item["hub_name"] == "ops-world-fork"
    assert fork_item["hub_version"] == "1.0.0"

    # Searching by the fork's hub ref resolves the forked entry directly.
    search_resp = client_a.get(
        CATALOGUE_URL, {"source": "organization", "q": "ops-world-fork"}
    )
    assert search_resp.status_code == status.HTTP_200_OK
    assert [item["hub_ref"] for item in search_resp.data["results"]] == [
        "@forkorg/ops-world-fork"
    ]

    # Interest endpoint accepts the forked entry's hub:<handle>/<name> entry_key and isolates orgs.
    interest_url = "/simulate/api/harness-releases/catalogue/interest/"
    interest_resp = client_a.post(
        interest_url,
        {"entry_key": fork_item["entry_key"]},
        format="json",
    )
    assert interest_resp.status_code == status.HTTP_200_OK, interest_resp.data
    assert interest_resp.data == {
        "entry_key": "hub:forkorg/ops-world-fork",
        "requested": True,
        "interest_count": 1,
    }
    after_interest = {
        item["hub_ref"]: item
        for item in client_a.get(CATALOGUE_URL, {"source": "organization"}).data[
            "results"
        ]
    }
    assert after_interest["@forkorg/ops-world-fork"]["interest_count"] == 1
    assert after_interest["@forkorg/ops-world-fork"]["user_requested"] is True
    assert after_interest["@forkorg/ops-world"]["interest_count"] == 0
    assert after_interest["@forkorg/ops-world"]["user_requested"] is False

    cross_org_interest = client_b.post(
        interest_url,
        {"entry_key": fork_item["entry_key"]},
        format="json",
    )
    assert cross_org_interest.status_code == status.HTTP_404_NOT_FOUND

    # A second same-org fork with a custom title also appears alongside both entries.
    custom_fork = client_a.post(
        _fork_url("forkorg", "ops-world"),
        {"name": "ops-world-custom", "title": "Ops World Custom"},
        format="json",
        HTTP_IDEMPOTENCY_KEY="same-org-cat-fork-custom",
    )
    assert custom_fork.status_code == status.HTTP_201_CREATED, custom_fork.json()
    three_org = {
        item["hub_ref"]: item
        for item in client_a.get(CATALOGUE_URL, {"source": "organization"}).data[
            "results"
        ]
    }
    assert set(three_org) == {
        "@forkorg/ops-world",
        "@forkorg/ops-world-fork",
        "@forkorg/ops-world-custom",
    }
    assert three_org["@forkorg/ops-world-custom"]["name"] == "Ops World Custom"
    assert (
        three_org["@forkorg/ops-world-custom"]["entry_key"]
        == "hub:forkorg/ops-world-custom"
    )
    assert three_org["@forkorg/ops-world-custom"]["can_run"] is True
    assert three_org["@forkorg/ops-world-custom"]["release"]["digest"] == org_env.digest

    # Cross-org fork of a community entry still deduplicates the community duplicate by digest.
    before_comm = client_a.get(CATALOGUE_URL, {"source": "community"})
    assert before_comm.status_code == status.HTTP_200_OK
    assert [item["hub_ref"] for item in before_comm.data["results"]] == [
        "@commorg/shared-comm"
    ]

    comm_fork = client_a.post(
        _fork_url("commorg", "shared-comm"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="cross-org-comm-dedup-fork",
    )
    assert comm_fork.status_code == status.HTTP_201_CREATED, comm_fork.json()

    after_comm_full = client_a.get(CATALOGUE_URL)
    assert after_comm_full.status_code == status.HTTP_200_OK
    comm_matches = [
        item
        for item in after_comm_full.data["results"]
        if (item["release"] and item["release"]["digest"] == comm_env.digest)
        or item.get("hub_ref") in ("@forkorg/shared-comm", "@commorg/shared-comm")
    ]
    assert len(comm_matches) == 1
    assert comm_matches[0]["source_kind"] == "organization"
    assert comm_matches[0]["hub_ref"] == "@forkorg/shared-comm"
    assert client_a.get(CATALOGUE_URL, {"source": "community"}).data["results"] == []

    all_org_after = client_a.get(CATALOGUE_URL, {"source": "organization"}).data[
        "results"
    ]
    assert {item["hub_ref"] for item in all_org_after} == {
        "@forkorg/ops-world",
        "@forkorg/ops-world-fork",
        "@forkorg/ops-world-custom",
        "@forkorg/shared-comm",
    }
    assert len({item["entry_key"] for item in all_org_after}) == 4


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_fork_official_postgres_release_and_removed_entry_410_vs_cross_org_404(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("OffForkA")
    org_b, ws_b, _ = _create_org_and_workspaces("OffForkB")
    pub_a = _create_publisher(org_a, handle="offforka")
    _create_publisher(org_b, handle="offforkb")
    official_pub = ensure_official_publisher()

    sys_env, sys_full, sys_pub = _create_sealed_release_pair(
        organization=None,
        workspace=None,
        name="banking",
        archive_store=release_archive_store,
        source="",
    )
    assert sys_pub is not None
    with harness_releases.owned_by_organization(None):
        _, off_ver = _create_hub_version_entry(
            publisher=official_pub,
            name="banking",
            visibility=EnvHubVisibility.PUBLIC,
            environment_release=sys_env,
            suite_release=sys_full,
            public_suite_release=sys_pub,
            publish=False,
        )
    off_ver.published_at = timezone.now()
    off_ver.save(update_fields=["published_at", "updated_at"])
    off_ver.entry.latest_version = off_ver
    off_ver.entry.save(update_fields=["latest_version", "updated_at"])

    member_b = _member_client(org_b, ws_b)
    fork_resp = member_b.post(
        _fork_url(OFFICIAL_PUBLISHER_HANDLE, "banking"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="official-fork-1",
    )
    assert fork_resp.status_code == status.HTTP_201_CREATED, fork_resp.json()
    data = fork_resp.json()
    assert data["ref"] == "@offforkb/banking"
    assert data["parent_version_id"] == str(off_ver.id)
    assert data["digests"]["environment_digest"] == sys_env.digest
    assert data["digests"]["suite_digest"] == sys_pub.digest
    assert data["digests"]["suite_digest"] != sys_full.digest
    assert HarnessEnvironmentRelease.no_workspace_objects.filter(
        organization=org_b, digest=sys_env.digest
    ).exists()
    assert HarnessSuiteRelease.no_workspace_objects.filter(
        organization=org_b, digest=sys_pub.digest
    ).exists()
    assert not HarnessSuiteRelease.no_workspace_objects.filter(
        organization=org_b, digest=sys_full.digest
    ).exists()

    # Own org removed private entry -> 410 removed; Org B -> identical 404 as missing
    _create_hub_version_entry(
        publisher=pub_a,
        name="removed-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org_a,
        owner_workspace=ws_a,
        status_value=EnvHubEntryStatus.REMOVED,
        publish=False,
    )
    admin_a = _admin_client(org_a, ws_a)
    rem_pull_a = admin_a.post(_pull_url("offforka", "removed-env"), {}, format="json")
    rem_fork_a = admin_a.post(
        _fork_url("offforka", "removed-env"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="rem-fork-a",
    )
    assert rem_pull_a.status_code == status.HTTP_410_GONE
    assert rem_pull_a.json()["category"] == EnvHubEntryStatus.REMOVED.value
    assert rem_fork_a.status_code == status.HTTP_410_GONE
    assert rem_fork_a.json()["category"] == EnvHubEntryStatus.REMOVED.value

    rem_pull_b = member_b.post(_pull_url("offforka", "removed-env"), {}, format="json")
    missing_pull_b = member_b.post(_pull_url("no-org", "no-env"), {}, format="json")
    assert rem_pull_b.status_code == status.HTTP_404_NOT_FOUND
    assert rem_pull_b.json() == missing_pull_b.json()


@override_settings(ENV_HUB_PRIVATE_PUBLISH=False, ENV_HUB_PUBLIC_PUBLISH=False)
def test_flag_off_catalogue_preserves_parent_behavior_with_community_and_duplicate_digests(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("FlagOffParityA")
    org_b, ws_b, _ = _create_org_and_workspaces("FlagOffParityB")
    pub_a = _create_publisher(org_a, handle="parityorga")
    pub_b = _create_publisher(org_b, handle="parityorgb")

    # Public community entry owned by Org B (not backed by any release visible to Org A).
    comm_env, comm_suite, comm_pub = _create_sealed_release_pair(
        organization=org_b,
        workspace=ws_b,
        name="comm_only_env",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_b,
        name="comm-only-env",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=comm_env,
        suite_release=comm_suite,
        public_suite_release=comm_pub,
        title="Community Only Env",
    )

    member_a = _member_client(org_a, ws_a)

    # With no visible releases and flag OFF, early return avoids any Hub version query
    # and never appends community entries.
    with CaptureQueriesContext(connection) as empty_queries:
        empty_resp = member_a.get(CATALOGUE_URL)
    assert empty_resp.status_code == status.HTTP_200_OK, empty_resp.data
    assert empty_resp.data["total"] == 22
    assert all(
        item["source_kind"] == "public_benchmark"
        for item in empty_resp.data["results"]
    )
    assert empty_resp.data["facets"]["source"] == [
        {"value": "public_benchmark", "label": "Public benchmark", "count": 22}
    ]
    assert not any(
        "simulate_env_hub_version" in query["sql"].lower()
        for query in empty_queries.captured_queries
    )
    assert member_a.get(CATALOGUE_URL, {"source": "community"}).data["results"] == []
    interest_resp = member_a.post(
        "/simulate/api/harness-releases/catalogue/interest/",
        {"entry_key": "hub:parityorgb/comm-only-env"},
        format="json",
    )
    assert interest_resp.status_code == status.HTTP_404_NOT_FOUND

    # 1. Org A release matching a public non-official/community Hub version.
    org_matched_env, org_matched_suite, org_matched_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="org_matched_env",
        archive_store=release_archive_store,
    )
    _create_hub_version_entry(
        publisher=pub_a,
        name="org-matched-env",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=org_matched_env,
        suite_release=org_matched_suite,
        public_suite_release=org_matched_pub,
        title="Hub Community Title",
        summary="Hub community summary.",
        domain="insurance",
        modalities=["audio", "text"],
        split_counts={"train": 2, "test": 1},
    )

    # 2. System release and Org A release with distinct env digests sharing the exact same
    # base suite digest (list_releases returns both; flag-OFF must NOT digest-dedup them).
    sys_dup_env, sys_dup_suite, _ = _create_sealed_release_pair(
        organization=None,
        workspace=None,
        name="shared_digest_world",
        archive_store=release_archive_store,
        source="",
    )
    org_dup_digest = _digest("org-dup-env-distinct")
    with harness_releases.owned_by_organization(org_a):
        org_dup_env = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            digest=org_dup_digest,
            name="shared_digest_copy",
            object_key=f"harness-releases/{org_a.id}/environment/{org_dup_digest.removeprefix('sha256:')}.tar.gz",
            manifest={
                **sys_dup_env.manifest,
                "digest": org_dup_digest,
                "name": "shared_digest_copy",
            },
            tools=sys_dup_env.tools,
            policy=sys_dup_env.policy,
        )
        HarnessSuiteRelease.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            digest=sys_dup_suite.digest,
            name=sys_dup_suite.name,
            environment=org_dup_env,
            object_key=f"harness-releases/{org_a.id}/suite/{sys_dup_suite.digest.removeprefix('sha256:')}.tar.gz",
            manifest=sys_dup_suite.manifest,
            personas=sys_dup_suite.personas,
            splits=sys_dup_suite.splits,
        )

    with CaptureQueriesContext(connection) as populated_queries:
        populated_resp = member_a.get(CATALOGUE_URL)
    assert populated_resp.status_code == status.HTTP_200_OK, populated_resp.data
    assert populated_resp.data["total"] == 3 + 22
    release_results = [
        item for item in populated_resp.data["results"] if item["release"] is not None
    ]
    by_id = {item["id"]: item for item in release_results}
    assert set(by_id) == {
        str(org_matched_env.id),
        str(sys_dup_env.id),
        str(org_dup_env.id),
    }

    matched_item = by_id[str(org_matched_env.id)]
    assert matched_item["source_kind"] == "futureagi"
    assert matched_item["source_label"] == "Future AGI"
    assert matched_item["source_host"] == "Workspace"
    assert matched_item["source_url"] is None
    assert matched_item["split_counts"] == {}
    assert matched_item["splits"] == []
    assert (
        matched_item["release_version"]
        == org_matched_env.digest.removeprefix("sha256:")[:12]
    )
    assert matched_item["name"] == "Org Matched Env"
    assert matched_item["tagline"] == ""
    assert matched_item["hub_ref"] is None
    assert matched_item["can_fork"] is False
    # Parent commit behavior: matched public Hub version still drives taxonomy & licence.
    assert matched_item["agent_type"] == "voice"
    assert matched_item["category"] == "insurance"
    assert matched_item["license_spdx"] == "Apache-2.0"

    assert all(
        item["source_kind"] not in ("community", "organization")
        for item in populated_resp.data["results"]
    )
    assert populated_resp.data["facets"]["source"] == [
        {"value": "futureagi", "label": "Future AGI", "count": 3},
        {"value": "public_benchmark", "label": "Public benchmark", "count": 22},
    ]

    hub_sql = [
        query["sql"].lower()
        for query in populated_queries.captured_queries
        if "simulate_env_hub_version" in query["sql"].lower()
    ]
    assert len(hub_sql) == 1
    assert "'official'" not in hub_sql[0]


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_catalogue_community_query_is_bounded_in_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("CommLimitA")
    org_b, ws_b, _ = _create_org_and_workspaces("CommLimitB")
    pub_b = _create_publisher(org_b, handle="commlimitb")

    for index in range(3):
        _create_hub_version_entry(
            publisher=pub_b,
            name=f"comm-bounded-{index}",
            visibility=EnvHubVisibility.PUBLIC,
            title=f"Community Bounded {index}",
        )

    monkeypatch.setattr(harness_catalogue, "MAX_COMMUNITY_CATALOGUE_ENTRIES", 2)
    client_a = _member_client(org_a, ws_a)

    with CaptureQueriesContext(connection) as captured:
        resp = client_a.get(CATALOGUE_URL, {"source": "community"})
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert len(resp.data["results"]) == 2

    community_sql = [
        query["sql"].lower()
        for query in captured.captured_queries
        if "simulate_env_hub_version" in query["sql"].lower()
        and "'public'" in query["sql"].lower()
    ]
    assert len(community_sql) == 1
    assert "limit 2" in community_sql[0]


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_fork_restores_soft_deleted_env_and_suite_releases_for_caller_org(
    release_archive_store: dict[str, bytes],
) -> None:
    org_a, ws_a, _ = _create_org_and_workspaces("SoftForkSource")
    org_b, ws_b, ws_b_secondary = _create_org_and_workspaces("SoftForkCaller")
    pub_a = _create_publisher(org_a, handle="softforksrc")
    _create_publisher(org_b, handle="softforkdst")

    # 1. env_package source with soft-deleted env & suite releases in caller's workspace.
    env_pkg_env, env_pkg_full, env_pkg_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="soft_envpkg",
        archive_store=release_archive_store,
        source=harness_releases.ENV_PACKAGE_SOURCE,
    )
    assert env_pkg_pub is not None
    _create_hub_version_entry(
        publisher=pub_a,
        name="soft-envpkg",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=env_pkg_env,
        suite_release=env_pkg_full,
        public_suite_release=env_pkg_pub,
    )

    deleted_at = timezone.now()
    with harness_releases.owned_by_organization(org_b):
        soft_deleted_env = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=org_b,
            workspace=ws_b,
            digest=env_pkg_env.digest,
            name=env_pkg_env.name,
            object_key=f"harness-releases/{org_b.id}/environment/{env_pkg_env.digest.removeprefix('sha256:')}.tar.gz",
            manifest=env_pkg_env.manifest,
            tools=env_pkg_env.tools,
            policy=env_pkg_env.policy,
            deleted=True,
            deleted_at=deleted_at,
        )
        soft_deleted_suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=org_b,
            workspace=ws_b,
            digest=env_pkg_pub.digest,
            name=env_pkg_pub.name,
            environment=soft_deleted_env,
            object_key=f"harness-releases/{org_b.id}/suite/{env_pkg_pub.digest.removeprefix('sha256:')}.tar.gz",
            manifest=env_pkg_pub.manifest,
            personas=env_pkg_pub.personas,
            splits=env_pkg_pub.splits,
            deleted=True,
            deleted_at=deleted_at,
        )

    member_b = _member_client(org_b, ws_b)
    envpkg_resp = member_b.post(
        _fork_url("softforksrc", "soft-envpkg"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="soft-deleted-envpkg-fork",
    )
    assert envpkg_resp.status_code == status.HTTP_201_CREATED, envpkg_resp.json()

    soft_deleted_env.refresh_from_db()
    soft_deleted_suite.refresh_from_db()
    assert soft_deleted_env.deleted is False
    assert soft_deleted_env.deleted_at is None
    assert soft_deleted_env.workspace_id == ws_b.id
    assert soft_deleted_suite.deleted is False
    assert soft_deleted_suite.deleted_at is None
    assert soft_deleted_suite.workspace_id == ws_b.id
    assert soft_deleted_suite.environment_id == soft_deleted_env.id
    assert soft_deleted_env.object_key in release_archive_store
    assert soft_deleted_suite.object_key in release_archive_store

    forked_envpkg_ver = EnvHubVersion.no_workspace_objects.get(
        id=envpkg_resp.json()["version_id"]
    )
    assert forked_envpkg_ver.environment_release_id == soft_deleted_env.id
    assert forked_envpkg_ver.suite_release_id == soft_deleted_suite.id
    assert forked_envpkg_ver.public_suite_release_id == soft_deleted_suite.id
    assert (
        HarnessEnvironmentRelease._base_manager.filter(
            organization=org_b, digest=env_pkg_env.digest
        ).count()
        == 1
    )
    assert (
        HarnessSuiteRelease._base_manager.filter(
            organization=org_b, digest=env_pkg_pub.digest
        ).count()
        == 1
    )

    # 2. PostgreSQL-proved source with soft-deleted env & suite releases in another workspace
    # restores both rows and widens workspace to org-wide (None).
    pg_env, pg_full, pg_pub = _create_sealed_release_pair(
        organization=org_a,
        workspace=ws_a,
        name="soft_pg",
        archive_store=release_archive_store,
        source="",
    )
    assert pg_pub is not None
    _create_hub_version_entry(
        publisher=pub_a,
        name="soft-pg",
        visibility=EnvHubVisibility.PUBLIC,
        environment_release=pg_env,
        suite_release=pg_full,
        public_suite_release=pg_pub,
    )

    with harness_releases.owned_by_organization(org_b):
        soft_pg_env = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=org_b,
            workspace=ws_b_secondary,
            digest=pg_env.digest,
            name=pg_env.name,
            object_key=f"harness-releases/{org_b.id}/environment/{pg_env.digest.removeprefix('sha256:')}.tar.gz",
            manifest=pg_env.manifest,
            tools=pg_env.tools,
            policy=pg_env.policy,
            deleted=True,
            deleted_at=deleted_at,
        )
        soft_pg_suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=org_b,
            workspace=ws_b_secondary,
            digest=pg_pub.digest,
            name=pg_pub.name,
            environment=soft_pg_env,
            object_key=f"harness-releases/{org_b.id}/suite/{pg_pub.digest.removeprefix('sha256:')}.tar.gz",
            manifest=pg_pub.manifest,
            personas=pg_pub.personas,
            splits=pg_pub.splits,
            deleted=True,
            deleted_at=deleted_at,
        )

    pg_resp = member_b.post(
        _fork_url("softforksrc", "soft-pg"),
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="soft-deleted-pg-fork",
    )
    assert pg_resp.status_code == status.HTTP_201_CREATED, pg_resp.json()

    soft_pg_env.refresh_from_db()
    soft_pg_suite.refresh_from_db()
    assert soft_pg_env.deleted is False
    assert soft_pg_env.deleted_at is None
    assert soft_pg_env.workspace_id is None
    assert soft_pg_suite.deleted is False
    assert soft_pg_suite.deleted_at is None
    assert soft_pg_suite.workspace_id is None
    assert soft_pg_suite.environment_id == soft_pg_env.id
    assert soft_pg_env.object_key in release_archive_store
    assert soft_pg_suite.object_key in release_archive_store

    forked_pg_ver = EnvHubVersion.no_workspace_objects.get(
        id=pg_resp.json()["version_id"]
    )
    assert forked_pg_ver.environment_release_id == soft_pg_env.id
    assert forked_pg_ver.suite_release_id == soft_pg_suite.id
    assert forked_pg_ver.public_suite_release_id == soft_pg_suite.id
