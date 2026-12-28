"""Tests for safe sealed-archive file inspection (`files.py`)."""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from accounts.models.organization import Organization
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services import harness_releases
from simulate.services.env_hub_mcp.contracts import (
    MCP_MAX_FILE_BYTES,
    ToolError,
    ToolErrorCode,
)
from simulate.services.env_hub_mcp.files import (
    FILE_INDEX_CACHE_KEY_PREFIX,
    is_denied_path,
    list_environment_files,
    read_environment_file,
)

pytestmark = pytest.mark.django_db

VALID_SHA = "b" * 40


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(
        name=f"McpFilesOrg-{uuid.uuid4().hex[:8]}",
        display_name="MCP Files Org",
    )


def _create_publisher(org: Organization, handle: str = "futureagi") -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=org,
        display_name="Future AGI",
        website="https://futureagi.com",
        tier=Publisher.Tier.OFFICIAL,
    )


def _build_tar(
    files: dict[str, bytes],
    *,
    symlinks: dict[str, str] | None = None,
    hardlinks: dict[str, str] | None = None,
    fifos: tuple[str, ...] = (),
) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for file_path, content in files.items():
            info = tarfile.TarInfo(file_path)
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
        for link_path, target in (symlinks or {}).items():
            info = tarfile.TarInfo(link_path)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
        for link_path, target in (hardlinks or {}).items():
            info = tarfile.TarInfo(link_path)
            info.type = tarfile.LNKTYPE
            info.linkname = target
            tar.addfile(info)
        for fifo_path in fifos:
            info = tarfile.TarInfo(fifo_path)
            info.type = tarfile.FIFOTYPE
            tar.addfile(info)
    return gzip.compress(raw.getvalue(), mtime=0)


def _create_certified_version(
    pub: Publisher,
    *,
    name: str = "safe-env",
    withheld_globs: list[str] | None = None,
    with_release: bool = True,
) -> EnvHubVersion:
    now = timezone.now()
    env_digest = "sha256:" + hashlib.sha256(f"env:{name}".encode()).hexdigest()
    suite_digest = "sha256:" + hashlib.sha256(f"suite:{name}".encode()).hexdigest()
    env_release = None
    if with_release:
        env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=env_digest,
            name=name,
            object_key=f"harness-releases/system/env/{name}.tar.gz",
            manifest={"name": name},
        )
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name=name,
        visibility=EnvHubVisibility.PUBLIC,
        title=name,
        summary="Certified environment.",
        status=EnvHubEntryStatus.LISTED,
    )
    version = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(hours=1),
        environment_release=env_release,
        environment_digest=env_digest,
        suite_digest=suite_digest,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=withheld_globs or [],
        published_at=now,
    )
    entry.latest_version = version
    entry.save(update_fields=["latest_version"])
    return version


def test_is_denied_path_defense_in_depth() -> None:
    denied = [
        "solution/solve.py",
        "tasks/t1/solution/solve.sh",
        "solutions/a.py",
        "verifier/grade.py",
        "tests/test_case.py",
        "tasks/t1/tests/test.sh",
        "held/secret.json",
        "reference_solution.py",
        "tasks/reference_data.json",
        "answers.json",
        "tasks/answers_v2.txt",
        "../outside.py",
        "/etc/passwd",
        "foo\\bar.py",
        "foo\x00bar.py",
    ]
    for path in denied:
        assert is_denied_path(path) is True, f"Expected denied: {path}"

    allowed = [
        "README.md",
        "alk-env.toml",
        "environment/Dockerfile",
        "src/server.py",
        "docs/guide.md",
    ]
    for path in allowed:
        assert is_denied_path(path) is False, f"Expected allowed: {path}"

    assert is_denied_path("custom/secret.json", ("custom/*",)) is True
    assert is_denied_path("deep/nested/secret.json", ("**/secret.json",)) is True


def test_refuses_byo_uncertified_unmaterialized_and_tier2_pointer(
    org: Organization,
) -> None:
    pub = _create_publisher(org)
    now = timezone.now()

    # BYO -> BYO_ONLY
    byo_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="byo-files",
        visibility=EnvHubVisibility.PUBLIC,
        title="BYO",
        summary="BYO",
        status=EnvHubEntryStatus.LISTED,
    )
    byo_ver = EnvHubVersion.objects.create(
        entry=byo_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        byo_only=True,
        domain="coding",
        modalities=["text"],
        certification_status=EnvHubCertification.NONE,
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        published_at=now,
    )
    byo_entry.latest_version = byo_ver
    byo_entry.save(update_fields=["latest_version"])
    with pytest.raises(ToolError) as exc_byo:
        list_environment_files("@futureagi/byo-files")
    assert exc_byo.value.code is ToolErrorCode.BYO_ONLY

    # Uncertified -> NOT_CERTIFIED
    uncert_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="uncert-files",
        visibility=EnvHubVisibility.PUBLIC,
        title="Uncert",
        summary="Uncert",
        status=EnvHubEntryStatus.LISTED,
    )
    uncert_ver = EnvHubVersion.objects.create(
        entry=uncert_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.PENDING,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        published_at=now,
    )
    uncert_entry.latest_version = uncert_ver
    uncert_entry.save(update_fields=["latest_version"])
    with pytest.raises(ToolError) as exc_uncert:
        list_environment_files("@futureagi/uncert-files")
    assert exc_uncert.value.code is ToolErrorCode.NOT_CERTIFIED

    # Certified but missing environment_release -> NOT_MATERIALIZED
    _create_certified_version(pub, name="missing-rel", with_release=False)
    with pytest.raises(ToolError) as exc_mat:
        list_environment_files("@futureagi/missing-rel")
    assert exc_mat.value.code is ToolErrorCode.NOT_MATERIALIZED

    # Tier 2 pointer -> NOT_MATERIALIZED
    ptr_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="tier2-files",
        visibility=EnvHubVisibility.PUBLIC,
        title="Tier 2",
        summary="Tier 2",
        status=EnvHubEntryStatus.LISTED,
    )
    ptr_ver = EnvHubVersion.objects.create(
        entry=ptr_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        certification_status=EnvHubCertification.NONE,
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        published_at=now,
    )
    ptr_entry.latest_version = ptr_ver
    ptr_entry.save(update_fields=["latest_version"])
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/tier2-files",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        pointer_version=ptr_ver,
    )
    with pytest.raises(ToolError) as exc_ptr:
        list_environment_files("@futureagi/tier2-files")
    assert exc_ptr.value.code is ToolErrorCode.NOT_MATERIALIZED


def test_list_and_read_files_filtering_caching_binary_and_size_limits(
    org: Organization,
    monkeypatch,
) -> None:
    pub = _create_publisher(org)
    version = _create_certified_version(
        pub,
        name="inspect-env",
        withheld_globs=["private_notes/*"],
    )
    oversized_bytes = b"a" * (MCP_MAX_FILE_BYTES + 1)
    exact_limit_bytes = b"b" * MCP_MAX_FILE_BYTES
    binary_bytes = b"\x89PNG\r\n\x1a\n\x00\xff\xfe"

    archive = _build_tar(
        {
            "README.md": b"hello world\n",
            "src/app.py": b"print('ok')\n",
            "src/exact.txt": exact_limit_bytes,
            "src/huge.txt": oversized_bytes,
            "assets/logo.png": binary_bytes,
            "solution/solve.py": b"SECRET_SOLUTION",
            "tests/test_a.py": b"SECRET_TEST",
            "private_notes/secret.md": b"SECRET_GLOB",
            "../traversal.txt": b"SECRET_TRAV",
            "/abs.txt": b"SECRET_ABS",
        },
        symlinks={"escape.txt": "/etc/passwd"},
        hardlinks={"hlink.txt": "README.md"},
        fifos=("pipe.fifo",),
    )

    download_calls: list[str] = []

    def _download(object_key: str) -> bytes:
        download_calls.append(object_key)
        return archive

    monkeypatch.setattr(harness_releases, "download_release_archive", _download)

    # First list builds and caches index by environment_digest
    first_list = list_environment_files("@futureagi/inspect-env", offset=0, limit=2)
    assert len(download_calls) == 1
    assert download_calls[0] == version.environment_release.object_key
    assert [f["path"] for f in first_list["files"]] == [
        "README.md",
        "assets/logo.png",
    ]
    assert first_list["next_offset"] == 2
    assert first_list["total"] == 5

    # Cache entry exists under exact immutable digest key
    cache_key = f"{FILE_INDEX_CACHE_KEY_PREFIX}{version.environment_digest}"
    assert cache.get(cache_key) is not None

    # Second list hits cache with ZERO additional downloads
    second_list = list_environment_files(
        "@futureagi/inspect-env", prefix="src/", offset=0, limit=10
    )
    assert len(download_calls) == 1
    assert [f["path"] for f in second_list["files"]] == [
        "src/app.py",
        "src/exact.txt",
        "src/huge.txt",
    ]
    assert second_list["next_offset"] is None

    # Read UTF-8 text file
    readme = read_environment_file("@futureagi/inspect-env", path="README.md")
    assert readme == {"path": "README.md", "size": 12, "text": "hello world\n"}

    # Exact 256 KiB allowed
    exact = read_environment_file("@futureagi/inspect-env", path="src/exact.txt")
    assert exact["size"] == MCP_MAX_FILE_BYTES
    assert len(exact["text"]) == MCP_MAX_FILE_BYTES

    # > 256 KiB -> TOO_LARGE (rejected from cached index without extra download)
    calls_before_huge = len(download_calls)
    with pytest.raises(ToolError) as exc_large:
        read_environment_file("@futureagi/inspect-env", path="src/huge.txt")
    assert exc_large.value.code is ToolErrorCode.TOO_LARGE
    assert len(download_calls) == calls_before_huge

    # Binary file -> {path, size, binary: True}
    binary = read_environment_file("@futureagi/inspect-env", path="assets/logo.png")
    assert binary == {
        "path": "assets/logo.png",
        "size": len(binary_bytes),
        "binary": True,
    }

    # Denied / withheld / traversal paths -> FILE_NOT_PUBLIC
    for forbidden in (
        "solution/solve.py",
        "tests/test_a.py",
        "private_notes/secret.md",
        "../traversal.txt",
        "/abs.txt",
    ):
        with pytest.raises(ToolError) as exc_denied:
            read_environment_file("@futureagi/inspect-env", path=forbidden)
        assert exc_denied.value.code is ToolErrorCode.FILE_NOT_PUBLIC

    # Skipped symlink & missing file -> NOT_FOUND
    for missing in ("escape.txt", "hlink.txt", "pipe.fifo", "does_not_exist.py"):
        with pytest.raises(ToolError) as exc_missing:
            read_environment_file("@futureagi/inspect-env", path=missing)
        assert exc_missing.value.code is ToolErrorCode.NOT_FOUND
