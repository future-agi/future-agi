"""The size limits an epoch puts on an agent's tree, and the launch's check of a
GitHub agent's repository against them before anything is billed.

Candidate comparison refuses a base tree over these limits. Launch refuses it
before paid work when the commit listing or stored archive proves it too large.
The launch form reads only the listing; it never fetches or unpacks the code.

Imports nothing of the engine, the launch or the selectors: they all import this.
"""

import io
import re
import tarfile
import zlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.code_archives import stored_commit_archive
from simulate.services.harness_agent_versions import own_credential_set
from simulate.services.harness_github import (
    github_get,
    read_credential,
    safe_repository,
)
from simulate.services.harness_versioning.versions import pins_runs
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


@dataclass(frozen=True)
class PinnedTree:
    organization_id: UUID
    workspace_id: UUID | None
    repository: str
    commit: str


def _pinned_tree(job: HostedHarnessJob, source: Any) -> PinnedTree | None:
    if not isinstance(source, Mapping) or source.get("kind") != "github":
        return None
    repository = str(source.get("repository") or "")
    commit = str(source.get("commit_sha") or source.get("ref") or "").lower()
    if not safe_repository(repository) or not _COMMIT.fullmatch(commit):
        return None
    return PinnedTree(job.organization_id, job.workspace_id, repository.lower(), commit)


def run_tree(run: HostedHarnessJob) -> PinnedTree | None:
    return _pinned_tree(run, (run.payload or {}).get("source"))


def baseline_tree(environment: HostedHarnessJob) -> PinnedTree | None:
    """The tree a selected run with no version overrides would fetch."""
    if pins_runs(environment):
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=environment.agent_version_id,
                agent_version__deleted=False,
            )
            .only("preflight_status", "source_kind", "source")
            # own_credential_set distinguishes discarded legacy rows by this bit.
            .annotate(blobless=Q(credential_blob__isnull=True) | Q(credential_blob=""))
            .first()
        )
        if runtime is not None and own_credential_set(runtime):
            source = {"kind": runtime.source_kind, **(runtime.source or {})}
            return _pinned_tree(environment, source)
    # Legacy versions run the environment's payload, not the shared runtime's source.
    return run_tree(environment)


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


def listed_tree_size(tree: PinnedTree) -> TreeSize | None:
    """Read only the listing of this commit, never its code."""
    key = f"agent-fix:tree-size:{tree.organization_id}:{tree.repository}:{tree.commit}"
    kept = cache.get(key)
    if isinstance(kept, dict):
        try:
            return TreeSize(**kept)
        except TypeError:
            cache.delete(key)
    try:
        with read_credential(
            tree.organization_id, tree.workspace_id, allow_public=True
        ) as credential:
            response = github_get(
                f"/repos/{tree.repository}/git/trees/{tree.commit}?recursive=1",
                accept="application/vnd.github+json",
                credential=credential,
                purpose="agent_fix_tree_size",
            )
    except HostedHarnessError as exc:
        logger.warning(
            "agent_fix_tree_listing_unavailable",
            commit=tree.commit,
            code=exc.code,
        )
        return None
    found = _listed_size(response.body) if response.status == "ok" else None
    if found is None:
        logger.info(
            "agent_fix_tree_listing_unread",
            commit=tree.commit,
            status=response.status,
        )
        return None
    cache.set(key, asdict(found), _LISTING_KEPT_FOR)
    return found


def tree_blocker(source_run: HostedHarnessJob) -> HostedHarnessError | None:
    """The refusal of a run whose GitHub repository GitHub lists as over the
    limits; None when it is not, or when the listing could not be read. Never
    reads the code, so the launch form may ask it."""
    tree = run_tree(source_run)
    found = listed_tree_size(tree) if tree is not None else None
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


@dataclass(frozen=True)
class TreeCheck:
    tree: PinnedTree | None
    over: bool | None

    def blocker(self, current: PinnedTree | None) -> HostedHarnessError | None:
        if current != self.tree:
            return HostedHarnessError(
                "fix_tree_source_changed",
                "The agent source changed during the tree check. Try again.",
                status_code=409,
                retryable=True,
            )
        return tree_too_large() if self.over else None


def check_tree(tree: PinnedTree | None) -> TreeCheck:
    """Read outside row locks. A partial listing can prove a tree too large but
    not that it fits. If neither listing nor archive decides, allow launch."""
    if tree is None:
        return TreeCheck(None, None)
    found = listed_tree_size(tree)
    over = found.over() if found is not None else None
    if over is None:
        body = stored_commit_archive(
            organization_id=tree.organization_id,
            workspace_id=tree.workspace_id,
            repository=tree.repository,
            commit_sha=tree.commit,
        )
        over = _archive_over_limits(body) if body is not None else None
        if over is None:
            logger.warning("agent_fix_tree_size_unknown", commit=tree.commit)
    return TreeCheck(tree, over)


def require_tree_within_limits(source_run: HostedHarnessJob) -> None:
    if check_tree(run_tree(source_run)).over:
        raise tree_too_large()
