"""Map per-file read evidence to published file names, server-side.

A skill.load reports files read as (ordinal, sha256) pairs. An ordinal is the
0-based index into the version's file paths in Unicode code-point order, the
same canonical order as ``manifest_digest``. A pair names a file only when the
stored version has a file at that ordinal with exactly that hash. Anything
else is counted, never kept: the emitter's values are not echoed and no path
is ever taken from telemetry.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Any

from model_hub.models.skills_hub import HubSkillFile, HubSkillVersion
from model_hub.services.skills_hub.errors import SkillsHubError

MAX_ENTRIES = 64
MAX_COUNT = 2**31 - 1
# Published file rows one read may map (versions x files).
MAX_INDEX_FILES = 20_000

# (path, sha256) of every published file of one version, in ordinal order.
FileIndex = Mapping[str, tuple[tuple[str, str], ...]]


def _too_large() -> SkillsHubError:
    return SkillsHubError(
        "runtime_read_too_large",
        "Choose a version to narrow this read.",
        status=503,
    )


def version_file_index(
    versions: Iterable[HubSkillVersion], *, limit: int | None = None
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Published files of already authorized versions, in ordinal order.

    Callers pass versions they have scoped to the principal's workspace. The
    read is bounded by the versions' file counts and again while reading.
    """
    limit = MAX_INDEX_FILES if limit is None else limit
    versions = list(versions)
    if not versions:
        return {}
    if sum(version.file_count for version in versions) > limit:
        raise _too_large()
    files: dict[str, list[tuple[str, str]]] = {
        str(version.pk): [] for version in versions
    }
    rows = HubSkillFile.objects.filter(version__in=versions).values_list(
        "version_id", "path", "sha256"
    )
    read = 0
    for version_id, path, sha256 in rows.iterator(chunk_size=2000):
        read += 1
        if read > limit:
            raise _too_large()
        files[str(version_id)].append((path, sha256))
    # Python orders str by code point, as manifest_digest does; never the
    # database collation.
    return {key: tuple(sorted(value)) for key, value in files.items()}


@dataclass(frozen=True)
class LoadFiles:
    """One load's evidence. Only mapped ordinals and counts are kept."""

    ordinals: tuple[int, ...] = ()
    unmatched: int = 0
    unmanaged: int = 0
    dropped: int = 0
    malformed: bool = False

    @property
    def has_evidence(self) -> bool:
        return bool(
            self.ordinals
            or self.unmatched
            or self.unmanaged
            or self.dropped
            or self.malformed
        )


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if not isfinite(number) or number < 0 or number > MAX_COUNT:
        return 0
    if number != int(number):
        return 0
    return int(number)


def map_load_files(row: Mapping[str, Any], index: FileIndex) -> LoadFiles:
    """Map one load row's entries; dedup on (version, ordinal), first read first."""
    ordinals = list(row.get("files_read_ordinals") or ())
    hashes = list(row.get("files_read_sha256") or ())
    unmanaged = _count(row.get("files_read_unmanaged"))
    dropped = _count(row.get("files_read_dropped"))
    if not ordinals and not hashes:
        return LoadFiles(unmanaged=unmanaged, dropped=dropped)
    files = index.get(str(row.get("skill_version_id") or ""))
    if files is None or len(ordinals) != len(hashes) or len(ordinals) > MAX_ENTRIES:
        return LoadFiles(unmanaged=unmanaged, dropped=dropped, malformed=True)
    mapped: list[int] = []
    unmatched = 0
    for ordinal, sha256 in zip(ordinals, hashes, strict=True):
        if (
            type(ordinal) is int
            and 0 <= ordinal < len(files)
            and isinstance(sha256, str)
            and files[ordinal][1] == sha256
        ):
            if ordinal not in mapped:
                mapped.append(ordinal)
        else:
            unmatched += 1
    return LoadFiles(
        ordinals=tuple(mapped),
        unmatched=unmatched,
        unmanaged=unmanaged,
        dropped=dropped,
    )
