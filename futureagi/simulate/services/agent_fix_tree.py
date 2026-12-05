"""The size limits an epoch puts on an agent's tree, and the launch's check of a
GitHub agent's repository against them before anything is billed.

Every candidate's tree is compared with the base's through ``archive_files``,
which refuses a tree over these limits. A launch refuses such a repository first,
from GitHub's listing of the run's commit, so the epoch never pays for runs of the
base version it could not compare any candidate with. Reading the listing never
fetches or unpacks the agent's code: the launch form reads it too.

Imports nothing of the engine, the launch or the selectors: they all import this.
"""

import io
import re
import tarfile
import zlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache

from simulate.models import HostedHarnessJob
from simulate.services.code_archives import stored_commit_archive
from simulate.services.harness_github import (
    github_get,
    read_credential,
    safe_repository,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

_COMMIT = re.compile(r"^[0-9a-f]{40}$")
# A tree entry Git stores as a link: the archive holds it as a link, not a file.
_LINK_MODE = "120000"
# A commit's tree never changes, so its counts are kept a day.
_LISTING_KEPT_FOR = 24 * 3600


def over_tree_limits(files: int, size: int, entries: int) -> bool:
    """Whether a tree of ``files`` regular files of ``size`` bytes in all, and
    ``entries`` entries of every kind, is over what an epoch takes. A folder or
    link is an entry too. A tree has fewer of them than files, so twice the file
    limit bounds the entries of every kind."""
    max_files = settings.AGENT_FIX_MAX_TREE_FILES
    return (
        files > max_files
        or entries > 2 * max_files
        or size > settings.AGENT_FIX_MAX_TREE_BYTES
    )


def tree_too_large() -> HostedHarnessError:
    """The launch's refusal of an agent whose tree is over the limits."""
    files = settings.AGENT_FIX_MAX_TREE_FILES
    megabytes = settings.AGENT_FIX_MAX_TREE_BYTES // (1024 * 1024)
    return HostedHarnessError(
        "fix_tree_too_large",
        "This agent's repository is too large for an epoch. An epoch takes at"
        f" most {files:,} files and {megabytes:,} MB of code.",
        status_code=413,
    )


@dataclass(frozen=True)
class TreeSize:
    """A tree's regular files, their bytes, and its entries of every kind, the
    ``source/`` folder included. ``complete`` is False when GitHub listed only
    part of it."""

    files: int
    size: int
    entries: int
    complete: bool

    def over(self) -> bool | None:
        """Whether the tree is over the limits; None when the part listed is not."""
        if over_tree_limits(self.files, self.size, self.entries):
            return True
        return False if self.complete else None


def _pinned_github(source_run: HostedHarnessJob) -> tuple[str, str] | None:
    """The repository and commit a GitHub agent's run ran; None for any other run,
    or one whose commit was not recorded."""
    source = (source_run.payload or {}).get("source") or {}
    if not isinstance(source, Mapping) or source.get("kind") != "github":
        return None
    repository = str(source.get("repository") or "")
    commit = str(source.get("commit_sha") or "").lower()
    if not safe_repository(repository) or not _COMMIT.fullmatch(commit):
        return None
    return repository, commit


def _listed_size(body: Any) -> TreeSize | None:
    """The size of the tree GitHub listed, as the archive a fix reads holds it:
    every entry of the commit under one ``source/`` folder, a link or a submodule
    an entry but no file."""
    if not isinstance(body, Mapping) or not isinstance(body.get("tree"), list):
        return None
    complete = not body.get("truncated")
    files = size = 0
    entries = 1
    for item in body["tree"]:
        if not isinstance(item, Mapping):
            complete = False
            continue
        entries += 1
        if item.get("type") != "blob" or str(item.get("mode")) == _LINK_MODE:
            continue
        files += 1
        length = item.get("size")
        if isinstance(length, int) and not isinstance(length, bool) and length >= 0:
            size += length
        else:
            # A file of unknown size: the listing can no longer show the tree fits.
            complete = False
    return TreeSize(files=files, size=size, entries=entries, complete=complete)


def listed_tree_size(source_run: HostedHarnessJob) -> TreeSize | None:
    """The size of the tree a GitHub agent's run ran, from GitHub's listing of its
    commit; None when the run has no GitHub commit or GitHub did not answer. Reads
    only the listing, never the code."""
    pinned = _pinned_github(source_run)
    if pinned is None:
        return None
    repository, commit = pinned
    key = (
        f"agent-fix:tree-size:{source_run.organization_id}:"
        f"{repository.lower()}:{commit}"
    )
    kept = cache.get(key)
    if isinstance(kept, dict):
        try:
            return TreeSize(**kept)
        except TypeError:
            cache.delete(key)
    try:
        with read_credential(
            source_run.organization_id, source_run.workspace_id, allow_public=True
        ) as credential:
            response = github_get(
                f"/repos/{repository}/git/trees/{commit}?recursive=1",
                accept="application/vnd.github+json",
                credential=credential,
                purpose="agent_fix_tree_size",
            )
    except HostedHarnessError as exc:
        logger.warning(
            "agent_fix_tree_listing_unavailable",
            run=str(source_run.id),
            code=exc.code,
        )
        return None
    found = _listed_size(response.body) if response.status == "ok" else None
    if found is None:
        logger.info(
            "agent_fix_tree_listing_unread",
            run=str(source_run.id),
            status=response.status,
        )
        return None
    cache.set(key, asdict(found), _LISTING_KEPT_FOR)
    return found


def tree_blocker(source_run: HostedHarnessJob) -> HostedHarnessError | None:
    """The refusal of a run whose GitHub repository GitHub lists as over the
    limits; None when it is not, or when the listing could not be read. Never
    reads the code, so the launch form may ask it."""
    found = listed_tree_size(source_run)
    if found is not None and found.over():
        return tree_too_large()
    return None


def _archive_over_limits(body: bytes) -> bool | None:
    """Whether a ``source/``-rooted tar.gz is over the limits, read header by
    header with no file extracted, stopping at the first header past a limit; None
    when it is not a tar.gz."""
    files = size = entries = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            for member in archive:
                entries += 1
                if member.isfile():
                    files += 1
                    size += member.size
                if over_tree_limits(files, size, entries):
                    return True
    # A truncated or corrupt gzip raises past TarError.
    except (tarfile.TarError, EOFError, zlib.error, OSError):
        return None
    return False


def require_tree_within_limits(source_run: HostedHarnessJob) -> None:
    """Refuse a launch whose GitHub repository is over the limits, before the fix
    exists.

    GitHub's listing decides when it was read in full. Otherwise (GitHub did not
    answer, or listed only part of a tree that fits so far) the archive of the
    commit the platform stored when the run fetched it is read, header by header.
    Without either, the launch goes ahead, as it did before, and candidate
    processing still refuses the tree. It never fetches the code from GitHub, so a
    launch is never held on a clone."""
    found = listed_tree_size(source_run)
    over = found.over() if found is not None else None
    if over is not None:
        if over:
            raise tree_too_large()
        return
    pinned = _pinned_github(source_run)
    if pinned is None:
        return
    repository, commit = pinned
    body = stored_commit_archive(
        organization_id=source_run.organization_id,
        workspace_id=source_run.workspace_id,
        repository=repository,
        commit_sha=commit,
    )
    if body is None:
        logger.warning("agent_fix_tree_size_unknown", run=str(source_run.id))
        return
    if _archive_over_limits(body):
        raise tree_too_large()
