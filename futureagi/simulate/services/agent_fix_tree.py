"""Check a pinned GitHub source before an epoch incurs charges. The launch form
uses only metadata: Git entries and counts from the materialized checkout. Only a
launch may read the stored archive if those counts are unavailable.
"""

import io
import re
import tarfile
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db.models import F, Q

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.agent_fix_tree_counts import (
    CACHE_ERRORS,
    TreeSize,
    archive_size_key,
    checkout_size_key,
    keep_size,
    kept_size,
)
from simulate.services.code_archives import commit_archive_record, read_commit_archive
from simulate.services.harness_agent_versions import own_credential_set
from simulate.services.harness_github import (
    ReadCredential,
    github_get,
    safe_repository,
    take_workspace_read,
)
from simulate.services.harness_versioning.versions import pins_runs
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import GitHubAppTokenProvider

logger = structlog.get_logger(__name__)

_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_LINK_MODE = "120000"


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
class PinnedTree:
    organization_id: UUID
    workspace_id: UUID | None
    repository: str
    commit: str
    private: bool
    installation_id: str


def _pinned_tree(job: HostedHarnessJob, source: Any) -> PinnedTree | None:
    if not isinstance(source, Mapping) or source.get("kind") != "github":
        return None
    repository = str(source.get("repository") or "")
    commit = str(source.get("commit_sha") or source.get("ref") or "").lower()
    if not safe_repository(repository) or not _COMMIT.fullmatch(commit):
        return None
    private = source.get("visibility") == "private"
    return PinnedTree(
        job.organization_id,
        job.workspace_id,
        repository.lower(),
        commit,
        private=private,
        installation_id=str(source.get("installation_id") or "") if private else "",
    )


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
            .annotate(
                # own_credential_set distinguishes discarded legacy rows by this bit.
                blobless=Q(credential_blob__isnull=True) | Q(credential_blob=""),
                access=F("agent_payload__source_access"),
            )
            .first()
        )
        if runtime is not None and own_credential_set(runtime):
            access = runtime.access or {}
            # Match apply_agent_version, including the binding on a private source.
            source = {
                "kind": runtime.source_kind,
                **(runtime.source or {}),
                "visibility": access.get("visibility") or "public",
            }
            if access.get("installation_id"):
                source["installation_id"] = access["installation_id"]
            return _pinned_tree(environment, source)
    # Legacy versions run the environment's payload, not the shared runtime's source.
    return run_tree(environment)


def _listed_size(body: Any) -> TreeSize | None:
    if not isinstance(body, Mapping) or not isinstance(body.get("tree"), list):
        return None
    files = 0
    entries = 1  # The gateway's source/ root is not in the Git listing.
    for item in body["tree"]:
        if not isinstance(item, Mapping):
            continue
        entries += 1
        if item.get("type") == "blob" and str(item.get("mode")) != _LINK_MODE:
            files += 1
    # Even a complete listing measures Git blobs, not bytes after checkout filters.
    # The counts can prove overflow, but cannot establish that the checkout fits.
    return TreeSize(files, 0, entries, complete=False)


def _access_blocker(tree: PinnedTree) -> HostedHarnessError | None:
    if tree.organization_id and not tree.private:
        return None
    from integrations.services.github_app import installation_connected
    from simulate.services.agent_connect import installation_repository_id

    if not (
        tree.organization_id
        and tree.workspace_id
        and tree.installation_id
        and installation_connected(
            organization_id=tree.organization_id,
            workspace_id=tree.workspace_id,
            installation_id=tree.installation_id,
        )
    ):
        return HostedHarnessError(
            "github_installation_not_connected",
            "The source is not connected to this workspace.",
            status_code=422,
        )
    try:
        # Repository-selection webhooks invalidate this installation's repository list.
        installation_repository_id(tree.installation_id, tree.repository)
    except HostedHarnessError as exc:
        return exc
    except CACHE_ERRORS:
        return HostedHarnessError(
            "source_unreachable",
            "The installation's repository access could not be checked. Try again.",
            status_code=503,
            retryable=True,
        )
    return None


@contextmanager
def _listing_credential(tree: PinnedTree) -> Iterator[ReadCredential]:
    org_key = str(tree.organization_id) if tree.organization_id else None
    if not tree.private:
        # Match the gateway's public checkout; never lend an installation to it.
        yield ReadCredential(anonymous_public=True, organization_id=org_key)
        return
    provider = GitHubAppTokenProvider.from_settings()
    with provider.credential(tree.installation_id) as token:
        yield ReadCredential(
            token,
            tree.installation_id,
            workspace_owned=True,
            organization_id=org_key,
        )


def listed_tree_size(tree: PinnedTree) -> TreeSize | None:
    """Check the binding before cached counts too. Charge only an uncached request."""
    if tree.workspace_id is None or _access_blocker(tree):
        return None
    reader = f"private:{tree.installation_id}" if tree.private else "public"
    key = (
        f"agent-fix:git-counts:{tree.organization_id}:{tree.workspace_id}:{reader}:"
        f"{tree.repository}:{tree.commit}"
    )
    if (kept := kept_size(key)) is not None:
        return kept
    try:
        take_workspace_read(tree.workspace_id, organization_id=tree.organization_id)
        with _listing_credential(tree) as credential:
            response = github_get(
                f"/repos/{tree.repository}/git/trees/{tree.commit}?recursive=1",
                accept="application/vnd.github+json",
                credential=credential,
                purpose="agent_fix_tree_size",
            )
    except HostedHarnessError as exc:
        logger.warning("agent_fix_tree_listing_unavailable", code=exc.code)
        return None
    except CACHE_ERRORS as exc:
        # Do not bypass the workspace budget if its counter is unavailable.
        logger.warning("agent_fix_tree_listing_unavailable", error=type(exc).__name__)
        return None
    found = _listed_size(response.body) if response.status == "ok" else None
    if found is not None:
        keep_size(key, found)
    return found


def _archive_counts(body: bytes) -> TreeSize | None:
    """Read headers without extracting files; stop at the first header over a cap."""
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            return TreeSize.from_members(archive, stop_at_limit=True)
    except (tarfile.TarError, EOFError, zlib.error, OSError):
        return None


@dataclass(frozen=True)
class TreeCheck:
    tree: PinnedTree | None
    over: bool | None
    denied: HostedHarnessError | None = None

    def blocker(self, current: PinnedTree | None) -> HostedHarnessError | None:
        if current != self.tree:
            return HostedHarnessError(
                "fix_tree_source_changed",
                "The agent source changed during the tree check. Try again.",
                status_code=409,
                retryable=True,
            )
        if self.denied is not None:
            return self.denied
        if current is not None and (blocked := _access_blocker(current)):
            return blocked
        return tree_too_large() if self.over else None


def check_tree(tree: PinnedTree | None, *, read_archive: bool = True) -> TreeCheck:
    """Prefer actual checkout counts. A legacy archive without counts is scanned
    only on launch. An unknown size is not a refusal; missing access is."""
    if tree is None:
        return TreeCheck(None, None)
    if blocked := _access_blocker(tree):
        return TreeCheck(tree, None, denied=blocked)
    measured = kept_size(
        checkout_size_key(
            tree.organization_id,
            tree.workspace_id,
            tree.installation_id if tree.private else None,
            tree.repository,
            tree.commit,
        )
    )
    if measured is not None and measured.over():
        return TreeCheck(tree, True)
    archive = commit_archive_record(
        organization_id=tree.organization_id,
        workspace_id=tree.workspace_id,
        repository=tree.repository,
        commit_sha=tree.commit,
    )
    if archive is not None:
        counts = kept_size(archive_size_key(archive.object_key))
        if counts is not None and (over := counts.over()) is not None:
            return TreeCheck(tree, over)
    elif measured is not None and measured.complete:
        return TreeCheck(tree, False)
    listed = listed_tree_size(tree)
    if listed is not None and listed.over():
        return TreeCheck(tree, True)
    if read_archive and archive is not None:
        # The installation or its repository grant may have changed during the listing.
        if blocked := _access_blocker(tree):
            return TreeCheck(tree, None, denied=blocked)
        body = read_commit_archive(archive)
        counts = _archive_counts(body) if body is not None else None
        if counts is not None:
            keep_size(archive_size_key(archive.object_key), counts)
            return TreeCheck(tree, counts.over())
    return TreeCheck(tree, None)


def tree_blocker(source_run: HostedHarnessJob) -> HostedHarnessError | None:
    tree = run_tree(source_run)
    return check_tree(tree, read_archive=False).blocker(tree)


def require_tree_within_limits(source_run: HostedHarnessJob) -> None:
    tree = run_tree(source_run)
    if blocked := check_tree(tree).blocker(tree):
        raise blocked
