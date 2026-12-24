"""Content-addressed archive fixture store for production certification.

Fixtures live canonically in ``future-agi/certification-agents`` (pinned by
commit SHA and ``SourceFingerprint`` in each case YAML). Operators stage each
fixture once per organization into private object storage under
``harness-sources/{org_id}/certification-fixtures/{fingerprint}.tar.gz``.

During a campaign, ``upload_staged_fixture`` reads the staged tarball, re-verifies
its ``SourceFingerprint`` against the manifest pin, and uploads it through
Platform's real ``store_source_archive`` service so every archive case exercises
the upload write path, storage backend, fingerprinting, and ``HostedSourceAcquirer``.
"""

from __future__ import annotations

import gzip
import io
import tarfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile
from minio.error import S3Error

from simulate.services.source_fingerprint import SourceFingerprint, path_order
from tfc.utils.private_storage import (
    get_private_object,
    put_private_object,
    stat_private_object,
)

FIXTURE_PREFIX = "harness-sources"
FIXTURE_SUBDIR = "certification-fixtures"
MAX_FIXTURE_TARBALL_BYTES = 100 * 1024 * 1024
MAX_FIXTURE_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_FIXTURE_FILES = 2000
_SKIP_DIR_NAMES = frozenset(
    {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
)
_SKIP_FILE_NAMES = frozenset({".DS_Store", ".env"})
_SKIP_SUFFIXES = (".pyc", ".pyo")
_MISSING_CODES = frozenset({"NoSuchKey", "NoSuchObject", "NoSuchBucket"})


def fixture_object_key(organization_id: Any, fingerprint: str) -> str:
    return f"{FIXTURE_PREFIX}/{organization_id}/{FIXTURE_SUBDIR}/{fingerprint}.tar.gz"


def iter_fixture_files(root_dir: Path) -> list[tuple[str, bytes]]:
    """Collect relative POSIX paths and bytes from ``root_dir`` in ``path_order``."""
    root = root_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"fixture directory not found: {root}")
    collected: list[tuple[str, bytes]] = []
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root)
        # Reject files reached through a symlinked directory inside root as well.
        cur = root
        via_symlink = False
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                via_symlink = True
                break
        if via_symlink:
            continue
        rel_parts = rel.parts
        if any(part in _SKIP_DIR_NAMES for part in rel_parts[:-1]):
            continue
        name = rel_parts[-1]
        if (
            name in _SKIP_FILE_NAMES
            or name.startswith("._")
            or name.endswith(_SKIP_SUFFIXES)
        ):
            continue
        collected.append(("/".join(rel_parts), path.read_bytes()))
    collected.sort(key=lambda item: path_order(item[0]))
    return collected


def compute_members_fingerprint(members: Iterable[tuple[str, bytes]]) -> str:
    """Compute Platform's exact ``SourceFingerprint`` over ``(relative_path, data)`` pairs."""
    ordered = sorted(members, key=lambda item: path_order(item[0]))
    fp = SourceFingerprint()
    for rel_path, data in ordered:
        fp.add(rel_path, data)
    digest = fp.hexdigest()
    if digest is None:
        raise ValueError("fixture contains colliding or unreadable paths")
    return digest


def compute_directory_fingerprint(root_dir: Path) -> tuple[str, int, int]:
    """Return ``(source_fingerprint, file_count, total_bytes)`` for ``root_dir``."""
    members = iter_fixture_files(root_dir)
    if not members:
        raise ValueError(f"fixture directory {root_dir} contains no files")
    fingerprint = compute_members_fingerprint(members)
    return fingerprint, len(members), sum(len(data) for _, data in members)


def pack_fixture_tarball(members: Iterable[tuple[str, bytes]]) -> bytes:
    """Pack ``(relative_path, data)`` members deterministically into a tar.gz buffer."""
    ordered = sorted(members, key=lambda item: path_order(item[0]))
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for rel_path, data in ordered:
                info = tarfile.TarInfo(name=rel_path)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def unpack_fixture_tarball(raw_bytes: bytes) -> list[tuple[str, bytes]]:
    """Extract regular file members from a staged fixture tarball."""
    if len(raw_bytes) > MAX_FIXTURE_TARBALL_BYTES:
        raise ValueError(
            f"fixture tarball exceeds maximum size ({MAX_FIXTURE_TARBALL_BYTES} bytes)"
        )
    # Fully stream-decompress first so gzip bombs are capped early and the
    # gzip CRC32/ISIZE trailer is always verified before tar parsing.
    decompressed = bytearray()
    with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz:
        while True:
            chunk = gz.read(1024 * 1024)
            if not chunk:
                break
            decompressed.extend(chunk)
            if len(decompressed) > MAX_FIXTURE_UNPACKED_BYTES:
                raise ValueError(
                    f"fixture tarball exceeds maximum unpacked size ({MAX_FIXTURE_UNPACKED_BYTES} bytes)"
                )
    members: list[tuple[str, bytes]] = []
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(decompressed), mode="r:") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            if len(members) >= MAX_FIXTURE_FILES:
                raise ValueError(
                    f"fixture tarball exceeds maximum file count ({MAX_FIXTURE_FILES})"
                )
            rel = member.name
            while rel.startswith("./"):
                rel = rel[2:]
            if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(
                    f"unsafe member path in fixture tarball: {member.name!r}"
                )
            if (
                member.size < 0
                or total_bytes + member.size > MAX_FIXTURE_UNPACKED_BYTES
            ):
                raise ValueError(
                    f"fixture tarball exceeds maximum unpacked size ({MAX_FIXTURE_UNPACKED_BYTES} bytes)"
                )
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            data = extracted.read(MAX_FIXTURE_UNPACKED_BYTES - total_bytes + 1)
            total_bytes += len(data)
            if total_bytes > MAX_FIXTURE_UNPACKED_BYTES:
                raise ValueError(
                    f"fixture tarball exceeds maximum unpacked size ({MAX_FIXTURE_UNPACKED_BYTES} bytes)"
                )
            members.append((rel, data))
    members.sort(key=lambda item: path_order(item[0]))
    return members


def stage_fixture_from_dir(
    organization: Any,
    fixture_dir: Path,
    expected_fingerprint: str,
) -> dict[str, Any]:
    """Verify ``fixture_dir`` against ``expected_fingerprint`` and store it in private storage."""
    members = iter_fixture_files(fixture_dir)
    if not members:
        raise ValueError(f"fixture directory {fixture_dir} contains no files")
    actual = compute_members_fingerprint(members)
    if actual != expected_fingerprint:
        raise ValueError(
            f"fixture fingerprint mismatch for {fixture_dir.name}: "
            f"expected {expected_fingerprint}, got {actual}"
        )
    tarball = pack_fixture_tarball(members)
    key = fixture_object_key(organization.id, actual)
    put_private_object(
        key,
        io.BytesIO(tarball),
        len(tarball),
        content_type="application/gzip",
    )
    return {
        "key": key,
        "source_fingerprint": actual,
        "files": len(members),
        "bytes": len(tarball),
    }


def fixture_exists(organization: Any, fingerprint: str) -> bool:
    """Return True when the content-addressed fixture object exists for ``organization``."""
    key = fixture_object_key(organization.id, fingerprint)
    try:
        stat_private_object(key)
        return True
    except S3Error as exc:
        if getattr(exc, "code", None) in _MISSING_CODES:
            return False
        raise


def upload_staged_fixture(
    organization: Any,
    fixture_slug: str,
    expected_fingerprint: str,
) -> str:
    """Load a staged fixture, verify its fingerprint, and re-upload via ``store_source_archive``.

    Returns the new ``archive_artifact_id`` (``source_id``) written under ``harness-sources/``.
    """
    from simulate.services.hosted_harness_gateway import store_source_archive

    key = fixture_object_key(organization.id, expected_fingerprint)
    response = get_private_object(key)
    try:
        raw_bytes = response.read(MAX_FIXTURE_TARBALL_BYTES + 1)
    finally:
        response.close()
        if hasattr(response, "release_conn"):
            response.release_conn()

    members = unpack_fixture_tarball(raw_bytes)
    actual = compute_members_fingerprint(members)
    if actual != expected_fingerprint:
        raise ValueError(
            f"staged fixture {fixture_slug!r} fingerprint mismatch: "
            f"expected {expected_fingerprint}, got {actual}"
        )
    files = [
        SimpleUploadedFile(name=rel_path, content=data) for rel_path, data in members
    ]
    paths = [rel_path for rel_path, _ in members]
    descriptor = store_source_archive(organization, files, paths, fixture_slug)
    stored_fp = descriptor.get("source_fingerprint")
    if not stored_fp or stored_fp != expected_fingerprint:
        raise ValueError(
            f"store_source_archive fingerprint mismatch for {fixture_slug!r}: "
            f"expected {expected_fingerprint}, got {stored_fp!r}"
        )
    return str(descriptor["source_id"])
