"""Idempotent RL catalog seeding from ALK's exported ``rl_catalog_manifest.json``.

Mirrors ``simulate.services.ready_environments`` in structure:
- Reads the pinned ``futureagi.catalog-manifest.v1`` document without recomputing counts.
- Enforces the commercial hosting legal gate (only SPDX IDs in ``HOSTABLE_CORPUS_LICENSES``
  with canonical SPDX SHA-256 hashes may be marked ``commercial_use=True``).
- Checks ``registered(entry)`` before writing so unchanged entries go to ``seeded.present``
  with zero DB writes (safe on every install and upgrade).
- Isolates per-entry failures so one malformed row never aborts the remaining entries.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils.dateparse import parse_datetime
from minio.error import S3Error

from simulate.models import HarnessSuiteRelease, RlCatalogEntry
from simulate.models.rl_catalog import HOSTABLE_CORPUS_LICENSES
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.storage_client import ensure_bucket, get_storage_client

logger = structlog.get_logger(__name__)

PINNED_MANIFEST_PATH = Path(__file__).resolve().parents[1] / "rl_catalog_manifest.json"
CANONICAL_SPDX_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "license_text_sha256.json"
)
SCHEMA_VERSION = "futureagi.catalog-manifest.v1"

# Canonical SPDX license text SHA-256 digests (LF line endings, synced with ALK & data fixture).
CANONICAL_SPDX_SHA256: dict[str, str] = {
    "Apache-2.0": "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
    "CC-BY-4.0": "d557539df68e771cc1eedcc91d13f70fca930e508d11eedcafa4b15db49e3744",
    "CC-BY-NC-4.0": "cc97a2c4ff7723a1f25179dc7c18f676fa84191bbb36ea7d0061acaf3c102559",
    "CC-BY-SA-4.0": "cde7883b9050a1104f4ac19a1572aafd6e5d7323b68351aaf51fbf4beba54966",
    "CC0-1.0": "a2010f343487d3f7618affe54f789f5487602331c0a8d03f49e9a7c547cf0499",
    "MIT": "b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5",
    "OFL-1.1": "8eea8287e5876b539670cadb82e99f9a7afddec6f6730811be1daf25d2e9bcfd",
}

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_ARCHIVE_RE = re.compile(r"^rl-catalog-[a-z0-9][a-z0-9_-]*\.tar\.gz$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_NC_SPDX_RE = re.compile(r"(?:^|-)NC(?:$|[-.])", re.IGNORECASE)
_VALID_SPLIT_KEYS = frozenset({"train", "validation", "test"})

MAX_ARCHIVE_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_BUNDLE_FILES = 5_000
DOWNLOAD_TIMEOUT = httpx.Timeout(120, connect=10)
UNREACHABLE: tuple[type[BaseException], ...] = (httpx.HTTPError, OSError)
ALLOWED_BUNDLE_DIRS = frozenset({"environment", "suite", "shards"})
ALLOWED_BUNDLE_ROOT_FILES = frozenset(
    {"manifest.sha256", "ATTRIBUTION.md", "UPSTREAM_LICENSE"}
)


class CatalogSeedError(Exception):
    """The catalog manifest or an entry inside it violates schema or licensing rules."""


@dataclass
class Seeded:
    """Result record matching ``ready_environments.Seeded``."""

    registered: list[str] = field(default_factory=list)
    present: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def license_label_for(spdx: str, commercial_use: bool) -> str:
    """Return the user-facing license classification badge label."""
    if bool(commercial_use) and str(spdx or "").strip() in HOSTABLE_CORPUS_LICENSES:
        return "Commercially Clean Hosted"
    return "BYO Required"


def canonical_spdx_sha256_map(
    fixture_path: Path | None = None,
) -> dict[str, str]:
    """Load canonical SPDX text hashes from ``license_text_sha256.json`` when present."""
    path = fixture_path or CANONICAL_SPDX_FIXTURE_PATH
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded:
                return {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError) as exc:
            logger.warning(
                "rl_catalog_spdx_fixture_unreadable",
                path=str(path),
                error=str(exc) or type(exc).__name__,
            )
    return dict(CANONICAL_SPDX_SHA256)


def _parse_sealed_at(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str):
        raise CatalogSeedError(f"sealed_at must be an ISO-8601 string, got {raw!r}")
    parsed = parse_datetime(raw)
    if parsed is None:
        raise CatalogSeedError(f"sealed_at is not a valid ISO-8601 datetime: {raw!r}")
    return parsed


def _parse_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CatalogSeedError(
            f"{field_name} must be a non-negative integer, got {value!r}"
        )
    return int(value)


def validate_catalog_entry(
    entry: Mapping[str, Any],
    *,
    canonical_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate one manifest entry and enforce the commercial-use legal gate."""
    if not isinstance(entry, Mapping):
        raise CatalogSeedError("catalog entry must be a mapping")

    name = str(entry.get("name") or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise CatalogSeedError(f"invalid catalog entry name: {name!r}")

    spdx = str(entry.get("spdx") or "").strip()
    if not spdx:
        raise CatalogSeedError(f"{name}: spdx is required")

    commercial_use = entry.get("commercial_use")
    if not isinstance(commercial_use, bool):
        raise CatalogSeedError(f"{name}: commercial_use must be a boolean")

    license_sha = str(entry.get("license_text_sha256") or "").strip()
    hashes = (
        canonical_hashes
        if canonical_hashes is not None
        else canonical_spdx_sha256_map()
    )

    # Legal gate: refuse to mark non-hostable / NC / UNVERIFIED licenses as commercial hosted.
    if commercial_use:
        if (
            spdx not in HOSTABLE_CORPUS_LICENSES
            or spdx.upper() == "UNVERIFIED"
            or _NC_SPDX_RE.search(spdx) is not None
        ):
            raise CatalogSeedError(
                f"{name}: license {spdx!r} is not in HOSTABLE_CORPUS_LICENSES "
                f"and cannot be seeded with commercial_use=True"
            )
        expected_sha = hashes.get(spdx)
        if not expected_sha:
            raise CatalogSeedError(
                f"{name}: missing canonical SPDX SHA-256 digest for {spdx!r}"
            )
        if not _SHA256_RE.fullmatch(license_sha) or license_sha != expected_sha:
            raise CatalogSeedError(
                f"{name}: license_text_sha256 {license_sha!r} does not match "
                f"canonical SPDX digest for {spdx!r}"
            )
    elif license_sha:
        if not _SHA256_RE.fullmatch(license_sha):
            raise CatalogSeedError(
                f"{name}: invalid license_text_sha256 {license_sha!r}"
            )
        expected_sha = hashes.get(spdx)
        if expected_sha and license_sha != expected_sha:
            raise CatalogSeedError(
                f"{name}: license_text_sha256 {license_sha!r} does not match "
                f"canonical SPDX digest for {spdx!r}"
            )

    evaluation_only = bool(entry.get("evaluation_only", False))
    backed_task_count = _parse_non_negative_int(
        entry.get("backed_task_count", 0), f"{name}.backed_task_count"
    )
    upstream_total_tasks = _parse_non_negative_int(
        entry.get("upstream_total_tasks", backed_task_count),
        f"{name}.upstream_total_tasks",
    )

    raw_splits = entry.get("split_counts")
    if raw_splits is None:
        split_counts: dict[str, int] = {}
    elif isinstance(raw_splits, Mapping):
        split_counts = {}
        for split_key, split_val in raw_splits.items():
            key_str = str(split_key).strip()
            if key_str not in _VALID_SPLIT_KEYS:
                raise CatalogSeedError(
                    f"{name}: unsupported split_counts key {key_str!r}"
                )
            split_counts[key_str] = _parse_non_negative_int(
                split_val, f"{name}.split_counts.{key_str}"
            )
    else:
        raise CatalogSeedError(f"{name}: split_counts must be a mapping")

    env_digest = str(entry.get("environment_digest") or "").strip()
    if env_digest and not _DIGEST_RE.fullmatch(env_digest):
        raise CatalogSeedError(f"{name}: invalid environment_digest {env_digest!r}")

    suite_digest = str(entry.get("suite_digest") or "").strip()
    if suite_digest and not _DIGEST_RE.fullmatch(suite_digest):
        raise CatalogSeedError(f"{name}: invalid suite_digest {suite_digest!r}")

    if not commercial_use and backed_task_count > 0:
        raise CatalogSeedError(
            f"{name}: BYO-only entry must have backed_task_count=0, got {backed_task_count}"
        )

    raw_archive = entry.get("archive")
    raw_archive_sha256 = entry.get("archive_sha256")
    raw_archive_size = entry.get("archive_size")
    has_archive_fields = any(
        val is not None and val != ""
        for val in (raw_archive, raw_archive_sha256, raw_archive_size)
    )
    if not commercial_use and has_archive_fields:
        raise CatalogSeedError(
            f"{name}: BYO-only entry (commercial_use=False) cannot specify "
            f"archive, archive_sha256, or archive_size"
        )

    archive: str | None = None
    archive_sha256: str | None = None
    archive_size: int | None = None
    if has_archive_fields:
        if not isinstance(raw_archive, str) or not _ARCHIVE_RE.fullmatch(raw_archive):
            raise CatalogSeedError(f"{name}: invalid archive filename {raw_archive!r}")
        if not isinstance(raw_archive_sha256, str) or not _SHA256_RE.fullmatch(
            raw_archive_sha256
        ):
            raise CatalogSeedError(
                f"{name}: invalid archive_sha256 {raw_archive_sha256!r}"
            )
        if (
            isinstance(raw_archive_size, bool)
            or not isinstance(raw_archive_size, int)
            or raw_archive_size <= 0
            or raw_archive_size > MAX_ARCHIVE_BYTES
        ):
            raise CatalogSeedError(
                f"{name}: archive_size must be a positive integer <= {MAX_ARCHIVE_BYTES}, "
                f"got {raw_archive_size!r}"
            )
        archive = raw_archive
        archive_sha256 = raw_archive_sha256
        archive_size = int(raw_archive_size)

    sealed_at = _parse_sealed_at(entry.get("sealed_at"))
    is_sealed = entry.get("sealed") is True
    if commercial_use and (backed_task_count > 0 or is_sealed):
        if not env_digest or not suite_digest:
            raise CatalogSeedError(
                f"{name}: hosted entry with backed_task_count={backed_task_count} "
                f"requires non-empty environment_digest and suite_digest"
            )
        if sealed_at is None:
            raise CatalogSeedError(
                f"{name}: hosted entry with backed_task_count={backed_task_count} "
                f"requires non-null sealed_at"
            )
        if entry.get("offline_fixture_used") is True:
            raise CatalogSeedError(
                f"{name}: hosted entry cannot be backed by offline synthetic fixtures"
            )

    return {
        "name": name,
        "spdx": spdx,
        "commercial_use": commercial_use,
        "license_text_sha256": license_sha,
        "attribution": str(entry.get("attribution") or "").strip(),
        "evaluation_only": evaluation_only,
        "domain": str(entry.get("domain") or "").strip(),
        "module": str(entry.get("module") or "").strip(),
        "backed_task_count": backed_task_count,
        "upstream_total_tasks": upstream_total_tasks,
        "split_counts": split_counts,
        "environment_digest": env_digest,
        "suite_digest": suite_digest,
        "alk_commit": str(entry.get("alk_commit") or "").strip(),
        "sealed_at": sealed_at,
        "archive": archive,
        "archive_sha256": archive_sha256,
        "archive_size": archive_size,
    }


def load_catalog_manifest(
    manifest_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read and check top-level structure of ``rl_catalog_manifest.json``."""
    path = Path(manifest_path) if manifest_path is not None else PINNED_MANIFEST_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogSeedError(f"{path.name} is not readable JSON: {exc}") from exc

    if not isinstance(document, dict):
        raise CatalogSeedError(f"{path.name} must contain a JSON object")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise CatalogSeedError(
            f"{path.name} schema_version must be {SCHEMA_VERSION!r}, "
            f"got {document.get('schema_version')!r}"
        )
    if "download_url" in document and document["download_url"] is not None:
        url = document["download_url"]
        parsed_url = urlsplit(url) if isinstance(url, str) else None
        if not (
            isinstance(url, str)
            and parsed_url is not None
            and parsed_url.scheme == "https"
            and bool(parsed_url.netloc)
            and url.startswith("https://")
            and url.endswith("/")
            and not parsed_url.query
            and not parsed_url.fragment
        ):
            raise CatalogSeedError(
                f"{path.name}: download_url must be an https:// URL ending in /"
            )
    entries = (
        document.get("bundles") if "bundles" in document else document.get("entries")
    )
    if not isinstance(entries, list):
        raise CatalogSeedError(f"{path.name} must contain a list of entries")
    seen: set[str] = set()
    for item in entries:
        if isinstance(item, Mapping):
            raw_name = str(item.get("name") or "").strip()
            if raw_name:
                if raw_name in seen:
                    raise CatalogSeedError(
                        f"{path.name} lists duplicate entry {raw_name!r}"
                    )
                seen.add(raw_name)
    if "entries" not in document:
        document = {**document, "entries": entries}
    return document


def catalog_storage_bucket(bucket: str | None = None) -> str:
    """Resolve the object-storage bucket used to stage hosted RL catalog bundles."""
    if bucket is not None and str(bucket).strip():
        return str(bucket).strip()
    return str(
        getattr(settings, "RL_CORPUS_BUCKET", "")
        or os.getenv("RL_CORPUS_BUCKET", "")
        or os.getenv("S3_BUCKET", "")
    ).strip()


def _staging_marker_key(name: str, suite_digest: str) -> str:
    return f"rl-catalog/{name}/.staged.{suite_digest}.json"


def download_bundle(url: str, *, sha256: str, size: int) -> bytes:
    """Stream one catalog archive from ``url``, verifying exact byte size and SHA-256."""
    if not isinstance(url, str) or not url.startswith("https://"):
        raise CatalogSeedError(f"{url!r} must be an https:// URL")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        raise CatalogSeedError(f"invalid archive SHA-256 {sha256!r}")
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or size <= 0
        or size > MAX_ARCHIVE_BYTES
    ):
        raise CatalogSeedError(
            f"archive size must be a positive integer <= {MAX_ARCHIVE_BYTES}, got {size!r}"
        )

    body = bytearray()
    try:
        with (
            httpx.Client(follow_redirects=True, timeout=DOWNLOAD_TIMEOUT) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > size:
                    raise CatalogSeedError(f"{url} is larger than {size} bytes")
    except httpx.HTTPStatusError as exc:
        raise CatalogSeedError(
            f"{url} returned HTTP {exc.response.status_code}"
        ) from exc

    if len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
        raise CatalogSeedError(f"{url} is not the archive the catalog manifest names")
    return bytes(body)


def unpack_catalog_bundle(archive: bytes, destination: Path) -> None:
    """Safely unpack regular files from a catalog ``.tar.gz`` archive into ``destination``."""
    dest_resolved = destination.resolve()
    total = 0
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source:
            for member in source:
                raw_name = member.name
                if "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
                    raise CatalogSeedError(
                        f"{raw_name!r} is outside allowed catalog bundle paths"
                    )
                path = PurePosixPath(raw_name)
                if path.is_absolute() or ".." in path.parts:
                    raise CatalogSeedError(
                        f"{raw_name!r} is outside allowed catalog bundle paths"
                    )
                if member.isdir():
                    if path.parts and path.parts[0] not in ALLOWED_BUNDLE_DIRS:
                        raise CatalogSeedError(
                            f"{raw_name!r} is outside allowed catalog bundle paths"
                        )
                    continue
                if not member.isfile():
                    raise CatalogSeedError(f"{raw_name!r} is not a regular file")
                parts = path.parts
                if not parts:
                    raise CatalogSeedError(
                        f"{raw_name!r} is outside allowed catalog bundle paths"
                    )
                if len(parts) == 1:
                    if parts[0] not in ALLOWED_BUNDLE_ROOT_FILES:
                        raise CatalogSeedError(
                            f"{raw_name!r} is outside allowed catalog bundle paths"
                        )
                elif parts[0] not in ALLOWED_BUNDLE_DIRS:
                    raise CatalogSeedError(
                        f"{raw_name!r} is outside allowed catalog bundle paths"
                    )
                if member.size < 0:
                    raise CatalogSeedError(f"{raw_name!r} has negative file size")
                count += 1
                if count > MAX_BUNDLE_FILES:
                    raise CatalogSeedError(
                        f"catalog bundle exceeds maximum file count ({MAX_BUNDLE_FILES})"
                    )
                if total + member.size > MAX_UNPACKED_BYTES:
                    raise CatalogSeedError(
                        f"catalog bundle exceeds maximum unpacked size ({MAX_UNPACKED_BYTES} bytes)"
                    )
                extracted = source.extractfile(member)
                if extracted is None:
                    raise CatalogSeedError(f"{raw_name!r} is not a regular file")
                remaining = MAX_UNPACKED_BYTES - total
                data = extracted.read(remaining + 1)
                if len(data) > remaining:
                    raise CatalogSeedError(
                        f"catalog bundle exceeds maximum unpacked size ({MAX_UNPACKED_BYTES} bytes)"
                    )
                total += len(data)
                target = destination.joinpath(*parts)
                if not target.resolve().is_relative_to(dest_resolved):
                    raise CatalogSeedError(
                        f"{raw_name!r} escapes destination directory"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    except CatalogSeedError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise CatalogSeedError(f"invalid catalog bundle archive: {exc}") from exc


def _is_not_found_error(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, KeyError)):
        return True
    if isinstance(exc, S3Error):
        status = getattr(getattr(exc, "response", None), "status", None)
        return (
            exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket", "NotFound"}
            or status == 404
        )
    return False


def _object_exists(client: Any, bucket: str, key: str) -> bool:
    try:
        client.stat_object(bucket, key)
        return True
    except Exception as exc:
        if _is_not_found_error(exc):
            return False
        raise


def _https_remote_url(source: Mapping[str, Any]) -> str | None:
    raw = source.get("remote_url")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    return cleaned


def _missing_corpus_sources(
    name: str,
    corpus_doc: Mapping[str, Any],
    *,
    client: Any,
    bucket: str,
) -> list[str]:
    """Return object keys of non-remote corpus sources absent from ``bucket``."""
    sources = corpus_doc.get("sources")
    if sources is None:
        return []
    if not isinstance(sources, list):
        raise CatalogSeedError(f"{name}: suite/corpus.json sources must be a list")
    raw_prefix = str(corpus_doc.get("prefix") or "").strip().strip("/")
    prefix = raw_prefix or f"rl-catalog/{name}"
    missing: list[str] = []
    for src in sources:
        if not isinstance(src, Mapping):
            raise CatalogSeedError(
                f"{name}: suite/corpus.json source entry must be an object"
            )
        if _https_remote_url(src) is not None:
            continue
        rel_path = str(src.get("path") or "").strip().lstrip("/")
        if not rel_path:
            raise CatalogSeedError(
                f"{name}: suite/corpus.json source entry is missing path"
            )
        object_key = f"{prefix}/{rel_path}"
        if not _object_exists(client, bucket, object_key):
            missing.append(object_key)
    return missing


def _read_staging_marker(
    entry: Mapping[str, Any],
    *,
    storage_client: Any = None,
    bucket: str | None = None,
) -> dict[str, Any] | None:
    """Read the bundle's idempotency marker from object storage, or ``None`` if absent."""
    name = str(entry.get("name") or "").strip()
    suite_digest = str(entry.get("suite_digest") or "").strip()
    if not name or not suite_digest:
        return None
    target_bucket = catalog_storage_bucket(bucket)
    if not target_bucket:
        raise CatalogSeedError("catalog_bucket_unconfigured")
    client = storage_client if storage_client is not None else get_storage_client()
    marker_key = _staging_marker_key(name, suite_digest)
    if hasattr(client, "get_object"):
        try:
            resp = client.get_object(target_bucket, marker_key)
        except Exception as exc:
            if _is_not_found_error(exc):
                return None
            raise
        try:
            raw = resp.read()
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
            release = getattr(resp, "release_conn", None)
            if callable(release):
                release()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {} if _object_exists(client, target_bucket, marker_key) else None


def _bundle_staged(
    entry: Mapping[str, Any],
    *,
    storage_client: Any = None,
    bucket: str | None = None,
) -> bool:
    """Return True iff the bundle's idempotency marker already exists in object storage."""
    name = str(entry.get("name") or "").strip()
    suite_digest = str(entry.get("suite_digest") or "").strip()
    if not name or not suite_digest:
        return False
    target_bucket = catalog_storage_bucket(bucket)
    if not target_bucket:
        raise CatalogSeedError("catalog_bucket_unconfigured")
    client = storage_client if storage_client is not None else get_storage_client()
    return _object_exists(
        client, target_bucket, _staging_marker_key(name, suite_digest)
    )


def _needs_corpus_registration(
    entry: Mapping[str, Any],
    marker: Mapping[str, Any],
    *,
    client: Any,
    bucket: str,
) -> bool:
    """Return True when an already-staged corpus bundle still needs DB registration.

    Handles DB resets against a persisted bucket (P2-3) and newly mirrored non-remote
    corpus sources without triggering unnecessary re-downloads for non-corpus bundles,
    corpora whose non-remote sources are still absent, or an archive whose releases
    were refused.
    """
    suite_digest = str(entry.get("suite_digest") or "").strip()
    if not suite_digest or _resolve_system_suite(suite_digest) is not None:
        return False
    if marker.get("suite_source") != "corpus":
        return False
    if marker.get("release_error"):
        # The archive itself is not whole. It says the same each time, so only another
        # one in the manifest is worth a download.
        return marker.get("archive_sha256") != entry.get("archive_sha256")
    prev_missing = marker.get("missing_sources")
    if isinstance(prev_missing, list) and prev_missing:
        still_missing = [
            key
            for key in prev_missing
            if isinstance(key, str) and key and not _object_exists(client, bucket, key)
        ]
        if still_missing:
            logger.warning(
                "rl_catalog_corpus_sources_missing",
                name=str(entry.get("name") or ""),
                suite_digest=suite_digest,
                missing_count=len(still_missing),
                missing_sources=still_missing[:5],
            )
            return False
    return True


def _register_corpus_suite_if_ready(
    name: str,
    entry: Mapping[str, Any],
    root: Path,
    *,
    client: Any,
    bucket: str,
) -> tuple[str | None, list[str], bool]:
    """Inspect unpacked ``suite/suite.json`` & ``suite/corpus.json`` and register if ready.

    Returns ``(suite_source, missing_sources, corpus_registered)``.
    """
    suite_digest = str(entry.get("suite_digest") or "").strip()
    suite_manifest_path = root / "suite" / "suite.json"
    if not suite_manifest_path.is_file():
        return (None, [], False)
    try:
        suite_doc = json.loads(suite_manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogSeedError(
            f"{name}: invalid suite/suite.json in bundle: {exc}"
        ) from exc
    if not isinstance(suite_doc, dict):
        return (None, [], False)
    suite_source = str(suite_doc.get("source") or "").strip() or None
    if suite_source != "corpus":
        return (suite_source, [], False)

    corpus_path = root / "suite" / "corpus.json"
    if not corpus_path.is_file():
        raise CatalogSeedError(f"{name}: corpus bundle is missing suite/corpus.json")
    try:
        corpus_doc = json.loads(corpus_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogSeedError(
            f"{name}: invalid suite/corpus.json in bundle: {exc}"
        ) from exc
    if not isinstance(corpus_doc, dict):
        raise CatalogSeedError(f"{name}: suite/corpus.json must be a JSON object")

    missing = _missing_corpus_sources(name, corpus_doc, client=client, bucket=bucket)
    if missing:
        logger.warning(
            "rl_catalog_corpus_sources_missing",
            name=name,
            suite_digest=suite_digest,
            missing_count=len(missing),
            missing_sources=missing[:5],
        )
        return (suite_source, missing, False)

    if _resolve_system_suite(suite_digest) is None:
        from simulate.services.harness_release_locks import lock_release
        from simulate.services.harness_releases import register_release

        with transaction.atomic():
            environment, suite = register_release(
                root / "environment",
                root / "suite",
                organization=None,
            )
            env_digest = str(entry.get("environment_digest") or "").strip()
            if (env_digest and environment.digest != env_digest) or (
                suite.digest != suite_digest
            ):
                raise CatalogSeedError(
                    f"{name}: bundle releases ({environment.digest}, {suite.digest}) "
                    f"do not match manifest"
                )
        lock_release(suite)
    return (suite_source, [], True)


def _stage_bundle(
    entry: Mapping[str, Any],
    body: bytes,
    *,
    storage_client: Any = None,
    bucket: str | None = None,
    register_only: bool = False,
    existing_marker: Mapping[str, Any] | None = None,
) -> bool:
    """Unpack one verified bundle, upload ``shards/`` objects, register corpus release, and write marker."""
    name = str(entry["name"])
    suite_digest = str(entry.get("suite_digest") or "").strip()
    if not suite_digest:
        raise CatalogSeedError(f"{name}: suite_digest is required to stage bundle")
    target_bucket = catalog_storage_bucket(bucket)
    if not target_bucket:
        raise CatalogSeedError("catalog_bucket_unconfigured")
    client = storage_client if storage_client is not None else get_storage_client()
    if not register_only and _bundle_staged(
        entry, storage_client=client, bucket=target_bucket
    ):
        return False

    with tempfile.TemporaryDirectory(prefix=f"rl-catalog-{name}-") as scratch:
        root = Path(scratch)
        unpack_catalog_bundle(body, root)

        file_count = int((existing_marker or {}).get("file_count") or 0)
        if not register_only:
            ensure_bucket(client, target_bucket)
            shards_dir = root / "shards"
            file_count = 0
            if shards_dir.is_dir():
                for shard_path in sorted(
                    p for p in shards_dir.rglob("*") if p.is_file()
                ):
                    rel_path = shard_path.relative_to(root).as_posix()
                    object_key = f"rl-catalog/{name}/{rel_path}"
                    data = shard_path.read_bytes()
                    content_type = (
                        "application/gzip"
                        if shard_path.suffix == ".gz"
                        else "application/json"
                        if shard_path.suffix == ".json"
                        else "application/octet-stream"
                    )
                    client.put_object(
                        target_bucket,
                        object_key,
                        io.BytesIO(data),
                        len(data),
                        content_type=content_type,
                    )
                    file_count += 1

        release_error: str | None = None
        try:
            suite_source, missing_sources, corpus_registered = (
                _register_corpus_suite_if_ready(
                    name, entry, root, client=client, bucket=target_bucket
                )
            )
        except HostedHarnessError as exc:
            if exc.code != "release_invalid":
                raise
            # The bytes are those the manifest names, and the releases in them are not
            # whole. Nothing is registered. The marker keeps that, or each start would
            # download and store the whole archive again.
            suite_source, missing_sources, corpus_registered = "corpus", [], False
            release_error = f"{exc.code}: {exc.message}"
            logger.warning(
                "rl_catalog_corpus_release_invalid",
                name=name,
                suite_digest=suite_digest,
                error=release_error,
            )

        marker_needs_write = (
            not register_only
            or existing_marker is None
            or release_error is not None
            or bool(existing_marker.get("corpus_registered")) != corpus_registered
            or list(existing_marker.get("missing_sources") or []) != missing_sources
        )
        if marker_needs_write:
            marker_payload = json.dumps(
                {
                    "name": name,
                    "suite_digest": suite_digest,
                    "environment_digest": str(entry.get("environment_digest") or ""),
                    "archive_sha256": str(entry.get("archive_sha256") or ""),
                    "file_count": file_count,
                    "suite_source": suite_source,
                    "corpus_registered": corpus_registered,
                    "missing_sources": missing_sources,
                    **({"release_error": release_error} if release_error else {}),
                },
                sort_keys=True,
            ).encode("utf-8")
            client.put_object(
                target_bucket,
                _staging_marker_key(name, suite_digest),
                io.BytesIO(marker_payload),
                len(marker_payload),
                content_type="application/json",
            )
    return True


def registered(entry: Mapping[str, Any]) -> bool:
    """Return True iff an identical ``RlCatalogEntry`` row is already stored in DB.

    Compares every persisted column (including ``suite_id``) so updated manifest fields
    always converge while unchanged re-runs perform zero DB writes.
    """
    suite_obj = _resolve_system_suite(str(entry.get("suite_digest") or ""))
    expected_suite_id = getattr(suite_obj, "pk", None)
    return RlCatalogEntry.objects.filter(
        name=entry["name"],
        spdx=entry["spdx"],
        commercial_use=entry["commercial_use"],
        license_text_sha256=entry["license_text_sha256"],
        attribution=entry["attribution"],
        evaluation_only=entry["evaluation_only"],
        domain=entry["domain"],
        module=entry["module"],
        backed_task_count=entry["backed_task_count"],
        upstream_total_tasks=entry["upstream_total_tasks"],
        split_counts=entry["split_counts"],
        environment_digest=entry["environment_digest"],
        suite_digest=entry["suite_digest"],
        alk_commit=entry["alk_commit"],
        sealed_at=entry["sealed_at"],
        suite_id=expected_suite_id,
    ).exists()


def _resolve_system_suite(suite_digest: str) -> HarnessSuiteRelease | None:
    if not suite_digest:
        return None
    return HarnessSuiteRelease._base_manager.filter(
        organization=None, digest=suite_digest
    ).first()


def _upsert_entry(validated: dict[str, Any]) -> bool:
    """Persist one validated catalog entry; returns True if linked to a system suite."""
    suite_obj = _resolve_system_suite(validated["suite_digest"])
    defaults = {
        "spdx": validated["spdx"],
        "commercial_use": validated["commercial_use"],
        "license_text_sha256": validated["license_text_sha256"],
        "attribution": validated["attribution"],
        "evaluation_only": validated["evaluation_only"],
        "domain": validated["domain"],
        "module": validated["module"],
        "backed_task_count": validated["backed_task_count"],
        "upstream_total_tasks": validated["upstream_total_tasks"],
        "split_counts": validated["split_counts"],
        "environment_digest": validated["environment_digest"],
        "suite_digest": validated["suite_digest"],
        "alk_commit": validated["alk_commit"],
        "sealed_at": validated["sealed_at"],
        "suite": suite_obj,
    }
    with transaction.atomic():
        RlCatalogEntry.objects.update_or_create(
            name=validated["name"],
            defaults=defaults,
        )
    return suite_obj is not None


def seed_rl_catalog(
    *,
    manifest_path: Path | str | None = None,
    dry_run: bool = False,
    only: Collection[str] | str | None = None,
    prune_stale: bool = False,
    download_bundles: bool = False,
    fetch: Callable[..., bytes] | None = None,
    storage_client: Any = None,
    bucket: str | None = None,
) -> Seeded:
    """Idempotently seed ``RlCatalogEntry`` rows (and optionally stage hosted bundles).

    - Unchanged entries are recorded in ``seeded.present`` with zero DB writes.
    - When ``download_bundles=True`` and ``download_url`` + archive metadata are present
      on a commercial hosted entry, downloads, verifies, and stages the archive into
      object storage (skipping already-staged bundles with zero network/storage writes).
    - Once the download host is unreachable (``UNREACHABLE``), remaining downloads are
      short-circuited without trying them again.
    - Invalid entries (e.g., non-hostable license marked ``commercial_use=True``,
      mismatched SPDX hash) are isolated in ``seeded.failed`` without aborting others.
    - ``dry_run=True`` validates and classifies every entry without writing any DB row
      or downloading any bundle.
    """
    document = load_catalog_manifest(manifest_path)
    canonical_hashes = canonical_spdx_sha256_map()
    fetcher = fetch or download_bundle
    download_url = document.get("download_url")
    seeded = Seeded()
    unreachable: str | None = None

    only_set: set[str] | None = None
    if only is not None:
        if isinstance(only, str):
            only_set = {only.strip()} if only.strip() else set()
        else:
            only_set = {str(item).strip() for item in only if str(item).strip()}

    manifest_names: set[str] = set()
    for index, raw_entry in enumerate(document["entries"]):
        raw_name = (
            str(raw_entry.get("name") or "").strip()
            if isinstance(raw_entry, Mapping)
            else ""
        )
        entry_label = raw_name or f"entry[{index}]"
        if raw_name:
            manifest_names.add(raw_name)
        if only_set is not None and raw_name not in only_set:
            continue
        try:
            validated = validate_catalog_entry(
                raw_entry, canonical_hashes=canonical_hashes
            )
            name = validated["name"]

            bundle_error: str | None = None
            if (
                download_bundles
                and not dry_run
                and download_url
                and validated["commercial_use"]
                and validated["archive"]
            ):
                target_bucket = catalog_storage_bucket(bucket)
                if not target_bucket:
                    bundle_error = "catalog_bucket_unconfigured"
                else:
                    client = (
                        storage_client
                        if storage_client is not None
                        else get_storage_client()
                    )
                    marker = _read_staging_marker(
                        validated, storage_client=client, bucket=target_bucket
                    )
                    needs_stage = marker is None
                    needs_register = marker is not None and _needs_corpus_registration(
                        validated, marker, client=client, bucket=target_bucket
                    )
                    if needs_stage or needs_register:
                        if unreachable is not None:
                            bundle_error = f"not tried: {unreachable}"
                        else:
                            try:
                                body = fetcher(
                                    download_url + validated["archive"],
                                    sha256=validated["archive_sha256"],
                                    size=validated["archive_size"],
                                )
                            except UNREACHABLE as exc:
                                fetch_reason = str(exc) or type(exc).__name__
                                unreachable = f"the download host was unreachable ({fetch_reason})"
                                bundle_error = unreachable
                            else:
                                if (
                                    len(body) != validated["archive_size"]
                                    or hashlib.sha256(body).hexdigest()
                                    != validated["archive_sha256"]
                                ):
                                    raise CatalogSeedError(
                                        f"{name}: downloaded archive does not match manifest size or SHA-256"
                                    )
                                _stage_bundle(
                                    validated,
                                    body,
                                    storage_client=client,
                                    bucket=target_bucket,
                                    register_only=not needs_stage,
                                    existing_marker=marker,
                                )

            if bundle_error is not None:
                logger.warning(
                    "rl_catalog_bundle_not_staged", name=name, error=bundle_error
                )
                seeded.failed[name] = bundle_error

            if registered(validated):
                seeded.present.append(name)
                continue
            if dry_run:
                seeded.registered.append(name)
                continue
            linked_suite = _upsert_entry(validated)
            seeded.registered.append(name)
            if linked_suite:
                seeded.locked.append(name)
        except Exception as exc:  # noqa: BLE001 - isolate per-entry failures
            reason = (
                f"{exc.code}: {exc.message}"
                if isinstance(exc, HostedHarnessError)
                else str(exc) or type(exc).__name__
            )
            logger.warning(
                "rl_catalog_entry_not_seeded", name=entry_label, error=reason
            )
            seeded.failed[entry_label] = reason

    if prune_stale and not dry_run and only_set is None:
        RlCatalogEntry.objects.exclude(name__in=manifest_names).delete()

    return seeded


def serialize_catalog_metadata(
    entry: Mapping[str, Any] | RlCatalogEntry,
) -> dict[str, Any]:
    """Build the standard read-only catalog metadata dict for API responses."""
    if isinstance(entry, RlCatalogEntry):
        spdx = entry.spdx
        commercial_use = bool(entry.commercial_use)
        return {
            "license_spdx": spdx,
            "license_label": license_label_for(spdx, commercial_use),
            "commercial_use": commercial_use,
            "backed_task_count": int(entry.backed_task_count),
            "upstream_total_tasks": int(entry.upstream_total_tasks),
            "evaluation_only": bool(entry.evaluation_only),
            "domain": entry.domain or None,
            "module": entry.module or None,
            "attribution": entry.attribution or None,
        }
    spdx = str(entry.get("spdx") or "")
    commercial_use = bool(entry.get("commercial_use", False))
    return {
        "license_spdx": spdx or None,
        "license_label": license_label_for(spdx, commercial_use) if spdx else None,
        "commercial_use": commercial_use,
        "backed_task_count": int(entry.get("backed_task_count") or 0),
        "upstream_total_tasks": int(entry.get("upstream_total_tasks") or 0),
        "evaluation_only": bool(entry.get("evaluation_only", False)),
        "domain": str(entry.get("domain") or "") or None,
        "module": str(entry.get("module") or "") or None,
        "attribution": str(entry.get("attribution") or "") or None,
    }


def _manifest_entries_by_name() -> dict[str, dict[str, Any]]:
    try:
        doc = load_catalog_manifest()
    except CatalogSeedError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in doc.get("entries") or ():
        if isinstance(item, Mapping) and item.get("name"):
            name = str(item["name"]).strip()
            out[name] = serialize_catalog_metadata(item)
    return out


def catalog_metadata_index() -> tuple[
    dict[str, dict[str, Any]], dict[str, dict[str, Any]]
]:
    """Return read-only ``(by_name, by_suite_digest)`` metadata maps (zero DB writes).

    Reads from ``RlCatalogEntry`` first; falls back to the pinned manifest for any
    entries not yet seeded so read endpoints remain zero-write and deterministic.
    """
    by_name = _manifest_entries_by_name()
    by_suite_digest: dict[str, dict[str, Any]] = {}
    try:
        for row in RlCatalogEntry.objects.all():
            payload = serialize_catalog_metadata(row)
            by_name[row.name] = payload
            if row.suite_digest:
                by_suite_digest[row.suite_digest] = payload
    except DatabaseError as exc:
        # Table may not exist yet in isolated unit-test environments without migrations.
        logger.warning(
            "rl_catalog_metadata_index_db_unavailable",
            error=str(exc) or type(exc).__name__,
        )
    return by_name, by_suite_digest


_NAME_ALIASES: dict[str, str] = {
    "portsim": "portsim_barcelona",
    "airops": "airops_bts",
    "openai_math": "openai_math_lean",
    "fleurs": "fleurs_asr",
    "sarvam_ocr": "sarvam_indic_ocr",
    "geoguesser": "street_geolocation",
    "retroenv": "retro_env",
}


def lookup_catalog_metadata(
    *,
    name: str | None = None,
    suite_digest: str | None = None,
    is_system: bool = False,
    by_name: Mapping[str, dict[str, Any]] | None = None,
    by_suite_digest: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve catalog license & backed-count metadata for system/builtin or digest-matched releases.

    Name/alias lookup is permitted ONLY when ``is_system=True`` so an arbitrary org-owned
    release named e.g. ``wordle`` cannot inherit ALK's license badge or task counts without
    matching a seeded ``suite_digest``.
    """
    if not is_system and not suite_digest:
        return None
    if by_name is None or by_suite_digest is None:
        by_name, by_suite_digest = catalog_metadata_index()
    if suite_digest and suite_digest in by_suite_digest:
        return dict(by_suite_digest[suite_digest])
    if is_system and name:
        raw = str(name).strip()
        normalized = raw.lower().replace("-", "_")
        candidates = (raw, raw.lower(), normalized, _NAME_ALIASES.get(normalized, ""))
        for candidate in candidates:
            if candidate and candidate in by_name:
                return dict(by_name[candidate])
    return None
