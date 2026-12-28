"""Tests for safe sealed-archive file inspection (`files.py`)."""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
import uuid
from collections.abc import Iterator
from datetime import timedelta

from types import SimpleNamespace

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
from simulate.services.env_hub_mcp import files as hub_files
from simulate.services.env_hub_mcp.files import (
    FILE_INDEX_CACHE_KEY_PREFIX,
    FILE_PAYLOAD_CACHE_KEY_PREFIX,
    MAX_RELEASE_ARCHIVE_BYTES,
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
        "answer.json",
        "answer_key.txt",
        "answers.json",
        "tasks/answers_v2.txt",
        "answer/solution.txt",
        "expected.json",
        "expected_output.txt",
        "tasks/expected/out.json",
        "gold.diff",
        "gold_patch.py",
        "tasks/gold/solution.py",
        "oracle.sh",
        "oracle_solution.py",
        "tasks/oracle/run.sh",
        "ground_truth.json",
        "ground_truth_labels.csv",
        "tasks/ground_truth/gt.txt",
        "ground-truth.csv",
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
            "expected_output.json": b"SECRET_EXPECTED",
            "gold_patch.diff": b"SECRET_GOLD",
            "oracle_solution.py": b"SECRET_ORACLE",
            "ground_truth.json": b"SECRET_GT",
            "answer_key.txt": b"SECRET_ANSWER",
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
    monkeypatch.setattr(
        hub_files,
        "stat_private_object",
        lambda object_key: SimpleNamespace(size=len(archive)),
    )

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

    # Read UTF-8 text file -> populates per-file digest cache
    readme = read_environment_file("@futureagi/inspect-env", path="README.md")
    assert readme == {"path": "README.md", "size": 12, "text": "hello world\n"}

    readme_hash = hashlib.sha256(b"README.md").hexdigest()
    per_file_cache_key = (
        f"{FILE_PAYLOAD_CACHE_KEY_PREFIX}{version.environment_digest}:{readme_hash}"
    )
    assert cache.get(per_file_cache_key) == readme

    # Repeated read_environment_file hits per-file cache with ZERO additional downloads
    calls_before_repeat = len(download_calls)
    readme_again = read_environment_file("@futureagi/inspect-env", path="README.md")
    assert readme_again == readme
    assert len(download_calls) == calls_before_repeat

    # Cold cache read populates both index & per-file cache in ONE download,
    # and a second read does ZERO downloads
    cache.clear()
    download_calls.clear()
    cold_first = read_environment_file("@futureagi/inspect-env", path="src/app.py")
    assert cold_first == {"path": "src/app.py", "size": 12, "text": "print('ok')\n"}
    assert len(download_calls) == 1
    cold_second = read_environment_file("@futureagi/inspect-env", path="src/app.py")
    assert cold_second == cold_first
    assert len(download_calls) == 1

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

    # Binary file -> {path, size, binary: True} (and cached on repeat)
    binary = read_environment_file("@futureagi/inspect-env", path="assets/logo.png")
    assert binary == {
        "path": "assets/logo.png",
        "size": len(binary_bytes),
        "binary": True,
    }
    calls_before_binary_repeat = len(download_calls)
    assert (
        read_environment_file("@futureagi/inspect-env", path="assets/logo.png")
        == binary
    )
    assert len(download_calls) == calls_before_binary_repeat

    # Denied / withheld / traversal paths -> FILE_NOT_PUBLIC
    for forbidden in (
        "solution/solve.py",
        "tests/test_a.py",
        "expected_output.json",
        "gold_patch.diff",
        "oracle_solution.py",
        "ground_truth.json",
        "answer_key.txt",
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


def test_archive_size_cap_and_lazy_tar_member_limit(
    org: Organization,
    monkeypatch,
) -> None:
    pub = _create_publisher(org)
    _create_certified_version(pub, name="oversized-env")

    # 1. Pre-flight stat_private_object rejects archive > MAX_RELEASE_ARCHIVE_BYTES
    #    with ToolError(TOO_LARGE) WITHOUT calling download_release_archive.
    download_calls: list[str] = []

    def _should_not_download(object_key: str) -> bytes:
        download_calls.append(object_key)
        return b""

    monkeypatch.setattr(
        hub_files,
        "stat_private_object",
        lambda object_key: SimpleNamespace(size=MAX_RELEASE_ARCHIVE_BYTES + 1),
    )
    monkeypatch.setattr(
        harness_releases,
        "download_release_archive",
        _should_not_download,
    )

    with pytest.raises(ToolError) as exc_stat:
        list_environment_files("@futureagi/oversized-env")
    assert exc_stat.value.code is ToolErrorCode.TOO_LARGE
    assert download_calls == []

    with pytest.raises(ToolError) as exc_stat_read:
        read_environment_file("@futureagi/oversized-env", path="README.md")
    assert exc_stat_read.value.code is ToolErrorCode.TOO_LARGE
    assert download_calls == []

    # 2. Post-download hard cap when stat_private_object is unavailable
    def _stat_unavailable(object_key: str):
        raise RuntimeError("stat unavailable")

    monkeypatch.setattr(hub_files, "stat_private_object", _stat_unavailable)
    monkeypatch.setattr(hub_files, "MAX_RELEASE_ARCHIVE_BYTES", 64)
    monkeypatch.setattr(
        harness_releases,
        "download_release_archive",
        lambda object_key: b"z" * 65,
    )

    with pytest.raises(ToolError) as exc_downloaded:
        list_environment_files("@futureagi/oversized-env")
    assert exc_downloaded.value.code is ToolErrorCode.TOO_LARGE

    # 3. Lazy tar iteration aborts immediately when MAX_TAR_MEMBERS is exceeded
    cache.clear()
    many_files_archive = _build_tar(
        {f"f{i}.txt": b"ok" for i in range(5)}
    )
    monkeypatch.setattr(
        hub_files,
        "MAX_RELEASE_ARCHIVE_BYTES",
        MAX_RELEASE_ARCHIVE_BYTES,
    )
    monkeypatch.setattr(hub_files, "MAX_TAR_MEMBERS", 2)
    monkeypatch.setattr(
        hub_files,
        "stat_private_object",
        lambda object_key: SimpleNamespace(size=len(many_files_archive)),
    )
    monkeypatch.setattr(
        harness_releases,
        "download_release_archive",
        lambda object_key: many_files_archive,
    )

    with pytest.raises(ToolError) as exc_members:
        list_environment_files("@futureagi/oversized-env")
    assert exc_members.value.code is ToolErrorCode.INTERNAL_ERROR
