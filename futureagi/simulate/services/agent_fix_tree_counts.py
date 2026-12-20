"""Size evidence for an epoch: cache counts, not decisions or repository content."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from tarfile import TarInfo
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

logger = structlog.get_logger(__name__)
CACHE_ERRORS = (ConnectionInterrupted, RedisError, OSError)


def over_tree_limits(files: int, size: int, entries: int) -> bool:
    max_files = settings.AGENT_FIX_MAX_TREE_FILES
    return (
        files > max_files
        or entries > 2 * max_files
        or size > settings.AGENT_FIX_MAX_TREE_BYTES
    )


@dataclass(frozen=True)
class TreeSize:
    files: int
    size: int
    entries: int
    complete: bool

    def over(self) -> bool | None:
        if over_tree_limits(self.files, self.size, self.entries):
            return True
        return False if self.complete else None

    @classmethod
    def from_members(
        cls, members: Iterable[TarInfo], *, stop_at_limit: bool
    ) -> "TreeSize":
        files = size = entries = 0
        for member in members:
            entries += 1
            if member.isfile():
                files += 1
                size += member.size
            if stop_at_limit and over_tree_limits(files, size, entries):
                return cls(files, size, entries, complete=False)
        return cls(files, size, entries, complete=True)


def checkout_size_key(
    organization_id: UUID,
    workspace_id: UUID | None,
    installation_id: str | None,
    repository: str,
    commit: str,
) -> str:
    reader = f"private:{installation_id}" if installation_id is not None else "public"
    return (
        f"agent-fix:checkout-size:{organization_id}:{workspace_id}:{reader}:"
        f"{repository.lower()}:{commit.lower()}"
    )


def archive_size_key(object_key: str) -> str:
    # Every successful write gets its own object key, including replacements.
    return f"agent-fix:archive-size:{object_key}"


def kept_size(key: str) -> TreeSize | None:
    try:
        value = cache.get(key)
    except CACHE_ERRORS as exc:
        logger.warning(
            "agent_fix_tree_size_cache_unavailable", error=type(exc).__name__
        )
        return None
    if not isinstance(value, dict):
        return None
    try:
        return TreeSize(**value)
    except TypeError:
        return None


def keep_size(key: str, counts: TreeSize) -> None:
    try:
        cache.set(key, asdict(counts), 24 * 3600)
    except CACHE_ERRORS as exc:
        logger.warning(
            "agent_fix_tree_size_cache_unavailable", error=type(exc).__name__
        )
