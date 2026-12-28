"""Safe sealed-archive file inspection for the Read-Only Environment Hub MCP server.

Reads ONLY the C4-certified sealed `environment_release` archive via
`download_release_archive(version.environment_release.object_key)`. Enforces:
- Public visibility strictly through `public_versions()` / `public_version_for_ref()`.
- Refusal of BYO-only, Tier-2 unmaterialized pointers, uncertified versions, and
  versions missing an active `environment_release`.
- In-memory tar inspection of regular files only (no symlinks, hardlinks,
  devices, FIFOs, `..`, backslashes, control chars, or leading `/`).
- Defense-in-depth denylist rejecting paths under `solution/`, `solutions/`,
  `verifier/`, `verifiers/`, `tests/`, `held/`, `answer/`, `answers/`,
  `expected/`, `gold/`, `oracle/`, `ground_truth/`, names starting with
  `reference`, `answer`, `expected`, `gold`, `oracle`, `ground_truth`,
  `ground-truth`, and any path matching `version.withheld_globs`.
- Hard compressed release-archive size cap (`MAX_RELEASE_ARCHIVE_BYTES`) via
  `stat_private_object()` pre-flight check and post-download guard.
- Immutable Django cache entries keyed by `env_hub_mcp:files:{environment_digest}`
  (directory index) and `env_hub_mcp:file:{environment_digest}:{sha256(path)}`
  (individual file payloads).
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import tarfile
import zlib
from collections.abc import Mapping, Sequence
from typing import Any, Final

from django.core.cache import cache

from simulate.models.env_hub import EnvHubVersion
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub import (
    is_certified_hub_version,
    public_moderation_category,
    public_notice_entry,
    public_version_for_ref,
)
from simulate.services import harness_releases
from simulate.services.env_hub_mcp.contracts import (
    MCP_MAX_FILE_BYTES,
    ToolError,
    ToolErrorCode,
)
from simulate.services.env_hub_mcp.dispatch import (
    parse_public_ref,
    validate_semver,
)
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.private_storage import stat_private_object

__all__ = [
    "FILE_INDEX_CACHE_KEY_PREFIX",
    "FILE_INDEX_CACHE_TTL_SECONDS",
    "FILE_PAYLOAD_CACHE_KEY_PREFIX",
    "MAX_FILE_LIST_LIMIT",
    "MAX_RELEASE_ARCHIVE_BYTES",
    "is_denied_path",
    "is_tier2_pointer_version",
    "list_environment_files",
    "read_environment_file",
]

FILE_INDEX_CACHE_KEY_PREFIX: Final[str] = "env_hub_mcp:files:"
FILE_PAYLOAD_CACHE_KEY_PREFIX: Final[str] = "env_hub_mcp:file:"
FILE_INDEX_CACHE_TTL_SECONDS: Final[int] = 3600
MAX_FILE_LIST_LIMIT: Final[int] = 200
MAX_RELEASE_ARCHIVE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_TAR_MEMBERS: Final[int] = 50_000
MAX_TAR_TOTAL_BYTES: Final[int] = 128 * 1024 * 1024

_DENIED_SEGMENTS: Final[frozenset[str]] = frozenset(
    {
        "solution",
        "solutions",
        "verifier",
        "verifiers",
        "tests",
        "held",
        "answer",
        "answers",
        "expected",
        "gold",
        "oracle",
        "ground_truth",
        "ground-truth",
    }
)
_DENIED_NAME_PREFIXES: Final[tuple[str, ...]] = (
    "reference",
    "answer",
    "expected",
    "gold",
    "oracle",
    "ground_truth",
    "ground-truth",
)


def _normalize_relative_path(raw_path: str) -> str | None:
    """Normalize a POSIX archive path, rejecting absolute, traversal, or control paths."""
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or "\x00" in raw_path
        or "\\" in raw_path
        or raw_path.startswith("/")
        or raw_path.endswith("/")
    ):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        return None

    clean_parts: list[str] = []
    for part in raw_path.split("/"):
        if part == "..":
            return None
        if part in ("", "."):
            continue
        clean_parts.append(part)
    if not clean_parts:
        return None
    return "/".join(clean_parts)


def _normalize_prefix(raw_prefix: str) -> str:
    if not raw_prefix:
        return ""
    if (
        "\x00" in raw_prefix
        or "\\" in raw_prefix
        or raw_prefix.startswith("/")
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_prefix)
    ):
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "Invalid file prefix.",
        )
    parts = raw_prefix.split("/")
    if any(part == ".." for part in parts):
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "Invalid file prefix.",
        )
    trailing_slash = raw_prefix.endswith("/")
    clean_parts = [part for part in parts if part not in ("", ".")]
    if not clean_parts:
        return ""
    normalized = "/".join(clean_parts)
    return f"{normalized}/" if trailing_slash else normalized


def _matches_withheld_glob(path: str, pattern: str) -> bool:
    if not isinstance(pattern, str) or not pattern:
        return False
    candidates = [pattern]
    if "**/" in pattern:
        candidates.append(pattern.replace("**/", ""))
    lowered_path = path.lower()
    for candidate in candidates:
        if fnmatch.fnmatchcase(path, candidate) or fnmatch.fnmatchcase(
            lowered_path, candidate.lower()
        ):
            return True
    return False


def is_denied_path(
    path: str,
    withheld_globs: Sequence[str] = (),
) -> bool:
    """Return True if `path` is unsafe, denied by defense-in-depth rules, or withheld."""
    normalized = _normalize_relative_path(path)
    if normalized is None:
        return True
    lower_parts = [part.lower() for part in normalized.split("/")]
    for part in lower_parts:
        if part in _DENIED_SEGMENTS:
            return True
        if part.startswith(_DENIED_NAME_PREFIXES):
            return True
    for glob_pattern in withheld_globs:
        if _matches_withheld_glob(normalized, glob_pattern):
            return True
    return False


def is_tier2_pointer_version(version: EnvHubVersion) -> bool:
    """Return True when `version` is an unmaterialized Tier 2 upstream pointer."""
    if version.byo_only or version.environment_release_id is not None:
        return False
    return EnvHubUpstreamPin.no_workspace_objects.filter(
        pointer_version_id=version.id,
        tier=UpstreamStorageTier.LONG_TAIL.value,
        sealed_version__isnull=True,
        deleted=False,
    ).exists()


def _resolve_inspectable_version(
    ref: str,
    version: str | None = None,
) -> tuple[EnvHubVersion, str]:
    """Resolve a public, hosted, certified, materialized version and its object key."""
    handle, name = parse_public_ref(ref)
    validated_version = validate_semver(version)

    resolved = public_version_for_ref(
        handle,
        name,
        version=validated_version,
        include_preview=False,
    )
    if resolved is None:
        notice_entry = public_notice_entry(handle, name)
        if notice_entry is not None:
            raise ToolError(
                ToolErrorCode.ENV_UNAVAILABLE,
                "Environment is unavailable.",
                details={"category": public_moderation_category(notice_entry)},
            )
        raise ToolError(
            ToolErrorCode.NOT_FOUND,
            "Environment or version not found.",
        )

    if resolved.byo_only:
        raise ToolError(
            ToolErrorCode.BYO_ONLY,
            "This environment is bring-your-own only; files are not hosted by Future AGI.",
        )

    if is_tier2_pointer_version(resolved):
        raise ToolError(
            ToolErrorCode.NOT_MATERIALIZED,
            "This environment is a Tier 2 pointer and has not been materialized yet.",
        )

    if not is_certified_hub_version(resolved):
        raise ToolError(
            ToolErrorCode.NOT_CERTIFIED,
            "File inspection is only available for certified environments.",
        )

    env_release = (
        resolved.environment_release
        if resolved.environment_release_id is not None
        else None
    )
    if (
        env_release is None
        or getattr(env_release, "deleted", False)
        or not env_release.object_key
    ):
        raise ToolError(
            ToolErrorCode.NOT_MATERIALIZED,
            "Sealed environment archive is not materialized.",
        )

    return resolved, env_release.object_key


def _version_digest(version: EnvHubVersion) -> str:
    digest = version.environment_digest
    if not digest and version.environment_release is not None:
        digest = version.environment_release.digest
    return digest


def _cache_key_for_version(version: EnvHubVersion) -> str:
    return f"{FILE_INDEX_CACHE_KEY_PREFIX}{_version_digest(version)}"


def _file_cache_key(version: EnvHubVersion, clean_path: str) -> str:
    path_hash = hashlib.sha256(clean_path.encode("utf-8")).hexdigest()
    return f"{FILE_PAYLOAD_CACHE_KEY_PREFIX}{_version_digest(version)}:{path_hash}"


def _stat_archive_size(object_key: str) -> int | None:
    """Return compressed release archive size via `stat_private_object` when available."""
    try:
        stat = stat_private_object(object_key)
    except Exception:  # noqa: BLE001 - fall back to download path if stat is unavailable
        return None
    raw_size = getattr(stat, "size", None)
    if (
        isinstance(raw_size, int)
        and not isinstance(raw_size, bool)
        and raw_size >= 0
    ):
        return raw_size
    return None


def _download_archive_bytes(object_key: str) -> bytes:
    archive_size = _stat_archive_size(object_key)
    if archive_size is not None and archive_size > MAX_RELEASE_ARCHIVE_BYTES:
        raise ToolError(
            ToolErrorCode.TOO_LARGE,
            f"Sealed environment archive exceeds the {MAX_RELEASE_ARCHIVE_BYTES}-byte limit.",
            details={
                "size": archive_size,
                "max_bytes": MAX_RELEASE_ARCHIVE_BYTES,
            },
        )
    try:
        archive_bytes = harness_releases.download_release_archive(object_key)
    except HostedHarnessError as exc:
        if exc.code == "release_archive_missing":
            raise ToolError(
                ToolErrorCode.NOT_MATERIALIZED,
                "Sealed environment archive is missing from storage.",
            ) from exc
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Failed to retrieve sealed environment archive.",
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Failed to retrieve sealed environment archive.",
        ) from exc

    if len(archive_bytes) > MAX_RELEASE_ARCHIVE_BYTES:
        raise ToolError(
            ToolErrorCode.TOO_LARGE,
            f"Sealed environment archive exceeds the {MAX_RELEASE_ARCHIVE_BYTES}-byte limit.",
            details={
                "size": len(archive_bytes),
                "max_bytes": MAX_RELEASE_ARCHIVE_BYTES,
            },
        )
    return archive_bytes


def _index_archive_bytes(archive_bytes: bytes) -> list[dict[str, Any]]:
    """Build a sorted, immutable index of safe regular files in a tar archive."""
    entries_by_path: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    member_count = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
            for member in tar:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise ToolError(
                        ToolErrorCode.INTERNAL_ERROR,
                        "Environment archive exceeds maximum member limit.",
                    )
                # Regular files only: ignore directories, symlinks, hardlinks,
                # devices, and FIFOs.
                if not member.isfile():
                    continue
                normalized = _normalize_relative_path(member.name)
                if normalized is None or is_denied_path(normalized):
                    continue
                if member.size > MAX_TAR_TOTAL_BYTES:
                    raise ToolError(
                        ToolErrorCode.INTERNAL_ERROR,
                        "Environment archive exceeds maximum unpacked size limit.",
                    )
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                hasher = hashlib.sha256()
                file_size = 0
                while True:
                    chunk = extracted.read(65536)
                    if not chunk:
                        break
                    file_size += len(chunk)
                    total_bytes += len(chunk)
                    if total_bytes > MAX_TAR_TOTAL_BYTES:
                        raise ToolError(
                            ToolErrorCode.INTERNAL_ERROR,
                            "Environment archive exceeds maximum unpacked size limit.",
                        )
                    hasher.update(chunk)
                entries_by_path[normalized] = {
                    "path": normalized,
                    "size": file_size,
                    "sha256": hasher.hexdigest(),
                }
    except ToolError:
        raise
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Failed to inspect environment archive.",
        ) from exc

    return [entries_by_path[key] for key in sorted(entries_by_path)]


def _get_or_build_file_index(
    version: EnvHubVersion,
    object_key: str,
) -> list[dict[str, Any]]:
    cache_key = _cache_key_for_version(version)
    cached = cache.get(cache_key)
    if isinstance(cached, list):
        return cached
    archive_bytes = _download_archive_bytes(object_key)
    index = _index_archive_bytes(archive_bytes)
    cache.set(cache_key, index, timeout=FILE_INDEX_CACHE_TTL_SECONDS)
    return index


def _extract_single_file(
    archive_bytes: bytes,
    target_path: str,
    withheld_globs: Sequence[str],
) -> bytes | None:
    """Extract bytes for one validated, non-denied regular file from a tar archive."""
    matched_bytes: bytes | None = None
    member_count = 0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
            for member in tar:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise ToolError(
                        ToolErrorCode.INTERNAL_ERROR,
                        "Environment archive exceeds maximum member limit.",
                    )
                if not member.isfile():
                    continue
                normalized = _normalize_relative_path(member.name)
                if normalized != target_path:
                    continue
                if is_denied_path(normalized, withheld_globs):
                    raise ToolError(
                        ToolErrorCode.FILE_NOT_PUBLIC,
                        "Requested file is not publicly accessible.",
                    )
                if member.size > MCP_MAX_FILE_BYTES:
                    raise ToolError(
                        ToolErrorCode.TOO_LARGE,
                        f"File exceeds the {MCP_MAX_FILE_BYTES}-byte limit.",
                        details={
                            "size": member.size,
                            "max_bytes": MCP_MAX_FILE_BYTES,
                        },
                    )
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                data = extracted.read(MCP_MAX_FILE_BYTES + 1)
                if len(data) > MCP_MAX_FILE_BYTES:
                    raise ToolError(
                        ToolErrorCode.TOO_LARGE,
                        f"File exceeds the {MCP_MAX_FILE_BYTES}-byte limit.",
                        details={
                            "size": len(data),
                            "max_bytes": MCP_MAX_FILE_BYTES,
                        },
                    )
                matched_bytes = data
    except ToolError:
        raise
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Failed to read file from environment archive.",
        ) from exc

    return matched_bytes


def list_environment_files(
    ref: str,
    version: str | None = None,
    prefix: str = "",
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    """List public regular files in a certified sealed environment archive."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "offset must be a non-negative integer.",
        )
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > MAX_FILE_LIST_LIMIT
    ):
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            f"limit must be an integer between 1 and {MAX_FILE_LIST_LIMIT}.",
        )
    normalized_prefix = _normalize_prefix(prefix)

    resolved, object_key = _resolve_inspectable_version(ref, version)
    withheld_globs = tuple(
        item for item in (resolved.withheld_globs or ()) if isinstance(item, str)
    )
    index = _get_or_build_file_index(resolved, object_key)

    filtered: list[dict[str, Any]] = [
        {
            "path": entry["path"],
            "size": entry["size"],
            "sha256": entry["sha256"],
        }
        for entry in index
        if isinstance(entry, Mapping)
        and not is_denied_path(str(entry["path"]), withheld_globs)
        and (not normalized_prefix or str(entry["path"]).startswith(normalized_prefix))
    ]

    page = filtered[offset : offset + limit]
    next_offset: int | None = (
        offset + len(page) if offset + len(page) < len(filtered) else None
    )
    entry = resolved.entry
    return {
        "ref": f"@{entry.publisher.handle}/{entry.name}",
        "version": resolved.version,
        "files": page,
        "total": len(filtered),
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
    }


def read_environment_file(
    ref: str,
    version: str | None = None,
    path: str = "",
) -> dict[str, Any]:
    """Read a single public file (UTF-8 <= 256 KiB, or binary marker) from a sealed archive."""
    if not isinstance(path, str) or not path:
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "path must be a non-empty relative file path.",
        )
    normalized_path = _normalize_relative_path(path)
    if normalized_path is None or is_denied_path(normalized_path):
        raise ToolError(
            ToolErrorCode.FILE_NOT_PUBLIC,
            "Requested file is not publicly accessible.",
        )

    resolved, object_key = _resolve_inspectable_version(ref, version)
    withheld_globs = tuple(
        item for item in (resolved.withheld_globs or ()) if isinstance(item, str)
    )
    if is_denied_path(normalized_path, withheld_globs):
        raise ToolError(
            ToolErrorCode.FILE_NOT_PUBLIC,
            "Requested file is not publicly accessible.",
        )

    file_cache_key = _file_cache_key(resolved, normalized_path)
    cached_file = cache.get(file_cache_key)
    if isinstance(cached_file, Mapping) and cached_file.get("path") == normalized_path:
        return dict(cached_file)

    cache_key = _cache_key_for_version(resolved)
    cached_index = cache.get(cache_key)
    archive_bytes: bytes | None = None
    if isinstance(cached_index, list):
        index = cached_index
    else:
        archive_bytes = _download_archive_bytes(object_key)
        index = _index_archive_bytes(archive_bytes)
        cache.set(cache_key, index, timeout=FILE_INDEX_CACHE_TTL_SECONDS)

    indexed_entry = next(
        (
            item
            for item in index
            if isinstance(item, Mapping) and item.get("path") == normalized_path
        ),
        None,
    )
    if indexed_entry is None:
        raise ToolError(
            ToolErrorCode.NOT_FOUND,
            "File not found in environment archive.",
        )
    indexed_size = int(indexed_entry["size"])
    if indexed_size > MCP_MAX_FILE_BYTES:
        raise ToolError(
            ToolErrorCode.TOO_LARGE,
            f"File exceeds the {MCP_MAX_FILE_BYTES}-byte limit.",
            details={"size": indexed_size, "max_bytes": MCP_MAX_FILE_BYTES},
        )

    if archive_bytes is None:
        archive_bytes = _download_archive_bytes(object_key)
    raw_bytes = _extract_single_file(archive_bytes, normalized_path, withheld_globs)
    if raw_bytes is None:
        raise ToolError(
            ToolErrorCode.NOT_FOUND,
            "File not found in environment archive.",
        )

    payload: dict[str, Any]
    if b"\x00" in raw_bytes:
        payload = {
            "path": normalized_path,
            "size": len(raw_bytes),
            "binary": True,
        }
    else:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            payload = {
                "path": normalized_path,
                "size": len(raw_bytes),
                "binary": True,
            }
        else:
            payload = {
                "path": normalized_path,
                "size": len(raw_bytes),
                "text": text,
            }

    cache.set(file_cache_key, payload, timeout=FILE_INDEX_CACHE_TTL_SECONDS)
    return payload
