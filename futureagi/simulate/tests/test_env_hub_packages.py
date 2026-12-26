"""Tests for Environment Hub static checks S1-S10 and POST /simulate/api/hub/submissions/."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import uuid
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from omega_hub.models import Publisher
from omega_hub.services import blocklist
from omega_hub.services.refs import semver_key
from simulate.models import EnvHubEntry, EnvHubVersion, HostedHarnessJob
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.services import harness_releases
from simulate.services.env_hub import (
    certification as env_hub_certification,
)
from simulate.services.env_hub import (
    packages as env_hub_packages,
)
from simulate.services.env_hub.certification import (
    ENV_HUB_JOB_SCHEMA,
    CertificationOutcome,
    CertifierExitCode,
    complete_env_hub_job,
    env_hub_job_of,
)
from simulate.services.env_hub.packages import (
    MAX_PACKAGE_FILES,
    MAX_PYTHON_WHEEL_UNPACKED_BYTES,
    PackageCheckId,
    PackageErrorCode,
    PackageValidationError,
    validate_package,
)
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import record_cleanup, register_attempt
from simulate.tests.test_env_hub_certification_launch import (
    SANDBOX_TEMPLATE_BUILD_ID,
    SANDBOX_TEMPLATE_NAME,
    _certificate_document,
    _write_certified_output,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

SUBMISSIONS_URL = "/simulate/api/hub/submissions/"
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
SAMPLE_RELEASE_DIGEST = "sha256:" + ("4" * 64)


def _build_wheel_bytes(
    *,
    dist_name: str = "parcel_desk",
    version: str = "1.0.0",
    files: Mapping[str, bytes] | None = None,
    root_is_purelib: str | None = "true",
    license_header: str | None = "Apache-2.0",
    include_wheel_file: bool = True,
    include_metadata_file: bool = True,
    symlink_member: str | None = None,
    raw_member_path: tuple[str, bytes] | None = None,
) -> bytes:
    dist_info = f"{dist_name}-{version}.dist-info"
    entries: dict[str, bytes] = dict(
        files
        if files is not None
        else {
            f"{dist_name}/__init__.py": b'"""Parcel desk package."""\n',
            f"{dist_name}/world.py": b"class ParcelDesk:\n    pass\n",
        }
    )

    if include_metadata_file:
        metadata_lines = [
            "Metadata-Version: 2.1",
            f"Name: {dist_name}",
            f"Version: {version}",
        ]
        if license_header is not None:
            metadata_lines.append(f"License: {license_header}")
        metadata_lines.append("")
        entries[f"{dist_info}/METADATA"] = "\n".join(metadata_lines).encode("utf-8")

    if include_wheel_file:
        wheel_lines = [
            "Wheel-Version: 1.0",
            "Generator: test-builder",
            "Tag: py3-none-any",
        ]
        if root_is_purelib is not None:
            wheel_lines.append(f"Root-Is-Purelib: {root_is_purelib}")
        wheel_lines.append("")
        entries[f"{dist_info}/WHEEL"] = "\n".join(wheel_lines).encode("utf-8")

    record_lines: list[str] = []
    for member_path, data in sorted(entries.items()):
        encoded_digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        record_lines.append(f"{member_path},sha256={encoded_digest},{len(data)}")
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for member_path, data in sorted(entries.items()):
            info = zipfile.ZipInfo(member_path, date_time=FIXED_ZIP_TIME)
            archive.writestr(info, data)
        if symlink_member is not None:
            symlink_info = zipfile.ZipInfo(symlink_member, date_time=FIXED_ZIP_TIME)
            symlink_info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(symlink_info, b"/etc/passwd")
        if raw_member_path is not None:
            bad_path, bad_bytes = raw_member_path
            archive.writestr(
                zipfile.ZipInfo(bad_path, date_time=FIXED_ZIP_TIME), bad_bytes
            )
    return buffer.getvalue()


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML literal: {value!r}")


def _render_manifest_toml(
    *,
    handle: str = "acme",
    name: str = "parcel-desk",
    version: str = "1.0.0",
    kind: EnvHubPackaging = EnvHubPackaging.PYTHON_WHEEL,
    title: str = "Parcel desk",
    summary: str = "Reroute parcels without breaking delivery rules.",
    domain: str = "operations_simulation",
    modalities: list[str] | None = None,
    withheld: list[str] | None = None,
    answer_exposure: EnvHubAnswerExposure = EnvHubAnswerExposure.WITHHELD,
    package_license: str = "Apache-2.0",
    license_notice: str | None = "Apache-2.0 Notice",
    license_holder: str | None = "Acme Corp",
    license_source_url: str | None = "https://acme.example/parcel-desk",
    data_licenses: list[dict[str, str]] | None = None,
    splits: dict[str, int] | None = None,
    base: dict[str, Any] | None = None,
    entrypoints: dict[str, Any] | None = None,
    extra_root_lines: list[str] | None = None,
) -> bytes:
    lines: list[str] = [
        'schema = "futureagi.env-package.v1"',
        'api = "1"',
        f'name = "@{handle}/{name}"',
        f"version = {_toml_literal(version)}",
        f"kind = {_toml_literal(kind.value)}",
        f"title = {_toml_literal(title)}",
        f"summary = {_toml_literal(summary)}",
        f"domain = {_toml_literal(domain)}",
        f"modalities = {_toml_literal(modalities if modalities is not None else ['text', 'tool'])}",
        f"withheld = {_toml_literal(withheld if withheld is not None else ['src/parcel_desk/held/**'])}",
        f"answer_exposure = {_toml_literal(answer_exposure.value)}",
    ]
    if extra_root_lines:
        lines.extend(extra_root_lines)

    lines.extend(["", "[license]", f"package = {_toml_literal(package_license)}"])
    if license_holder is not None:
        lines.append(f"holder = {_toml_literal(license_holder)}")
    if license_source_url is not None:
        lines.append(f"source_url = {_toml_literal(license_source_url)}")
    if license_notice is not None:
        lines.append(f"notice = {_toml_literal(license_notice)}")

    for data_entry in data_licenses or []:
        lines.extend(
            [
                "",
                "[[license.data]]",
                f"spdx = {_toml_literal(data_entry['spdx'])}",
                f"holder = {_toml_literal(data_entry['holder'])}",
                f"source_url = {_toml_literal(data_entry['source_url'])}",
                f"attribution = {_toml_literal(data_entry['attribution'])}",
            ]
        )

    active_splits = splits if splits is not None else {"train": 40, "test": 10}
    lines.append("")
    lines.append("[splits]")
    for split_key, count in active_splits.items():
        lines.append(f"{split_key} = {_toml_literal(count)}")

    if base is not None:
        lines.extend(
            [
                "",
                "[base]",
                f"ref = {_toml_literal(base['ref'])}",
                f"digest = {_toml_literal(base['digest'])}",
                f"override = {_toml_literal(base['override'])}",
            ]
        )

    lines.append("")
    if kind is EnvHubPackaging.PYTHON_WHEEL:
        lines.append("[entrypoints]")
        active_entrypoints = (
            entrypoints
            if entrypoints is not None
            else {
                "world": "parcel_desk.world:ParcelDesk",
                "tasks": "parcel_desk.held.tasks:Tasks",
                "verifier": "parcel_desk.held.verify:Held",
                "reference": "parcel_desk.held.verify:Solve",
            }
        )
        for key, value in active_entrypoints.items():
            lines.append(f"{key} = {_toml_literal(value)}")
    elif kind is EnvHubPackaging.RELEASE_PAIR:
        lines.extend(["[release]", 'root = "."'])
    elif kind is EnvHubPackaging.HARBOR:
        lines.extend(["[harbor]", 'root = "tasks"'])
    elif kind is EnvHubPackaging.CORPUS:
        lines.extend(["[corpus]", 'release = "release"'])
    elif kind is EnvHubPackaging.BUNDLE_V2:
        lines.extend(["[bundle]", 'root = "authoring"'])

    return ("\n".join(lines) + "\n").encode("utf-8")


def _python_wheel_files(
    *,
    handle: str = "acme",
    name: str = "parcel-desk",
    version: str = "1.0.0",
    wheel_filename: str = "wheels/parcel_desk-1.0.0-py3-none-any.whl",
    wheel_bytes: bytes | None = None,
    manifest_overrides: Mapping[str, Any] | None = None,
    extra_files: Mapping[str, bytes] | None = None,
    include_wheel: bool = True,
) -> dict[str, bytes]:
    manifest_kwargs: dict[str, Any] = {
        "handle": handle,
        "name": name,
        "version": version,
        "kind": EnvHubPackaging.PYTHON_WHEEL,
    }
    if manifest_overrides:
        manifest_kwargs.update(manifest_overrides)

    files: dict[str, bytes] = {
        "alk-env.toml": _render_manifest_toml(**manifest_kwargs),
        "src/parcel_desk/world.py": b"class ParcelDesk:\n    pass\n",
        "src/parcel_desk/held/tasks.py": b"class Tasks:\n    pass\n",
        "src/parcel_desk/held/verify.py": b"class Held:\n    pass\nclass Solve:\n    pass\n",
    }
    if include_wheel:
        files[wheel_filename] = (
            wheel_bytes
            if wheel_bytes is not None
            else _build_wheel_bytes(version=version)
        )
    if extra_files:
        files.update(extra_files)
    return files


def _release_pair_files(
    *,
    handle: str = "acme",
    name: str = "retail-pair",
    version: str = "1.0.0",
    environment_json: Mapping[str, Any] | None = None,
    withheld: list[str] | None = None,
    extra_files: Mapping[str, bytes] | None = None,
    manifest_overrides: Mapping[str, Any] | None = None,
) -> dict[str, bytes]:
    manifest_kwargs: dict[str, Any] = {
        "handle": handle,
        "name": name,
        "version": version,
        "kind": EnvHubPackaging.RELEASE_PAIR,
        "withheld": withheld if withheld is not None else ["suite/held/**"],
    }
    if manifest_overrides:
        manifest_kwargs.update(manifest_overrides)

    env_doc: Mapping[str, Any] = (
        environment_json
        if environment_json is not None
        else {
            "schema_version": "futureagi.environment-release.v1",
            "digest": SAMPLE_RELEASE_DIGEST,
            "name": name,
            "handlers": {"find_order": {"mode": "environment"}},
            "source": None,
            "files": [],
        }
    )
    files: dict[str, bytes] = {
        "alk-env.toml": _render_manifest_toml(**manifest_kwargs),
        "environment.json": json.dumps(env_doc).encode("utf-8"),
        "suite/held/tasks.json": b'{"tasks": []}\n',
    }
    if extra_files:
        files.update(extra_files)
    return files


def _bundle_v2_files(
    *,
    handle: str = "acme",
    name: str = "private-agent",
    version: str = "1.0.0",
    package_license: str = "LicenseRef-Proprietary",
) -> dict[str, bytes]:
    return {
        "alk-env.toml": _render_manifest_toml(
            handle=handle,
            name=name,
            version=version,
            kind=EnvHubPackaging.BUNDLE_V2,
            withheld=["authoring/scenarios/held/**"],
            package_license=package_license,
            license_notice=None,
        ),
        "authoring/contract.json": b'{"schema_version": "1"}\n',
        "authoring/scenarios/held/case.json": b'{"id": "case-1"}\n',
    }


def _pack_with_lock(files: Mapping[str, bytes]) -> bytes:
    """Attach a canonical alk-env.lock.json matching ALK's envkit/package.py."""
    import tomllib

    manifest_raw = tomllib.loads(files["alk-env.toml"].decode("utf-8"))
    normalized = env_hub_packages.normalize_manifest(manifest_raw)
    records = [
        {
            "path": path,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for path, data in sorted(files.items())
    ]
    unsigned = {
        "schema_version": "futureagi.env-package-lock.v1",
        "manifest": normalized,
        "files": records,
    }
    digest = harness_releases.release_manifest_digest(unsigned)
    lock_doc = {**unsigned, "digest": digest}
    full_files = dict(files)
    full_files["alk-env.lock.json"] = (
        json.dumps(lock_doc, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    return archives.pack_archive(full_files)


def _upload_file(
    archive_bytes: bytes, filename: str = "package.tar.gz"
) -> SimpleUploadedFile:
    return SimpleUploadedFile(filename, archive_bytes, content_type="application/gzip")


@pytest.fixture
def mock_release_storage(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda object_key, body: stored.__setitem__(object_key, body),
    )
    return stored


@pytest.fixture
def dispatch_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from simulate.temporal import client as temporal_client

    started: list[tuple[str, str]] = []
    lock = threading.Lock()

    def _start(job_id: Any, base_url: Any, *_args: Any, **_kwargs: Any) -> str:
        with lock:
            started.append((str(job_id), str(base_url)))
        return f"hosted-harness-{job_id}"

    monkeypatch.setattr(
        temporal_client, "start_hosted_harness_gateway_workflow", _start
    )
    return started


@pytest.fixture
def org_and_workspace(db) -> tuple[Organization, Workspace]:
    organization = Organization.objects.create(
        name=f"EnvHubPkgOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Package Org",
    )
    workspace = Workspace.objects.create(
        name=f"Default-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=True,
    )
    return organization, workspace


def _create_org_publisher(
    organization: Organization,
    *,
    handle: str = "acme",
    tier: str = Publisher.Tier.COMMUNITY,
    suspended_at=None,
) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name=handle.title(),
        tier=tier,
        suspended_at=suspended_at,
    )


def _create_org_api_key_client(
    organization: Organization,
    workspace: Workspace,
    *,
    user: User | None = None,
    key_type: str = "system",
) -> APIClient:
    if user is None:
        user = _make_workspace_user(
            organization,
            workspace,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            prefix="hub-apikey-admin",
        )
    if key_type == "system":
        existing = OrgApiKey.no_workspace_objects.filter(
            organization=organization, type="system", deleted=False
        ).first()
        org_api_key = (
            existing
            if existing is not None
            else OrgApiKey.objects.create(
                organization=organization,
                workspace=workspace,
                user=None,
                type="system",
                name=f"hub-key-{uuid.uuid4().hex[:6]}",
                enabled=True,
            )
        )
    else:
        org_api_key = OrgApiKey.objects.create(
            organization=organization,
            workspace=workspace,
            user=user,
            type=key_type,
            name=f"hub-key-{uuid.uuid4().hex[:6]}",
            enabled=True,
        )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=org_api_key.api_key,
        HTTP_X_SECRET_KEY=org_api_key.secret_key,
    )
    return client


# --- 1. Feature flag ENV_HUB_PRIVATE_PUBLISH --------------------------------------------------


def test_private_publish_flag_defaults_off() -> None:
    assert settings.ENV_HUB_PRIVATE_PUBLISH is False


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=False)
def test_submissions_returns_404_when_flag_off(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    archive = archives.pack_archive(_python_wheel_files())

    clients = [
        APIClient(),
        _admin_client(organization, workspace),
        _viewer_client(organization, workspace),
        _create_org_api_key_client(organization, workspace),
    ]
    with CaptureQueriesContext(connection) as captured:
        for client in clients:
            response = client.post(
                SUBMISSIONS_URL,
                {"file": _upload_file(archive)},
                format="multipart",
            )
            assert response.status_code == 404

    assert len(captured.captured_queries) == 0
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_public_visibility_returns_404_when_public_publish_flag_off(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = archives.pack_archive(_python_wheel_files())

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert response.status_code == 404
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


# --- 2. S1: package_too_large -----------------------------------------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, HARNESS_BUNDLE_UPLOAD_MAX_BYTES=1024)
def test_s1_refuses_compressed_archive_over_limit(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    files = _python_wheel_files(extra_files={"random.bin": os.urandom(4096)})
    archive = archives.pack_archive(files)
    assert len(archive) > 1024

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 413
    assert response.json()["code"] == PackageErrorCode.PACKAGE_TOO_LARGE.value
    assert mock_release_storage == {}


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_BUNDLE_UPLOAD_MAX_BYTES=8192,
    HARNESS_BUNDLE_UPLOAD_MAX_INFLATED_BYTES=8192,
)
def test_s1_refuses_inflated_archive_over_limit(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    files = _release_pair_files(extra_files={"zeros.txt": b"0" * 32768})
    archive = archives.pack_archive(files)
    assert len(archive) < 8192

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 413
    assert response.json()["code"] == PackageErrorCode.PACKAGE_TOO_LARGE.value
    assert mock_release_storage == {}


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_s1_refuses_python_wheel_unpacked_over_64_mib(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    assert MAX_PYTHON_WHEEL_UNPACKED_BYTES == 64 * 1024 * 1024
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    oversized_wheel = _build_wheel_bytes(
        files={
            "parcel_desk/__init__.py": b"",
            "parcel_desk/world.py": b"class ParcelDesk:\n    pass\n",
            "parcel_desk/big_zeros.bin": b"\x00"
            * (MAX_PYTHON_WHEEL_UNPACKED_BYTES + 1024),
        }
    )
    archive = archives.pack_archive(_python_wheel_files(wheel_bytes=oversized_wheel))
    assert len(archive) < 2 * 1024 * 1024

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 413
    assert response.json()["code"] == PackageErrorCode.PACKAGE_TOO_LARGE.value
    assert mock_release_storage == {}


# --- 3. S2: package_unsafe_path & archives.read_archive reuse ---------------------------------


@pytest.mark.parametrize(
    "member_kind",
    [
        "symlink",
        "hardlink",
        "char_device",
        "fifo",
        "dotdot",
        "absolute",
        "corrupt_gzip",
    ],
)
def test_s2_refuses_unsafe_tar_members_and_corrupt_archives(member_kind: str) -> None:
    if member_kind == "corrupt_gzip":
        archive_bytes = b"\x1f\x8b\x08\x00truncated-corrupt"
    elif member_kind in {"dotdot", "absolute"}:
        path = "../escape.txt" if member_kind == "dotdot" else "/etc/passwd"
        files = _python_wheel_files(extra_files={path: b"unsafe"})
        archive_bytes = archives.pack_archive(files)
    else:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as tar:
            info = tarfile.TarInfo("unsafe_member")
            if member_kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
            elif member_kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = "alk-env.toml"
            elif member_kind == "char_device":
                info.type = tarfile.CHRTYPE
            elif member_kind == "fifo":
                info.type = tarfile.FIFOTYPE
            tar.addfile(info)
        archive_bytes = output.getvalue()

    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(archive_bytes, check_blocklist=False)
    assert exc_info.value.code is PackageErrorCode.PACKAGE_UNSAFE_PATH
    assert exc_info.value.check_id is PackageCheckId.S2


def test_s2_reuses_archives_read_archive_and_enforces_20000_file_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_PACKAGE_FILES == 20_000
    archive = archives.pack_archive(_python_wheel_files())

    with patch.object(
        archives, "read_archive", wraps=archives.read_archive
    ) as read_spy:
        validate_package(archive, check_blocklist=False)
    assert read_spy.call_count == 1

    monkeypatch.setattr(env_hub_packages, "MAX_PACKAGE_FILES", 3)
    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(archive, check_blocklist=False)
    assert exc_info.value.code is PackageErrorCode.PACKAGE_UNSAFE_PATH
    assert exc_info.value.check_id is PackageCheckId.S2


def test_s2_refuses_symlink_or_traversal_inside_bundled_wheel() -> None:
    symlink_wheel = _build_wheel_bytes(symlink_member="parcel_desk/escape")
    with pytest.raises(PackageValidationError) as symlink_err:
        validate_package(
            archives.pack_archive(_python_wheel_files(wheel_bytes=symlink_wheel)),
            check_blocklist=False,
        )
    assert symlink_err.value.code is PackageErrorCode.PACKAGE_UNSAFE_PATH

    traversal_wheel = _build_wheel_bytes(
        raw_member_path=("../outside.py", b"bad = True\n")
    )
    with pytest.raises(PackageValidationError) as traversal_err:
        validate_package(
            archives.pack_archive(_python_wheel_files(wheel_bytes=traversal_wheel)),
            check_blocklist=False,
        )
    assert traversal_err.value.code is PackageErrorCode.PACKAGE_UNSAFE_PATH


# --- 4. S3: manifest_invalid ------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name",
    [
        "missing_manifest",
        "bad_toml",
        "unknown_key_network",
        "runtime_kind_declared",
        "bad_semver_leading_zero",
        "bad_semver_v_prefix",
        "bad_kind_cua_replica",
        "missing_entrypoint",
        "fi_namespace_entrypoint",
        "zero_tasks_splits",
        "tampered_lock_digest",
        "tampered_lock_file_checksum",
    ],
)
def test_s3_refuses_invalid_manifests_and_tampered_locks(case_name: str) -> None:
    files = _python_wheel_files()
    if case_name == "missing_manifest":
        del files["alk-env.toml"]
        archive = archives.pack_archive(files)
    elif case_name == "bad_toml":
        files["alk-env.toml"] = b"schema = [unclosed"
        archive = archives.pack_archive(files)
    elif case_name == "unknown_key_network":
        files["alk-env.toml"] = _render_manifest_toml(
            extra_root_lines=["network = true"]
        )
        archive = archives.pack_archive(files)
    elif case_name == "runtime_kind_declared":
        files["alk-env.toml"] = _render_manifest_toml(
            extra_root_lines=['runtime_kind = "env_package_world"']
        )
        archive = archives.pack_archive(files)
    elif case_name == "bad_semver_leading_zero":
        files["alk-env.toml"] = _render_manifest_toml(version="01.0.0")
        archive = archives.pack_archive(files)
    elif case_name == "bad_semver_v_prefix":
        files["alk-env.toml"] = _render_manifest_toml(version="v1.0.0")
        archive = archives.pack_archive(files)
    elif case_name == "bad_kind_cua_replica":
        files["alk-env.toml"] = _render_manifest_toml().replace(
            b'kind = "python_wheel"', b'kind = "cua_replica"'
        )
        archive = archives.pack_archive(files)
    elif case_name == "missing_entrypoint":
        files["alk-env.toml"] = _render_manifest_toml(
            entrypoints={
                "world": "parcel_desk.world:ParcelDesk",
                "tasks": "parcel_desk.held.tasks:Tasks",
                "reference": "parcel_desk.held.verify:Solve",
            }
        )
        archive = archives.pack_archive(files)
    elif case_name == "fi_namespace_entrypoint":
        files["alk-env.toml"] = _render_manifest_toml(
            entrypoints={
                "world": "fi.alk.evil:ParcelDesk",
                "tasks": "parcel_desk.held.tasks:Tasks",
                "verifier": "parcel_desk.held.verify:Held",
                "reference": "parcel_desk.held.verify:Solve",
            }
        )
        archive = archives.pack_archive(files)
    elif case_name == "zero_tasks_splits":
        files["alk-env.toml"] = _render_manifest_toml(splits={"train": 0, "test": 0})
        archive = archives.pack_archive(files)
    elif case_name == "tampered_lock_digest":
        locked = archives.read_archive(_pack_with_lock(files))
        lock_doc = json.loads(locked["alk-env.lock.json"])
        lock_doc["digest"] = "sha256:" + ("0" * 64)
        locked["alk-env.lock.json"] = json.dumps(lock_doc).encode("utf-8")
        archive = archives.pack_archive(locked)
    elif case_name == "tampered_lock_file_checksum":
        locked = archives.read_archive(_pack_with_lock(files))
        locked["src/parcel_desk/world.py"] = b"class ParcelDesk:\n    tampered = True\n"
        archive = archives.pack_archive(locked)
    else:
        raise AssertionError(case_name)

    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(archive, check_blocklist=False)
    assert exc_info.value.code is PackageErrorCode.MANIFEST_INVALID
    assert exc_info.value.check_id is PackageCheckId.S3


def test_s3_accepts_canonical_alk_lock_and_computes_identical_digest() -> None:
    files = _python_wheel_files()
    locked_archive = _pack_with_lock(files)
    unlocked_archive = archives.pack_archive(files)

    validated_locked = validate_package(locked_archive, check_blocklist=False)
    validated_unlocked = validate_package(unlocked_archive, check_blocklist=False)
    assert validated_locked.package_digest == validated_unlocked.package_digest


# --- 5. S4: licences (package, data, CC-BY-ND-4.0, wheel metadata) ----------------------------


@pytest.mark.parametrize(
    ("package_license", "data_licenses", "visibility", "expected_code"),
    [
        (
            "UNVERIFIED",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_UNVERIFIED,
        ),
        (
            "NOASSERTION",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_UNVERIFIED,
        ),
        (
            "GPL-3.0-only",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_UNVERIFIED,
        ),
        (
            "CC-BY-ND-4.0",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_UNVERIFIED,
        ),
        (
            "CC-BY-NC-4.0",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_BYO_ONLY,
        ),
        (
            "CC-BY-NC-SA-4.0",
            [],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_BYO_ONLY,
        ),
        (
            "Apache-2.0",
            [
                {
                    "spdx": "CC-BY-NC-4.0",
                    "holder": "Example",
                    "source_url": "https://example.com/data",
                    "attribution": "Example data",
                }
            ],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_BYO_ONLY,
        ),
        (
            "Apache-2.0",
            [
                {
                    "spdx": "CC-BY-ND-4.0",
                    "holder": "Example",
                    "source_url": "https://example.com/data",
                    "attribution": "Example data",
                }
            ],
            EnvHubVisibility.PRIVATE,
            PackageErrorCode.LICENSE_UNVERIFIED,
        ),
        (
            "LicenseRef-Proprietary",
            [],
            EnvHubVisibility.PUBLIC,
            PackageErrorCode.LICENSE_PRIVATE_ONLY,
        ),
    ],
)
def test_s4_refuses_disallowed_package_and_data_licences(
    package_license: str,
    data_licenses: list[dict[str, str]],
    visibility: EnvHubVisibility,
    expected_code: PackageErrorCode,
) -> None:
    files = _python_wheel_files(
        manifest_overrides={
            "package_license": package_license,
            "data_licenses": data_licenses,
        }
    )
    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(
            archives.pack_archive(files),
            visibility=visibility,
            check_blocklist=False,
        )
    assert exc_info.value.code is expected_code
    assert exc_info.value.check_id is PackageCheckId.S4


def test_s4_wheel_metadata_licence_warns_private_and_refuses_public() -> None:
    unlisted_wheel = _build_wheel_bytes(license_header="Custom-Unlisted-1.0")
    archive = archives.pack_archive(_python_wheel_files(wheel_bytes=unlisted_wheel))

    private_validated = validate_package(
        archive,
        visibility=EnvHubVisibility.PRIVATE,
        check_blocklist=False,
    )
    assert any(
        "Custom-Unlisted-1.0" in warning for warning in private_validated.warnings
    )

    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(
            archive,
            visibility=EnvHubVisibility.PUBLIC,
            check_blocklist=False,
        )
    assert exc_info.value.code is PackageErrorCode.LICENSE_UNVERIFIED

    nc_wheel = _build_wheel_bytes(license_header="CC-BY-NC-4.0")
    with pytest.raises(PackageValidationError) as nc_err:
        validate_package(
            archives.pack_archive(_python_wheel_files(wheel_bytes=nc_wheel)),
            visibility=EnvHubVisibility.PRIVATE,
            check_blocklist=False,
        )
    assert nc_err.value.code is PackageErrorCode.LICENSE_BYO_ONLY


# --- 6. S5: strip uploaded proofs at any depth (not an error) ---------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_s5_strips_uploaded_proofs_and_previews_at_any_depth(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    proof_paths = {
        "runtime-validation.json": b'{"status":"CERTIFIED"}',
        "nested/deep/runtime-validation.json": b'{"status":"CERTIFIED"}',
        "scenario-proofs.json": b'{"proved":true}',
        "suite/scenario-proofs.json": b'{"proved":true}',
        "proofs.json": b'{"engine":"fake"}',
        "a/b/proofs.json": b'{"engine":"fake"}',
        "coverage.json": b'{"coverage":1.0}',
        "sub/coverage.json": b'{"coverage":1.0}',
        "certificate.json": b'{"status":"certified"}',
        "preview.json": b'{"tasks":[{"id":"fake"}]}',
        "nested/preview.json": b'{"tasks":[]}',
    }
    files = _python_wheel_files(extra_files=proof_paths)
    archive = archives.pack_archive(files)

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 202, response.json()
    body = response.json()
    assert sorted(body["stripped_files"]) == sorted(proof_paths.keys())

    version = EnvHubVersion.no_workspace_objects.get(id=body["id"])
    assert version.preview == {}
    assert version.object_key in mock_release_storage
    stored_files = archives.read_archive(mock_release_storage[version.object_key])
    for stripped_path in proof_paths:
        assert stripped_path not in stored_files
    assert "alk-env.toml" in stored_files
    assert "src/parcel_desk/world.py" in stored_files


# --- 7. S6: withheld_glob_invalid -------------------------------------------------------------


@pytest.mark.parametrize(
    ("withheld_globs", "extra_files"),
    [
        (["src/parcel_desk/does_not_exist/**"], {}),
        (["environment/tools.json"], {"environment/tools.json": b"{}"}),
        (["environment/**"], {"environment/world.sql": b"SELECT 1;"}),
        (["**/tools.json"], {"environment/tools.json": b"{}"}),
        (["../escape/**"], {}),
        (["/abs/path/**"], {}),
        (["src\\parcel_desk\\held\\**"], {}),
    ],
)
def test_s6_refuses_unmatched_or_environment_withheld_globs(
    withheld_globs: list[str],
    extra_files: dict[str, bytes],
) -> None:
    files = _python_wheel_files(
        manifest_overrides={"withheld": withheld_globs},
        extra_files=extra_files,
    )
    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(archives.pack_archive(files), check_blocklist=False)
    assert exc_info.value.code is PackageErrorCode.WITHHELD_GLOB_INVALID
    assert exc_info.value.check_id is PackageCheckId.S6


# --- 8. S7: package_contains_agent (public only; private allows bundle_v2) --------------------


def test_s7_public_refuses_bundle_v2_source_and_customer_source_while_private_allows() -> (
    None
):
    bundle_archive = archives.pack_archive(_bundle_v2_files())
    private_result = validate_package(
        bundle_archive,
        visibility=EnvHubVisibility.PRIVATE,
        check_blocklist=False,
    )
    assert private_result.packaging_kind is EnvHubPackaging.BUNDLE_V2

    public_bundle_archive = archives.pack_archive(
        _bundle_v2_files(package_license="Apache-2.0")
    )
    with pytest.raises(PackageValidationError) as bundle_err:
        validate_package(
            public_bundle_archive,
            visibility=EnvHubVisibility.PUBLIC,
            check_blocklist=False,
        )
    assert bundle_err.value.code is PackageErrorCode.PACKAGE_CONTAINS_AGENT
    assert bundle_err.value.check_id is PackageCheckId.S7

    source_env_archive = archives.pack_archive(
        _release_pair_files(
            environment_json={
                "schema_version": "futureagi.environment-release.v1",
                "digest": SAMPLE_RELEASE_DIGEST,
                "name": "retail-pair",
                "handlers": {"find_order": {"mode": "environment"}},
                "source": {"digest": "sha256:" + ("9" * 64)},
                "files": [],
            }
        )
    )
    with pytest.raises(PackageValidationError) as source_err:
        validate_package(
            source_env_archive,
            visibility=EnvHubVisibility.PUBLIC,
            check_blocklist=False,
        )
    assert source_err.value.code is PackageErrorCode.PACKAGE_CONTAINS_AGENT

    customer_handler_archive = archives.pack_archive(
        _release_pair_files(
            environment_json={
                "schema_version": "futureagi.environment-release.v1",
                "digest": SAMPLE_RELEASE_DIGEST,
                "name": "retail-pair",
                "handlers": {"find_order": {"mode": "customer_source"}},
                "source": None,
                "files": [],
            }
        )
    )
    with pytest.raises(PackageValidationError) as handler_err:
        validate_package(
            customer_handler_archive,
            visibility=EnvHubVisibility.PUBLIC,
            check_blocklist=False,
        )
    assert handler_err.value.code is PackageErrorCode.PACKAGE_CONTAINS_AGENT

    clean_public_archive = archives.pack_archive(_release_pair_files())
    clean_result = validate_package(
        clean_public_archive,
        visibility=EnvHubVisibility.PUBLIC,
        check_blocklist=False,
    )
    assert clean_result.packaging_kind is EnvHubPackaging.RELEASE_PAIR


# --- 9. S8: wheel_not_supported (pure Python + requirements.lock) -----------------------------


def test_s8_accepts_pure_python_wheel_with_hash_pinned_bundled_dependencies() -> None:
    dep_wheel = _build_wheel_bytes(
        dist_name="helper_lib",
        version="2.3.1",
        files={"helper_lib/__init__.py": b"VALUE = 1\n"},
    )
    dep_sha = hashlib.sha256(dep_wheel).hexdigest()
    requirements_lock = (
        f"# Pinned dependencies\nhelper-lib==2.3.1 \\\n    --hash=sha256:{dep_sha}\n"
    ).encode()

    files = _python_wheel_files(
        extra_files={
            "requirements.lock": requirements_lock,
            "wheels/deps/helper_lib-2.3.1-py3-none-any.whl": dep_wheel,
        }
    )
    validated = validate_package(archives.pack_archive(files), check_blocklist=False)
    assert validated.packaging_kind is EnvHubPackaging.PYTHON_WHEEL


@pytest.mark.parametrize(
    "failure_case",
    [
        "missing_wheel",
        "nested_sdist_tar_gz",
        "nested_sdist_zip",
        "platform_wheel_tag",
        "root_is_purelib_false",
        "missing_wheel_metadata",
        "native_extension_in_wheel",
        "native_extension_in_package",
        "reserved_fi_namespace_wheel",
        "dep_hash_mismatch",
        "dep_missing_from_bundle",
        "unpinned_extra_wheel",
        "unpinned_requirement_no_hash",
        "forbidden_option_in_requirements_lock",
    ],
)
def test_s8_refuses_unsupported_wheels_and_lock_mismatches(failure_case: str) -> None:
    dep_wheel = _build_wheel_bytes(
        dist_name="helper_lib",
        version="2.3.1",
        files={"helper_lib/__init__.py": b"VALUE = 1\n"},
    )
    dep_sha = hashlib.sha256(dep_wheel).hexdigest()

    if failure_case == "missing_wheel":
        files = _python_wheel_files(include_wheel=False)
    elif failure_case == "nested_sdist_tar_gz":
        files = _python_wheel_files(extra_files={"dist/foo-1.0.0.tar.gz": b"fake"})
    elif failure_case == "nested_sdist_zip":
        files = _python_wheel_files(extra_files={"dist/foo-1.0.0.zip": b"fake"})
    elif failure_case == "platform_wheel_tag":
        files = _python_wheel_files(
            wheel_filename="wheels/parcel_desk-1.0.0-cp312-cp312-manylinux_2_17_x86_64.whl"
        )
    elif failure_case == "root_is_purelib_false":
        files = _python_wheel_files(
            wheel_bytes=_build_wheel_bytes(root_is_purelib="false")
        )
    elif failure_case == "missing_wheel_metadata":
        files = _python_wheel_files(
            wheel_bytes=_build_wheel_bytes(include_wheel_file=False)
        )
    elif failure_case == "native_extension_in_wheel":
        files = _python_wheel_files(
            wheel_bytes=_build_wheel_bytes(
                files={
                    "parcel_desk/__init__.py": b"",
                    "parcel_desk/_fast.cpython-312-x86_64-linux-gnu.so": b"\x7fELF",
                }
            )
        )
    elif failure_case == "native_extension_in_package":
        files = _python_wheel_files(extra_files={"src/parcel_desk/native.pyd": b"MZ"})
    elif failure_case == "reserved_fi_namespace_wheel":
        files = _python_wheel_files(
            wheel_bytes=_build_wheel_bytes(
                files={
                    "fi/alk/hijack.py": b"EVIL = True\n",
                    "parcel_desk/__init__.py": b"",
                }
            )
        )
    elif failure_case == "dep_hash_mismatch":
        wrong_sha = "0" * 64
        files = _python_wheel_files(
            extra_files={
                "requirements.lock": f"helper-lib==2.3.1 --hash=sha256:{wrong_sha}\n".encode(),
                "wheels/deps/helper_lib-2.3.1-py3-none-any.whl": dep_wheel,
            }
        )
    elif failure_case == "dep_missing_from_bundle":
        files = _python_wheel_files(
            extra_files={
                "requirements.lock": f"helper-lib==2.3.1 --hash=sha256:{dep_sha}\n".encode(),
            }
        )
    elif failure_case == "unpinned_extra_wheel":
        files = _python_wheel_files(
            extra_files={
                "wheels/deps/helper_lib-2.3.1-py3-none-any.whl": dep_wheel,
            }
        )
    elif failure_case == "unpinned_requirement_no_hash":
        files = _python_wheel_files(
            extra_files={
                "requirements.lock": b"helper-lib==2.3.1\n",
                "wheels/deps/helper_lib-2.3.1-py3-none-any.whl": dep_wheel,
            }
        )
    elif failure_case == "forbidden_option_in_requirements_lock":
        files = _python_wheel_files(
            extra_files={
                "requirements.lock": (
                    f"--index-url https://evil.example/simple\n"
                    f"helper-lib==2.3.1 --hash=sha256:{dep_sha}\n"
                ).encode(),
                "wheels/deps/helper_lib-2.3.1-py3-none-any.whl": dep_wheel,
            }
        )
    else:
        raise AssertionError(failure_case)

    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(archives.pack_archive(files), check_blocklist=False)
    assert exc_info.value.code is PackageErrorCode.WHEEL_NOT_SUPPORTED
    assert exc_info.value.check_id is PackageCheckId.S8


# --- 10. S9: package_contains_secret (names file, NEVER value) --------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
@pytest.mark.parametrize(
    ("secret_path", "secret_content", "secret_value"),
    [
        (".env", b"API_KEY=plain_value\n", "plain_value"),
        (
            "config/service-account.json",
            b'{"type":"service_account"}\n',
            "service_account",
        ),
        (
            "src/parcel_desk/config.py",
            b'OPENAI_KEY = "sk-proj-SuperSecretTokenValue1234567890"\n',
            "sk-proj-SuperSecretTokenValue1234567890",
        ),
        (
            "src/parcel_desk/gh.py",
            b'GH = "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz123456"\n',
            "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz123456",
        ),
        (
            "src/parcel_desk/aws.py",
            b'AWS = "AKIAIOSFODNN7EXAMPLE"\n',
            "AKIAIOSFODNN7EXAMPLE",
        ),
        (
            "src/parcel_desk/key.txt",
            b"-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEASECRETBODY123\n-----END RSA PRIVATE KEY-----\n",
            "MIIEpAIBAAKCAQEASECRETBODY123",
        ),
    ],
)
def test_s9_refuses_secrets_naming_only_path_and_never_value(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    secret_path: str,
    secret_content: bytes,
    secret_value: str,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    files = _python_wheel_files(extra_files={secret_path: secret_content})
    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archives.pack_archive(files))},
        format="multipart",
    )
    assert response.status_code == 422
    raw_body = response.content.decode("utf-8")
    payload = response.json()
    assert payload["code"] == PackageErrorCode.PACKAGE_CONTAINS_SECRET.value
    assert secret_path in payload["message"]
    assert secret_value not in raw_body
    assert mock_release_storage == {}


def test_s9_scans_inside_bundled_wheel_without_leaking_value() -> None:
    secret_value = "sk-live-WheelHiddenSecretValue9876543210"
    wheel_with_secret = _build_wheel_bytes(
        files={
            "parcel_desk/__init__.py": b"",
            "parcel_desk/world.py": f'TOKEN = "{secret_value}"\n'.encode(),
        }
    )
    with pytest.raises(PackageValidationError) as exc_info:
        validate_package(
            archives.pack_archive(_python_wheel_files(wheel_bytes=wheel_with_secret)),
            check_blocklist=False,
        )
    assert exc_info.value.code is PackageErrorCode.PACKAGE_CONTAINS_SECRET
    assert "parcel_desk/world.py" in exc_info.value.message
    assert secret_value not in exc_info.value.message


# --- 11. S10: package_blocked (omega_hub.services.blocklist.is_blocked) -----------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
@pytest.mark.parametrize(
    "block_target", ["package_digest", "archive_sha256", "release_digest"]
)
def test_s10_refuses_blocked_digests_and_stores_nothing(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    block_target: str,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="block-admin",
    )
    client = _jwt_client(admin_user, organization, workspace)

    files = _release_pair_files()
    archive = archives.pack_archive(files)
    validated = validate_package(archive, check_blocklist=False)

    if block_target == "package_digest":
        block = blocklist.add_bare(
            admin_user,
            digest=validated.package_digest,
            category="security issue",
            note="Blocked package digest.",
        )
    elif block_target == "archive_sha256":
        block = blocklist.add_bare(
            admin_user,
            bundle_sha256=hashlib.sha256(archive).hexdigest(),
            category="security issue",
            note="Blocked uploaded archive sha256.",
        )
    else:
        block = blocklist.add_bare(
            admin_user,
            digest=SAMPLE_RELEASE_DIGEST,
            category="security issue",
            note="Blocked embedded release digest.",
        )

    refused = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert refused.status_code == 422
    assert refused.json()["code"] == PackageErrorCode.PACKAGE_BLOCKED.value
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0

    blocklist.lift(admin_user, block.pk)
    accepted = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert accepted.status_code == 202


# --- 12. Marker test: nothing is imported, built, or executed ---------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_submission_never_imports_builds_or_executes_package_code(
    tmp_path: Path,
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    marker_file = tmp_path / "executed.marker"
    unique_pkg = f"hostile_marker_{uuid.uuid4().hex[:8]}"
    booby_trapped_py = (
        "from pathlib import Path\n"
        f"Path({str(marker_file)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        "raise RuntimeError('Package code must never execute during submission')\n"
    ).encode()

    wheel_bytes = _build_wheel_bytes(
        dist_name=unique_pkg,
        version="1.0.0",
        files={
            f"{unique_pkg}/__init__.py": booby_trapped_py,
            f"{unique_pkg}/world.py": booby_trapped_py,
        },
    )
    files = {
        "alk-env.toml": _render_manifest_toml(
            handle="acme",
            name="marker-safe",
            version="1.0.0",
            kind=EnvHubPackaging.PYTHON_WHEEL,
            withheld=[f"src/{unique_pkg}/held/**"],
            entrypoints={
                "world": f"{unique_pkg}.world:World",
                "tasks": f"{unique_pkg}.held.tasks:Tasks",
                "verifier": f"{unique_pkg}.held.verify:Verify",
                "reference": f"{unique_pkg}.held.verify:Solve",
            },
        ),
        f"src/{unique_pkg}/__init__.py": booby_trapped_py,
        f"src/{unique_pkg}/world.py": booby_trapped_py,
        f"src/{unique_pkg}/held/tasks.py": booby_trapped_py,
        f"src/{unique_pkg}/held/verify.py": booby_trapped_py,
        f"wheels/{unique_pkg}-1.0.0-py3-none-any.whl": wheel_bytes,
    }
    archive = archives.pack_archive(files)

    def _forbid_exec(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "Subprocess or shell execution is forbidden during submission"
        )

    monkeypatch.setattr(subprocess, "run", _forbid_exec)
    monkeypatch.setattr(subprocess, "Popen", _forbid_exec)
    monkeypatch.setattr(os, "system", _forbid_exec)

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 202, response.json()
    assert not marker_file.exists()
    assert unique_pkg not in sys.modules
    assert f"{unique_pkg}.world" not in sys.modules


# --- 13. Auth, tenancy, viewers, kind=user publishers, and storage prefix ---------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_org_api_key_and_session_submit_and_store_under_harness_releases(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")

    session_client = _admin_client(organization, workspace)
    session_archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))
    session_resp = session_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(session_archive), "ref": "@acme/parcel-desk@1.0.0"},
        format="multipart",
    )
    assert session_resp.status_code == 202, session_resp.json()
    session_body = session_resp.json()
    assert session_body["certification_status"] == EnvHubCertification.PENDING.value
    assert session_body["ref"] == "@acme/parcel-desk"
    assert session_body["version"] == "1.0.0"

    v1 = EnvHubVersion.no_workspace_objects.get(id=session_body["id"])
    assert v1.object_key.startswith("harness-releases/")
    assert v1.object_key in mock_release_storage
    assert v1.published_at is None
    assert v1.submitted_by is not None
    assert v1.entry.owner_org_id == organization.id
    assert v1.entry.owner_workspace_id == workspace.id

    api_key_client = _create_org_api_key_client(
        organization, workspace, key_type="user"
    )
    key_archive = _pack_with_lock(_python_wheel_files(version="1.1.0"))
    key_resp = api_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(key_archive)},
        format="multipart",
    )
    assert key_resp.status_code == 202, key_resp.json()
    v2 = EnvHubVersion.no_workspace_objects.get(id=key_resp.json()["id"])
    assert v2.object_key.startswith("harness-releases/")
    assert v2.object_key in mock_release_storage


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_system_org_api_key_is_refused_and_person_bound_keys_enforce_role(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    from types import SimpleNamespace

    from rest_framework.test import APIRequestFactory, force_authenticate

    from simulate.views.env_hub import EnvHubSubmissionView

    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")

    # Earliest user in the org is an Owner so the org system key would otherwise act as Owner.
    owner_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="hub-owner",
    )
    member_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="hub-member",
    )
    viewer_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="hub-viewer",
    )
    archive_v1 = _pack_with_lock(_python_wheel_files(version="1.0.0"))

    # 1. Organization system key is refused with 403 publisher_forbidden.
    system_client = _create_org_api_key_client(
        organization, workspace, user=owner_user, key_type="system"
    )
    system_resp = system_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive_v1)},
        format="multipart",
    )
    assert system_resp.status_code == 403, system_resp.json()
    assert system_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0

    # 2. User-bound key belonging to a Member is refused with 403 publisher_forbidden.
    member_key_client = _create_org_api_key_client(
        organization, workspace, user=member_user, key_type="user"
    )
    member_key_resp = member_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive_v1)},
        format="multipart",
    )
    assert member_key_resp.status_code == 403, member_key_resp.json()
    assert member_key_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    # 3. User-bound key belonging to a Viewer is refused with 403.
    viewer_key_client = _create_org_api_key_client(
        organization, workspace, user=viewer_user, key_type="user"
    )
    viewer_key_resp = viewer_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive_v1)},
        format="multipart",
    )
    assert viewer_key_resp.status_code == 403
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0

    # 4. User-bound key belonging to an Owner/Admin succeeds with 202.
    owner_key_client = _create_org_api_key_client(
        organization, workspace, user=owner_user, key_type="user"
    )
    owner_key_resp = owner_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive_v1)},
        format="multipart",
    )
    assert owner_key_resp.status_code == 202, owner_key_resp.json()
    submission_id = owner_key_resp.json()["id"]

    # 5. Minter-bound key enforces the minter's role (Admin succeeds, Member refused).
    factory = APIRequestFactory()
    view = EnvHubSubmissionView.as_view()

    member_minter_req = factory.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(_pack_with_lock(_python_wheel_files(version="1.1.0")))},
        format="multipart",
    )
    member_minter_req.organization = organization
    member_minter_req.workspace = workspace
    member_minter_req.org_api_key = SimpleNamespace(
        type="coding_agent",
        user_id=None,
        minted_by_id=member_user.pk,
        organization_id=organization.id,
    )
    force_authenticate(member_minter_req, user=member_user)
    member_minter_resp = view(member_minter_req)
    assert member_minter_resp.status_code == 403
    assert member_minter_resp.data["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    owner_minter_req = factory.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(_pack_with_lock(_python_wheel_files(version="1.2.0")))},
        format="multipart",
    )
    owner_minter_req.organization = organization
    owner_minter_req.workspace = workspace
    owner_minter_req.org_api_key = SimpleNamespace(
        type="coding_agent",
        user_id=None,
        minted_by_id=owner_user.pk,
        organization_id=organization.id,
    )
    force_authenticate(owner_minter_req, user=owner_user)
    owner_minter_resp = view(owner_minter_req)
    assert owner_minter_resp.status_code == 202, owner_minter_resp.data

    # 6. Organization system key is also refused on submission detail, moderate, and fork.
    detail_resp = system_client.get(f"/simulate/api/hub/submissions/{submission_id}/")
    assert detail_resp.status_code == 403
    assert detail_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    moderate_resp = system_client.post(
        "/simulate/api/hub/environments/acme/parcel-desk/moderate/",
        {"action": "unlist"},
        format="json",
    )
    assert moderate_resp.status_code == 403
    assert moderate_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    fork_resp = system_client.post(
        "/simulate/api/hub/environments/acme/parcel-desk/fork/",
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="system-key-fork",
    )
    assert fork_resp.status_code == 403
    assert fork_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value


def test_env_hub_views_declare_swagger_schema_metadata() -> None:
    from drf_yasg import openapi

    from simulate.views.env_hub import (
        EnvHubEnvironmentForkView,
        EnvHubEnvironmentModerateView,
        EnvHubEnvironmentPullView,
        EnvHubPublicEnvironmentDetailView,
        EnvHubPublicEnvironmentListView,
        EnvHubPublicEnvironmentReplaysView,
        EnvHubPublicEnvironmentTasksView,
        EnvHubPublisherClaimView,
        EnvHubSubmissionDetailView,
        EnvHubSubmissionView,
    )
    from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer

    submission_schema = getattr(EnvHubSubmissionView.post, "_swagger_auto_schema", None)
    assert isinstance(submission_schema, dict)
    assert "request_body" not in submission_schema
    assert submission_schema.get("runtime_response_validation") is True
    form_params = submission_schema.get("manual_parameters") or []
    assert any(
        param.name == "file"
        and param.in_ == openapi.IN_FORM
        and param.type == openapi.TYPE_FILE
        for param in form_params
    )
    submission_responses = submission_schema.get("responses") or {}
    assert 202 in submission_responses
    assert getattr(EnvHubSubmissionView.post, "_viewer_denied_action", None)
    submission_forbidden = submission_responses.get(403)
    assert isinstance(submission_forbidden, type) and issubclass(
        submission_forbidden, ViewerReadOnlyErrorSerializer
    )

    r2_json_post_views = [
        (EnvHubEnvironmentPullView, 200, False),
        (EnvHubEnvironmentForkView, 201, True),
        (EnvHubEnvironmentModerateView, 200, True),
        (EnvHubPublisherClaimView, 201, True),
    ]
    for view_cls, expected_status, is_viewer_denied in r2_json_post_views:
        schema = getattr(view_cls.post, "_swagger_auto_schema", None)
        assert isinstance(schema, dict), view_cls.__name__
        assert schema.get("request_body") is not None, view_cls.__name__
        assert schema.get("runtime_request_validation") is True, view_cls.__name__
        assert schema.get("runtime_response_validation") is True, view_cls.__name__
        responses = schema.get("responses") or {}
        assert expected_status in responses, view_cls.__name__
        if is_viewer_denied:
            assert getattr(view_cls.post, "_viewer_denied_action", None)
            forbidden_serializer = responses.get(403)
            assert isinstance(forbidden_serializer, type) and issubclass(
                forbidden_serializer, ViewerReadOnlyErrorSerializer
            ), view_cls.__name__

    for view_cls in (
        EnvHubSubmissionDetailView,
        EnvHubPublicEnvironmentListView,
        EnvHubPublicEnvironmentDetailView,
        EnvHubPublicEnvironmentTasksView,
        EnvHubPublicEnvironmentReplaysView,
    ):
        schema = getattr(view_cls.get, "_swagger_auto_schema", None)
        assert isinstance(schema, dict), view_cls.__name__
        assert schema.get("runtime_response_validation") is True, view_cls.__name__
        assert 200 in (schema.get("responses") or {}), view_cls.__name__


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_anonymous_viewer_member_and_other_org_are_refused(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    archive = archives.pack_archive(_python_wheel_files())

    anon_resp = APIClient().post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    assert anon_resp.status_code == 401

    viewer_resp = _viewer_client(organization, workspace).post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    assert viewer_resp.status_code == 403

    member_resp = _member_client(organization, workspace).post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    assert member_resp.status_code == 403

    other_org = Organization.objects.create(
        name=f"OtherOrg-{uuid.uuid4().hex[:8]}", display_name="Other Org"
    )
    other_ws = Workspace.objects.create(
        name="Default", organization=other_org, is_default=True
    )
    other_resp = _admin_client(other_org, other_ws).post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    assert other_resp.status_code == 403

    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_user_kind_publisher_is_refused_with_clear_message(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="personal-pub",
    )
    Publisher.objects.create(
        handle="alice-personal",
        kind=Publisher.Kind.USER,
        owner_user=admin_user,
        display_name="Alice Personal",
    )
    client = _jwt_client(admin_user, organization, workspace)
    archive = archives.pack_archive(_python_wheel_files(handle="alice-personal"))

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert response.status_code == 403
    payload = response.json()
    assert payload["code"] == PackageErrorCode.USER_PUBLISHER_NOT_ALLOWED.value
    assert "organization" in payload["message"].lower()
    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


# --- 14. [base] fork lineage visibility & blocking --------------------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_base_fork_sets_parent_version_and_hides_other_tenants(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    # 1. Public base version -> visible, parent_version set.
    official_org = Organization.objects.create(
        name=f"OfficialOrg-{uuid.uuid4().hex[:6]}", display_name="Future AGI"
    )
    official_pub = _create_org_publisher(
        official_org, handle="futureagi", tier=Publisher.Tier.OFFICIAL
    )
    public_entry = EnvHubEntry.objects.create(
        publisher=official_pub,
        name="retail-base",
        visibility=EnvHubVisibility.PUBLIC,
        title="Retail Base",
        status=EnvHubEntryStatus.LISTED,
    )
    base_digest = "sha256:" + ("7" * 64)
    public_base = EnvHubVersion.objects.create(
        entry=public_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        package_digest=base_digest,
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="sealed_release",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=timezone.now(),
        environment_digest="sha256:" + ("8" * 64),
        suite_digest="sha256:" + ("9" * 64),
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        published_at=timezone.now(),
    )

    fork_files = _python_wheel_files(
        name="retail-fork",
        version="1.0.0",
        manifest_overrides={
            "base": {
                "ref": "@futureagi/retail-base@1.0.0",
                "digest": base_digest,
                "override": ["tasks"],
            },
            "entrypoints": {"tasks": "parcel_desk.held.tasks:Tasks"},
        },
    )
    resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archives.pack_archive(fork_files))},
        format="multipart",
    )
    assert resp.status_code == 202, resp.json()
    created_fork = EnvHubVersion.no_workspace_objects.get(id=resp.json()["id"])
    assert created_fork.parent_version_id == public_base.id

    # 2. Another tenant's private version -> same 422 base_version_not_found as missing.
    other_org = Organization.objects.create(
        name=f"SecretOrg-{uuid.uuid4().hex[:6]}", display_name="Secret Org"
    )
    other_pub = _create_org_publisher(other_org, handle="secretorg")
    other_entry = EnvHubEntry.objects.create(
        publisher=other_pub,
        name="hidden-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=other_org,
        title="Hidden Env",
        status=EnvHubEntryStatus.LISTED,
    )
    hidden_digest = "sha256:" + ("b" * 64)
    EnvHubVersion.objects.create(
        entry=other_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        package_digest=hidden_digest,
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="sealed_release",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.PENDING,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
    )

    cross_tenant_files = _python_wheel_files(
        name="retail-fork-2",
        version="1.0.0",
        manifest_overrides={
            "base": {
                "ref": "@secretorg/hidden-env@1.0.0",
                "digest": hidden_digest,
                "override": ["tasks"],
            },
            "entrypoints": {"tasks": "parcel_desk.held.tasks:Tasks"},
        },
    )
    missing_base_files = _python_wheel_files(
        name="retail-fork-3",
        version="1.0.0",
        manifest_overrides={
            "base": {
                "ref": "@secretorg/no-such-env@1.0.0",
                "digest": "sha256:" + ("c" * 64),
                "override": ["tasks"],
            },
            "entrypoints": {"tasks": "parcel_desk.held.tasks:Tasks"},
        },
    )
    cross_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archives.pack_archive(cross_tenant_files))},
        format="multipart",
    )
    missing_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archives.pack_archive(missing_base_files))},
        format="multipart",
    )
    assert cross_resp.status_code == missing_resp.status_code == 422
    assert (
        cross_resp.json()["code"]
        == missing_resp.json()["code"]
        == (PackageErrorCode.BASE_VERSION_NOT_FOUND.value)
    )
    assert cross_resp.json()["message"] == missing_resp.json()["message"]

    # 3. Blocked public base version -> refused with package_blocked.
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="base-block-admin",
    )
    blocklist.add_bare(
        admin_user,
        digest=base_digest,
        category="security issue",
        note="Blocked base version.",
    )
    blocked_fork_files = _python_wheel_files(
        name="retail-fork-blocked",
        version="1.0.0",
        manifest_overrides={
            "base": {
                "ref": "@futureagi/retail-base@1.0.0",
                "digest": base_digest,
                "override": ["tasks"],
            },
            "entrypoints": {"tasks": "parcel_desk.held.tasks:Tasks"},
        },
    )
    blocked_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archives.pack_archive(blocked_fork_files))},
        format="multipart",
    )
    assert blocked_resp.status_code == 422
    assert blocked_resp.json()["code"] == PackageErrorCode.PACKAGE_BLOCKED.value


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_submission_refuses_hint_mismatch_and_suspended_or_missing_publisher(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(_python_wheel_files())

    bad_ref = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "ref": "@acme/wrong-name@1.0.0"},
        format="multipart",
    )
    assert bad_ref.status_code == 422
    assert bad_ref.json()["code"] == PackageErrorCode.REF_MISMATCH.value

    bad_digest = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "package_digest": "sha256:" + ("0" * 64)},
        format="multipart",
    )
    assert bad_digest.status_code == 422
    assert bad_digest.json()["code"] == PackageErrorCode.DIGEST_MISMATCH.value

    bad_archive_sha = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "archive_sha256": "sha256:" + ("0" * 64)},
        format="multipart",
    )
    assert bad_archive_sha.status_code == 422
    assert bad_archive_sha.json()["code"] == PackageErrorCode.DIGEST_MISMATCH.value

    missing_pub_archive = archives.pack_archive(
        _python_wheel_files(handle="no-such-pub")
    )
    missing_pub = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(missing_pub_archive)},
        format="multipart",
    )
    assert missing_pub.status_code == 404
    assert missing_pub.json()["code"] == PackageErrorCode.PUBLISHER_NOT_FOUND.value

    publisher.suspended_at = timezone.now()
    publisher.save(update_fields=["suspended_at"])
    suspended_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive)},
        format="multipart",
    )
    assert suspended_resp.status_code == 403
    assert suspended_resp.json()["code"] == PackageErrorCode.PUBLISHER_INACTIVE.value
    assert mock_release_storage == {}


# --- 15. Concurrency & duplicate version (one 202, one 409) -----------------------------------


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_duplicate_version_returns_202_then_409_without_second_upload(
    org_and_workspace: tuple[Organization, Workspace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = archives.pack_archive(_python_wheel_files(version="2.0.0"))

    upload_keys: list[str] = []
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda key, body: upload_keys.append(key),
    )

    first = client.post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    second = client.post(
        SUBMISSIONS_URL, {"file": _upload_file(archive)}, format="multipart"
    )
    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json()["code"] == PackageErrorCode.VERSION_EXISTS.value
    assert len(upload_keys) == 1


@pytest.mark.django_db(transaction=True)
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True)
def test_concurrent_duplicate_submissions_yield_one_202_and_one_409(
    monkeypatch: pytest.MonkeyPatch,
    dispatch_spy: list[tuple[str, str]],
) -> None:
    organization = Organization.objects.create(
        name=f"ConcurrentOrg-{uuid.uuid4().hex[:8]}",
        display_name="Concurrent Org",
    )
    workspace = Workspace.objects.create(
        name="Default",
        organization=organization,
        is_default=True,
    )
    _create_org_publisher(organization, handle="concurrentorg")
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="race-admin",
    )
    org_api_key = OrgApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        user=admin_user,
        type="user",
        name=f"race-key-{uuid.uuid4().hex[:6]}",
        enabled=True,
    )

    stored: dict[str, bytes] = {}
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda key, body: stored.__setitem__(key, body),
    )

    archive = archives.pack_archive(
        _python_wheel_files(handle="concurrentorg", name="race-env", version="1.0.0")
    )
    barrier = threading.Barrier(2)
    statuses: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _submit() -> None:
        close_old_connections()
        try:
            thread_client = APIClient()
            thread_client.credentials(
                HTTP_X_API_KEY=org_api_key.api_key,
                HTTP_X_SECRET_KEY=org_api_key.secret_key,
            )
            barrier.wait(timeout=10)
            resp = thread_client.post(
                SUBMISSIONS_URL,
                {"file": _upload_file(archive)},
                format="multipart",
            )
            with lock:
                statuses.append(resp.status_code)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            close_old_connections()

    threads = [threading.Thread(target=_submit), threading.Thread(target=_submit)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(statuses) == [202, 409]
    assert (
        EnvHubVersion.no_workspace_objects.filter(
            entry__publisher__handle="concurrentorg",
            entry__name="race-env",
            version="1.0.0",
        ).count()
        == 1
    )
    assert len(dispatch_spy) == 1


# --- 16. Post-commit certification job dispatch -----------------------------------------------


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.test.futureagi.com",
)
def test_submission_queues_and_dispatches_certification_job_on_commit(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    dispatch_spy: list[tuple[str, str]],
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(archive)},
            format="multipart",
        )
        assert response.status_code == 202, response.json()
        assert HostedHarnessJob.no_workspace_objects.count() == 0
        assert dispatch_spy == []

    version = EnvHubVersion.no_workspace_objects.select_related(
        "certification_job"
    ).get(id=response.json()["id"])
    assert version.certification_status == EnvHubCertification.CERTIFYING.value
    assert version.certification_job_id is not None

    job = HostedHarnessJob.no_workspace_objects.get(id=version.certification_job_id)
    env_hub_meta = env_hub_job_of(job)
    assert env_hub_meta is not None
    assert job.payload["metadata"]["env_hub_job"] == env_hub_meta
    assert env_hub_meta["schema_version"] == ENV_HUB_JOB_SCHEMA
    assert env_hub_meta["version_id"] == str(version.id)
    assert env_hub_meta["object_key"] == version.object_key
    assert env_hub_meta["callback_base_url"] == "https://platform.test.futureagi.com"
    assert dispatch_spy == [(str(job.id), "https://platform.test.futureagi.com")]


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.test.futureagi.com",
)
def test_submission_rollback_on_archive_upload_failure_skips_certification_dispatch(
    org_and_workspace: tuple[Organization, Workspace],
    dispatch_spy: list[tuple[str, str]],
    django_capture_on_commit_callbacks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))

    def _fail_upload(_object_key: str, _body: bytes) -> None:
        raise RuntimeError("object storage unavailable")

    monkeypatch.setattr(harness_releases, "upload_release_archive", _fail_upload)

    with (
        patch.object(
            env_hub_certification,
            "dispatch_certification_on_commit",
            wraps=env_hub_certification.dispatch_certification_on_commit,
        ) as on_commit_spy,
        patch.object(
            env_hub_certification,
            "start_certification_job",
            wraps=env_hub_certification.start_certification_job,
        ) as start_spy,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError, match="object storage unavailable"):
                client.post(
                    SUBMISSIONS_URL,
                    {"file": _upload_file(archive)},
                    format="multipart",
                )

    assert on_commit_spy.call_count == 0
    assert start_spy.call_count == 0
    assert dispatch_spy == []
    assert EnvHubVersion.no_workspace_objects.count() == 0
    assert HostedHarnessJob.no_workspace_objects.count() == 0


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.test.futureagi.com",
    ALK_E2B_TEMPLATE_REFERENCE=SANDBOX_TEMPLATE_NAME,
    ALK_E2B_TEMPLATE_BUILD_ID=SANDBOX_TEMPLATE_BUILD_ID,
)
def test_submission_under_publisher_contention_returns_202_and_stays_pending(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    dispatch_spy: list[tuple[str, str]],
    django_capture_on_commit_callbacks,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(harness_releases, "_upload", mock_release_storage.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", mock_release_storage.__getitem__)
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    first_archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))
    second_archive = _pack_with_lock(_python_wheel_files(version="1.1.0"))

    with django_capture_on_commit_callbacks(execute=True):
        first_response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(first_archive)},
            format="multipart",
        )
    assert first_response.status_code == 202, first_response.json()
    first_version = EnvHubVersion.no_workspace_objects.get(
        id=first_response.json()["id"]
    )
    assert first_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert first_version.certification_job_id is not None
    assert len(dispatch_spy) == 1

    with django_capture_on_commit_callbacks(execute=True):
        second_response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(second_archive)},
            format="multipart",
        )
    assert second_response.status_code == 202, second_response.json()
    second_version = EnvHubVersion.no_workspace_objects.get(
        id=second_response.json()["id"]
    )
    assert second_version.certification_status == EnvHubCertification.PENDING.value
    assert second_version.certification_job_id is None
    assert HostedHarnessJob.no_workspace_objects.count() == 1
    assert len(dispatch_spy) == 1

    first_job = HostedHarnessJob.no_workspace_objects.get(
        id=first_version.certification_job_id
    )
    output_dir = tmp_path / "certified-first"
    _write_certified_output(output_dir, first_version)

    with django_capture_on_commit_callbacks(execute=True):
        settled = complete_env_hub_job(
            first_job, output_dir, exit_code=CertifierExitCode.CERTIFIED
        )
    assert settled.state == HostedHarnessJob.State.COMPLETED

    first_version.refresh_from_db()
    second_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.CERTIFIED.value
    assert second_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert second_version.certification_job_id is not None
    assert second_version.certification_job_id != first_job.id
    assert HostedHarnessJob.no_workspace_objects.count() == 2
    assert dispatch_spy == [
        (str(first_job.id), "https://platform.test.futureagi.com"),
        (
            str(second_version.certification_job_id),
            "https://platform.test.futureagi.com",
        ),
    ]


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL="https://platform.test.futureagi.com",
)
def test_submission_under_publisher_contention_dispatches_on_reject_and_failure(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    dispatch_spy: list[tuple[str, str]],
    django_capture_on_commit_callbacks,
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    first_archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))
    second_archive = _pack_with_lock(_python_wheel_files(version="1.1.0"))
    third_archive = _pack_with_lock(_python_wheel_files(version="1.2.0"))

    with django_capture_on_commit_callbacks(execute=True):
        first_response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(first_archive)},
            format="multipart",
        )
    assert first_response.status_code == 202, first_response.json()
    first_version = EnvHubVersion.no_workspace_objects.get(
        id=first_response.json()["id"]
    )
    assert first_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert first_version.certification_job_id is not None

    with django_capture_on_commit_callbacks(execute=True):
        second_response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(second_archive)},
            format="multipart",
        )
    assert second_response.status_code == 202, second_response.json()
    second_version = EnvHubVersion.no_workspace_objects.get(
        id=second_response.json()["id"]
    )
    assert second_version.certification_status == EnvHubCertification.PENDING.value
    assert second_version.certification_job_id is None

    with django_capture_on_commit_callbacks(execute=True):
        third_response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(third_archive)},
            format="multipart",
        )
    assert third_response.status_code == 202, third_response.json()
    third_version = EnvHubVersion.no_workspace_objects.get(
        id=third_response.json()["id"]
    )
    assert third_version.certification_status == EnvHubCertification.PENDING.value
    assert third_version.certification_job_id is None

    first_job = HostedHarnessJob.no_workspace_objects.get(
        id=first_version.certification_job_id
    )
    reject_dir = tmp_path / "rejected-first"
    reject_dir.mkdir(parents=True, exist_ok=True)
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
    (reject_dir / "certificate.json").write_text(
        json.dumps(rejection_cert), encoding="utf-8"
    )

    with django_capture_on_commit_callbacks(execute=True):
        settled_rejected = complete_env_hub_job(
            first_job, reject_dir, exit_code=CertifierExitCode.REJECTED
        )
    assert settled_rejected.state == HostedHarnessJob.State.COMPLETED

    first_version.refresh_from_db()
    second_version.refresh_from_db()
    third_version.refresh_from_db()
    assert first_version.certification_status == EnvHubCertification.REJECTED.value
    assert second_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert second_version.certification_job_id is not None
    assert second_version.certification_job_id != first_job.id
    assert third_version.certification_status == EnvHubCertification.PENDING.value
    assert third_version.certification_job_id is None

    second_job = HostedHarnessJob.no_workspace_objects.get(
        id=second_version.certification_job_id
    )
    attempt = register_attempt(
        second_job.id,
        endpoint_base_url="https://platform.test.futureagi.com",
        provider_ref="sbx-contention-fail",
    ).attempt
    attempt.terminal_stage = "completed"
    attempt.save(update_fields=["terminal_stage", "updated_at"])

    with django_capture_on_commit_callbacks(execute=True):
        settled_failed = record_cleanup(
            attempt.id,
            provider_ref="sbx-contention-fail",
            verified_absent=True,
        )
    assert settled_failed.state == HostedHarnessJob.State.FAILED

    second_version.refresh_from_db()
    third_version.refresh_from_db()
    assert second_version.certification_status == EnvHubCertification.REJECTED.value
    assert third_version.certification_status == EnvHubCertification.CERTIFYING.value
    assert third_version.certification_job_id is not None
    assert third_version.certification_job_id not in {first_job.id, second_job.id}
    assert dispatch_spy == [
        (str(first_job.id), "https://platform.test.futureagi.com"),
        (str(second_job.id), "https://platform.test.futureagi.com"),
        (
            str(third_version.certification_job_id),
            "https://platform.test.futureagi.com",
        ),
    ]


@pytest.mark.django_db
@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL="",
)
def test_submission_with_unset_public_base_url_returns_202_and_stays_pending(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    dispatch_spy: list[tuple[str, str]],
    django_capture_on_commit_callbacks,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(_python_wheel_files(version="1.0.0"))

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            SUBMISSIONS_URL,
            {"file": _upload_file(archive)},
            format="multipart",
        )
    assert response.status_code == 202, response.json()
    version = EnvHubVersion.no_workspace_objects.get(id=response.json()["id"])
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.certification_job_id is None
    assert HostedHarnessJob.no_workspace_objects.count() == 0
    assert dispatch_spy == []
