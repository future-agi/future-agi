"""Resolve file ordinals against the authorized, immutable published version."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from model_hub.models.skills_hub import HubSkillFile, HubSkillVersion
from model_hub.services.skills_hub.errors import SkillsHubError
from tracer.utils.skill_files_read import MAX_COUNT, valid_ordinals

MAX_INDEX_FILES = 20_000
FileIndex = Mapping[str, tuple[str, ...]]


def _too_large() -> SkillsHubError:
    return SkillsHubError(
        "runtime_read_too_large",
        "Choose a version to narrow this read.",
        status=503,
    )


def version_file_index(
    versions: Iterable[HubSkillVersion], *, limit: int | None = None
) -> dict[str, tuple[str, ...]]:
    """Index complete file lists of workspace-scoped versions, never DB collation."""
    limit = MAX_INDEX_FILES if limit is None else limit
    versions = list(versions)
    if not versions:
        return {}
    if sum(version.file_count for version in versions) > limit:
        raise _too_large()
    files: dict[str, list[str]] = {str(version.pk): [] for version in versions}
    rows = HubSkillFile.objects.filter(version__in=versions).values_list(
        "version_id", "path"
    )
    for read, (version_id, path) in enumerate(rows.iterator(chunk_size=2000), 1):
        if read > limit:
            raise _too_large()
        files[str(version_id)].append(path)
    if any(len(files[str(v.pk)]) != v.file_count for v in versions):
        # A missing row would shift every ordinal after it.
        raise SkillsHubError(
            "runtime_read_unavailable", "Published files are unavailable.", status=503
        )
    return {key: tuple(sorted(paths)) for key, paths in files.items()}


@dataclass(frozen=True)
class LoadFiles:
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


def read_count(value: Any) -> int:
    # ClickHouse stores numeric attributes in a Float64 map.
    if type(value) not in (float, int) or not 0 <= value <= MAX_COUNT:
        return 0
    return int(value) if value == int(value) else 0


def map_load_files(row: Mapping[str, Any], index: FileIndex) -> LoadFiles:
    """Validate each batch before combining it with any other batch."""
    ordinals = row.get("files_read_ordinals", ())
    unmanaged = read_count(row.get("files_read_unmanaged"))
    dropped = read_count(row.get("files_read_dropped"))
    files = index.get(str(row.get("skill_version_id") or ""))
    if not valid_ordinals(ordinals) or files is None:
        return LoadFiles(unmanaged=unmanaged, dropped=dropped, malformed=True)
    distinct = dict.fromkeys(ordinals)
    return LoadFiles(
        ordinals=tuple(i for i in distinct if i < len(files)),
        unmatched=sum(i >= len(files) for i in distinct),
        unmanaged=unmanaged,
        dropped=dropped,
    )
