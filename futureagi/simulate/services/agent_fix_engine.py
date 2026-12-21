"""What the improvement engine asks the platform for during a fix: the agent's source,
new candidate versions, check runs of them, and progress reports.

Every call that changes something re-reads the fix under its row lock and refuses unless it
is running: ``close_fix_run`` takes the same lock, so nothing starts after a fix ended.
"""

import fnmatch
import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from functools import partial
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    AgentFixCandidate,
    AgentFixEvalTopUp,
    AgentFixRun,
    CallExecution,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    SimulateEvalConfig,
)
from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    CandidateVerdict,
    CheckRunRequest,
    Ending,
    EngineReport,
    FailureOwner,
    FixRequest,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    VARIATIONS_LABEL,
    answers_request,
    check_run_parallelism,
    check_run_status,
    committed_usd,
    effective_usd_per_execution,
    fix_lineage,
    graded_check_runs,
    is_baseline_label,
    is_graded_label,
    is_outside_attempt,
    resume_segment,
    runs_lacking_verdicts,
)
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_runs import cancel_check_run_workflow, close_fix_run
from simulate.services.agent_fix_tree_counts import over_tree_limits
from simulate.services.harness_evals import runnable_eval_configs
from simulate.services.harness_run_evals import queue_evals_for_finished_calls
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.hosted_harness import (
    FIX_SIBLING_CANCEL_REASON,
    HostedHarnessError,
    create_selected_harness_run,
    fail_unscheduled_run,
    request_cancellation,
    run_idempotency_key,
)
from simulate.services.hosted_harness_gateway import (
    load_source_archive,
    source_link_member,
    validate_source_links,
)
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.temporal.client import start_hosted_harness_gateway_workflow
from simulate.utils.websocket_notifications import (
    notify_epoch_update,
    schedule_epoch_update,
)
from tfc.utils.private_storage import (
    get_private_object,
    put_private_object,
    remove_private_object,
)
from tfc.utils.storage_client import get_storage_client

logger = structlog.get_logger(__name__)

_ENDING_STATES = {
    Ending.READY: AgentFixRun.State.READY,
    Ending.NO_IMPROVEMENT: AgentFixRun.State.NO_IMPROVEMENT,
    Ending.NOT_REPRODUCED: AgentFixRun.State.NOT_REPRODUCED,
    Ending.OUT_OF_BUDGET: AgentFixRun.State.OUT_OF_BUDGET,
    Ending.OUT_OF_TIME: AgentFixRun.State.OUT_OF_TIME,
    Ending.FAILED: AgentFixRun.State.FAILED,
}
MAX_PATCH_BYTES = 2 * 1024 * 1024
# The engine asks once more for a check run that failed on the platform's side, under its
# label with this suffix and the same repeat: either one is the same check.
AGAIN_SUFFIX = "-again"


def _locked_running(fix_run_id: Any) -> AgentFixRun:
    """The fix, locked for this transaction, if it is still running."""
    locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run_id)
    if locked.state != AgentFixRun.State.RUNNING:
        raise HostedHarnessError(
            "fix_run_not_running", f"the fix is {locked.state}", status_code=409
        )
    if locked.source_run_id is None:
        raise HostedHarnessError(
            "fix_source_deleted",
            "the run this epoch started from was deleted",
            status_code=409,
        )
    return locked


BASE_SOURCE = "base-source.tar.gz"
# The tree a person's own coding agent submitted, for an outside attempt.
SUBMITTED_SOURCE = "submitted-source.tar.gz"


def source_archive(fix_run: AgentFixRun) -> bytes:
    """The agent's editable files as the fix started from them: a `source/`-rooted tar.gz,
    kept for the whole fix, so every candidate is compared with the same base."""
    key = _object_key(fix_run, BASE_SOURCE)
    body = _load_if_stored(key)
    if body is None:
        source_run = fix_run.source_run
        if source_run is None:
            raise HostedHarnessError(
                "fix_source_deleted",
                "the run this epoch started from was deleted",
                status_code=409,
            )
        body = run_source_archive(source_run)
        _put(key, body, "application/gzip")
    return body


def run_source_archive(source_run: HostedHarnessJob) -> bytes:
    """The agent's editable files as the run ran them, read again from its source."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    return agent_kind(environment).source_archive(source_run)


def submitted_archive(fix_run: AgentFixRun) -> bytes | None:
    """The tree an outside attempt verifies; None for a fix the engine makes itself."""
    if not is_outside_attempt(fix_run):
        return None
    return _load_if_stored(_object_key(fix_run, SUBMITTED_SOURCE))


def _tree_too_large() -> HostedHarnessError:
    return HostedHarnessError(
        "fix_tree_too_large",
        "the candidate's tree is over the size limit",
        status_code=413,
    )


@dataclass(frozen=True)
class ArchiveTree:
    files: dict[str, bytes]
    links: dict[str, str]
    directories: set[str] = field(default_factory=set, compare=False)

    def __post_init__(self) -> None:
        if self.links:
            # A files-only upload can gain entries when the pinned links are restored.
            entries = len(self.files) + len(self.links) + len(self.directories)
            size = sum(map(len, self.files.values()))
            if over_tree_limits(len(self.files), size, entries):
                raise _tree_too_large()
            validate_source_links(self.files.keys(), self.links, self.directories)

    def with_pinned_links(self, links: dict[str, str]) -> "ArchiveTree":
        """Edits may omit symlinks, but may neither add nor change one."""
        if self.links == links:
            return self
        if not self.links.items() <= links.items():
            raise HostedHarnessError(
                "fix_tree_invalid", "the candidate adds or changes a symlink"
            )
        return ArchiveTree(self.files, links, self.directories)


def store_outside_trees(
    organization_id: Any, fix_run_id: Any, *, base: bytes, submitted: ArchiveTree
) -> None:
    """Keep an outside attempt's base and submitted tree before its fix exists, so its
    engine reads the base the submission was checked on."""
    _put(
        fix_object_key(organization_id, fix_run_id, BASE_SOURCE),
        base,
        "application/gzip",
    )
    _put(
        fix_object_key(organization_id, fix_run_id, SUBMITTED_SOURCE),
        pack_tree(submitted.files, submitted.links),
        "application/gzip",
    )


def delete_outside_trees(organization_id: Any, fix_run_id: Any) -> None:
    """Best-effort cleanup of staged outside-attempt trees after a refused submission."""
    for name in (BASE_SOURCE, SUBMITTED_SOURCE):
        _remove(fix_object_key(organization_id, fix_run_id, name))


def pack_tree(files: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    """Files by their path from the agent's root, as a `source/`-rooted tar.gz."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, data in sorted(files.items()):
            member = tarfile.TarInfo(f"source/{path}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        for path, target in sorted((links or {}).items()):
            archive.addfile(source_link_member(path, target))
    return out.getvalue()


def candidate_patch(
    base: dict[str, bytes],
    files: dict[str, bytes],
    locked_paths: list[str],
    *,
    subfolder: str | None = None,
) -> bytes:
    """The files' change on the base as a git patch, refusing a change git cannot write,
    a change to CI/automation configuration or paths outside a declared agent subfolder,
    a change to a locked path, and a patch over the size limit."""
    refuse_unwritable(base, files)
    changed = [
        path for path in base.keys() | files.keys() if base.get(path) != files.get(path)
    ]
    refuse_disallowed_paths(changed, subfolder=subfolder)
    _refuse_locked_changes(locked_paths, base, files)
    patch = _patch(base, files)
    if len(patch) > MAX_PATCH_BYTES:
        raise HostedHarnessError(
            "fix_patch_too_large",
            "the candidate's patch is too large",
            status_code=413,
        )
    return patch


class ChangedFile(NamedTuple):
    path: str
    added: int
    removed: int


def patch_files(patch: bytes) -> list[ChangedFile]:
    """Each file a git patch changes, in its order, with its added and removed lines, as
    git itself counts them: a path reads as written, never quoted, and a line is a line
    whatever characters it holds. A binary file counts no lines."""
    if not patch.strip():
        return []
    with tempfile.TemporaryDirectory(prefix="agent-fix-numstat-") as cwd:
        counted = subprocess.run(
            ["git", "-c", "core.quotePath=false", "apply", "--numstat", "-z"],
            cwd=cwd,
            input=patch,
            env=dict(os.environ),
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    fields = counted.split(b"\0")
    files, at = [], 0
    while at < len(fields):
        entry = fields[at]
        at += 1
        if not entry:
            continue
        added, removed, path = entry.split(b"\t", 2)
        if not path:
            # A rename names its old path, then its new one.
            path, at = fields[at + 1], at + 2
        files.append(
            ChangedFile(
                path.decode("utf-8", "replace"),
                int(added) if added.isdigit() else 0,
                int(removed) if removed.isdigit() else 0,
            )
        )
    return files


def counted_files(fix_run: AgentFixRun, patch: bytes) -> list[ChangedFile] | None:
    """The patch's files; None, said in the log, when git could not count them. What
    reads them then has no change line, and nothing else stops."""
    try:
        return patch_files(patch)
    except (subprocess.SubprocessError, ValueError) as exc:
        logger.warning(
            "agent_fix_patch_not_counted",
            fix_run=str(fix_run.id),
            error=type(exc).__name__,
        )
        return None


def _patch_key(fix_run: AgentFixRun, attempt: int, patch: bytes) -> str:
    digest = hashlib.sha256(patch).hexdigest()
    return _object_key(fix_run, f"candidate-{attempt}-{digest}.patch")


def store_candidate_patch(fix_run: AgentFixRun, attempt: int, patch: bytes) -> str:
    """Persist a digest-bound candidate patch and return its object key."""
    key = _patch_key(fix_run, attempt, patch)
    _put(key, patch, "text/x-diff")
    return key


def _has_legacy_key(candidate: AgentFixCandidate) -> bool:
    return candidate.patch_object_key == _object_key(
        candidate.fix_run, f"candidate-{candidate.attempt}.patch"
    )


def _checked_tree(candidate: AgentFixCandidate) -> ArchiveTree:
    org = candidate.fix_run.organization_id
    source = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=candidate.agent_version_id,
            organization_id=org,
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        )
        .values_list("source", flat=True)
        .first()
    )
    try:
        return archive_tree(
            load_source_archive(org, (source or {}).get("archive_artifact_id"))
        )
    except HostedHarnessError as exc:
        raise HostedHarnessError(
            "fix_patch_unverified",
            "The candidate's checked source archive is missing or unreadable.",
            status_code=409,
        ) from exc


def verified_candidate_patch(candidate: AgentFixCandidate) -> bytes:
    """Read a digest-bound patch, or rebuild an old one from the two pinned trees."""
    key = candidate.patch_object_key
    if _has_legacy_key(candidate):
        files = _checked_tree(candidate).files
        # Do not reacquire a missing base from a repository that may have moved.
        base = _load_if_stored(_object_key(candidate.fix_run, BASE_SOURCE))
        if base is None:
            raise HostedHarnessError(
                "fix_patch_unverified",
                "The fix's base source archive is missing.",
                status_code=409,
            )
        return _patch(archive_files(base), files)
    body = _load_if_stored(key)
    if body is None or _patch_key(candidate.fix_run, candidate.attempt, body) != key:
        raise HostedHarnessError(
            "fix_patch_unverified",
            "The stored patch cannot be verified against this candidate. Start a new epoch.",
            status_code=409,
        )
    return body


def add_candidate(
    fix_run: AgentFixRun, *, attempt: int, summary: str, tree: bytes
) -> tuple[AgentFixCandidate, str]:
    """Store one candidate as a new agent version that is never made the default, check it,
    and return it with its check status. Only a replay of the checked tree may reuse the
    same attempt; check again if its check never finished."""
    kind = agent_kind(fix_run.environment)
    # Before the same attempt's candidate is returned: a relaunched verify run sends the
    # submitted tree again as attempt 1, and gets the candidate it made.
    upload = _candidate_upload(fix_run, attempt, tree)
    base = archive_tree(source_archive(fix_run))
    proposed = upload.with_pinned_links(base.links)
    patch = candidate_patch(
        base.files,
        proposed.files,
        fix_run.request.get("locked_paths") or [],
        subfolder=_declared_agent_subfolder(fix_run),
    )
    patch_key = _patch_key(fix_run, attempt, patch)
    created = False
    candidate = fix_run.candidates.filter(attempt=attempt).first()
    if candidate is None:
        # Prepare outside the lock. A losing upload cannot overwrite different bytes.
        prepared = kind.prepare_candidate(
            fix_run, proposed.files, attempt, links=proposed.links
        )
        _put(patch_key, patch, "text/x-diff")
        counted = counted_files(fix_run, patch)
        with transaction.atomic():
            locked = _locked_running(fix_run.id)
            candidate = locked.candidates.filter(attempt=attempt).first()
            if candidate is None:
                version = kind.candidate_version(locked, prepared, attempt)
                candidate = AgentFixCandidate.no_workspace_objects.create(
                    fix_run=locked,
                    attempt=attempt,
                    agent_version=version,
                    patch_object_key=patch_key,
                    changed_files=None
                    if counted is None
                    else [list(one) for one in counted],
                    summary=summary[:4000],
                )
                created = True
                logger.info(
                    "agent_fix_candidate_added",
                    fix_run=str(fix_run.id),
                    attempt=attempt,
                    agent_version=str(candidate.agent_version_id),
                )
                schedule_epoch_update(locked, event="stage_changed")
    if candidate.patch_object_key == patch_key:
        # The digest covers regular files only. Older archives omitted pinned links.
        matches = (
            created
            or not proposed.links
            or _checked_tree(candidate).links == proposed.links
        )
    else:
        matches = _has_legacy_key(candidate) and _checked_tree(candidate) == proposed
    if not matches:
        raise HostedHarnessError(
            "fix_candidate_conflict",
            "This attempt already has a candidate with a different or unverified patch.",
            status_code=409,
        )
    return candidate, kind.check(candidate.agent_version)


def refuse_unwritable(base: dict[str, bytes], files: dict[str, bytes]) -> None:
    """Refuse a change to a path git refuses to write: a name that is not UTF-8, or one
    with a .git part in any case."""
    changed = base.keys() | files.keys()
    invalid = sorted(
        path.encode("utf-8", "backslashreplace").decode()
        for path in changed
        if base.get(path) != files.get(path)
        and (
            not _is_utf8(path)
            or any(part.lower() == ".git" for part in path.split("/"))
        )
    )
    if invalid:
        raise HostedHarnessError(
            "fix_tree_invalid",
            f"the tree changes paths git cannot write: {', '.join(invalid[:10])}",
            status_code=400,
        )


def _is_utf8(path: str) -> bool:
    # tarfile decodes a name that is not UTF-8 with surrogate escapes.
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


DISALLOWED_AUTOMATION_DIRS = frozenset({".github", ".circleci", ".buildkite"})
DISALLOWED_AUTOMATION_FILES = frozenset(
    {
        ".gitlab-ci.yml",
        "jenkinsfile",
        ".azure-pipelines.yml",
        "azure-pipelines.yml",
        ".travis.yml",
    }
)


def _normalize_tree_path(path: str) -> str | None:
    """Normalize a repository-relative path, returning None for non-UTF-8,
    absolute, empty, or parent-traversing paths."""
    if not _is_utf8(path):
        return None
    normalized = path.replace("\\", "/")
    if normalized.startswith("/"):
        return None
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def _normalize_subfolder(subfolder: str | None) -> str | None:
    if not isinstance(subfolder, str):
        return None
    cleaned = subfolder.strip()
    if not cleaned or cleaned in (".", "/"):
        return None
    return _normalize_tree_path(cleaned)


def _is_disallowed_automation_path(path: str) -> bool:
    normalized = _normalize_tree_path(path)
    if normalized is None:
        return True
    parts = [part.lower() for part in normalized.split("/")]
    if any(part in DISALLOWED_AUTOMATION_DIRS for part in parts):
        return True
    return parts[-1] in DISALLOWED_AUTOMATION_FILES


def _declared_agent_subfolder(fix_run: Any) -> str | None:
    """Return the normalized agent source subfolder if declared on the fix run
    or its base agent runtime source metadata, else None."""
    if fix_run is None:
        return None
    request = getattr(fix_run, "request", None)
    if isinstance(request, dict):
        for key in ("source_subfolder", "subfolder", "subdir"):
            sub = _normalize_subfolder(request.get(key))
            if sub is not None:
                return sub
    base_version = getattr(fix_run, "base_agent_version", None)
    runtime = getattr(base_version, "harness_runtime", None) if base_version else None
    source = getattr(runtime, "source", None) if runtime else None
    if isinstance(source, dict):
        for key in ("subfolder", "subdir", "source_subfolder", "directory"):
            sub = _normalize_subfolder(source.get(key))
            if sub is not None:
                return sub
    return None


def refuse_disallowed_paths(paths: Any, *, subfolder: str | None = None) -> None:
    """Refuse changed paths targeting CI/automation configuration files,
    parent-traversing paths, or paths outside a declared agent subfolder."""
    path_list = list(paths)
    disallowed = sorted(
        path.encode("utf-8", "backslashreplace").decode()
        for path in path_list
        if _is_disallowed_automation_path(path)
    )
    if disallowed:
        raise HostedHarnessError(
            "fix_automation_path_changed",
            f"the candidate changes disallowed configuration paths: {', '.join(disallowed[:10])}",
            status_code=422,
        )
    norm_sub = _normalize_subfolder(subfolder)
    if norm_sub is not None:
        outside = sorted(
            path
            for path in path_list
            if (norm := _normalize_tree_path(path)) is None
            or (norm != norm_sub and not norm.startswith(f"{norm_sub}/"))
        )
        if outside:
            raise HostedHarnessError(
                "fix_outside_agent_subfolder",
                f"the candidate changes paths outside the agent subfolder ({norm_sub}): {', '.join(outside[:10])}",
                status_code=422,
            )


def _candidate_upload(fix_run: AgentFixRun, attempt: int, tree: bytes) -> ArchiveTree:
    """In an outside attempt, refuse any candidate but the submitted tree as attempt 1. An
    engine template from before verify mode proposes its own, and stops here."""
    if not is_outside_attempt(fix_run):
        return archive_tree(tree)
    if attempt != 1:
        raise HostedHarnessError(
            "fix_outside_attempt_invalid",
            "this epoch verifies the submitted tree as its first attempt only",
            status_code=422,
        )
    submitted = submitted_archive(fix_run)
    if submitted is not None:
        expected = archive_tree(submitted)
        upload = archive_tree(tree)
        if upload.files == expected.files:
            # Older submissions stored only files. The pinned base still decides.
            if expected.links:
                return upload.with_pinned_links(expected.links)
            return upload
    raise HostedHarnessError(
        "fix_outside_tree_mismatch",
        "this epoch verifies the submitted tree only",
        status_code=422,
    )


def _refuse_locked_changes(
    locked: list[str], base: dict[str, bytes], files: dict[str, bytes]
) -> None:
    """Refuse a candidate whose files differ from the base on any locked path."""
    hits = sorted(
        path
        for path in set(base) | set(files)
        if any(fnmatch.fnmatch(path, rule) for rule in locked)
        and base.get(path) != files.get(path)
    )
    if hits:
        raise HostedHarnessError(
            "fix_locked_path_changed",
            f"the candidate changes locked files: {', '.join(hits)}",
            status_code=422,
        )


def _patch(base: dict[str, bytes], files: dict[str, bytes]) -> bytes:
    """The files' change on the base as a git patch. The changed files go in as blobs of a
    scratch repository: no path of the tree is written to disk, and none of the agent's
    attribute or ignore files changes what is compared."""
    if shutil.which("git") is None:
        # The default backend image ships without git; answer like the GitHub
        # checkout does instead of failing with a server error.
        raise HostedHarnessError(
            "git_unavailable",
            "git is not installed in this backend image; rebuild it with "
            "--build-arg WITH_GIT=true to submit fix candidates",
            status_code=501,
            retryable=False,
        )
    changed = sorted(
        path for path in base.keys() | files.keys() if base.get(path) != files.get(path)
    )
    # New files have no checkout mode to preserve. Match the checked archive's
    # shebang rule for them, without introducing mode changes on existing paths.
    new_executables = {
        p for p in files.keys() - base.keys() if files[p].startswith(b"#!")
    }
    with tempfile.TemporaryDirectory(prefix="agent-fix-patch-") as repo:
        _git(repo, "init", "-q", "--bare")
        trees = [
            _git_tree(
                repo,
                name,
                {path: side[path] for path in changed if path in side},
                new_executables,
            )
            for name, side in (("base", base), ("candidate", files))
        ]
        return _git(repo, "diff-tree", "-p", "--binary", *trees)


def _git_tree(
    repo: str, name: str, files: dict[str, bytes], new_executables: set[str]
) -> str:
    index = {"GIT_INDEX_FILE": f"{repo}/{name}.index"}
    entries = b""
    for path, data in files.items():
        blob = _git(repo, "hash-object", "-w", "--no-filters", "--stdin", stdin=data)
        mode = b"100755" if path in new_executables else b"100644"
        entries += b"%s %s\t%s\0" % (mode, blob.strip(), path.encode())
    _git(repo, "update-index", "-z", "--add", "--index-info", stdin=entries, env=index)
    return _git(repo, "write-tree", env=index).decode().strip()


def _git(
    repo: str, *args: str, stdin: bytes = b"", env: dict[str, str] | None = None
) -> bytes:
    return subprocess.run(
        ["git", f"--git-dir={repo}", *args],
        input=stdin,
        env={**os.environ, **(env or {})},
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout


def archive_files(body: bytes) -> dict[str, bytes]:
    """Only the regular files an edit or patch can change."""
    return archive_tree(body).files


def archive_tree(body: bytes) -> ArchiveTree:
    """Read regular files and link headers separately, never following a link.

    The headers are read one at a time, and reading stops at the first over the limit: a
    small gzip of a huge number of entries, files, folders or links, is never expanded.
    A launch checks the agent's repository against the same limits (agent_fix_tree)."""
    links: dict[str, str] = {}
    directories: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            members: list[tuple[str, tarfile.TarInfo]] = []
            entries = size = 0
            for member in archive:
                entries += 1
                name = member.name.removeprefix("./")
                path = name.removeprefix("source/")
                if member.isfile():
                    size += member.size
                    members.append((path, member))
                elif member.issym():
                    target = member.linkname
                    if (
                        path in links
                        or member.size
                        or not _is_utf8(path)
                        or not _is_utf8(target)
                    ):
                        raise HostedHarnessError("fix_tree_invalid", "invalid symlink")
                    if len(path.encode()) >= 4096 or len(target.encode()) >= 4096:
                        raise _tree_too_large()
                    links[path] = target
                elif member.islnk():
                    raise HostedHarnessError("fix_tree_invalid", "invalid hard link")
                elif member.isdir() and name not in ("", ".", "source"):
                    directories.add(path)
                if over_tree_limits(len(members), size, entries):
                    raise _tree_too_large()
            files = {}
            for path, member in members:
                extracted = archive.extractfile(member)
                if extracted is not None:
                    files[path] = extracted.read()
    # A truncated or corrupt gzip raises past TarError.
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        raise HostedHarnessError(
            "fix_tree_invalid", "the candidate's tree is not a tar.gz", status_code=400
        ) from exc
    if invalid := sorted(
        path
        for path in (*files, *links)
        if any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise HostedHarnessError(
            "fix_tree_invalid",
            f"the tree has invalid paths: {', '.join(invalid[:10])}",
            status_code=400,
        )
    if not files:
        raise HostedHarnessError(
            "fix_tree_empty", "the candidate's tree has no files", status_code=400
        )
    return ArchiveTree(files, links, directories)


_PACKED_LABEL_TRIALS = re.compile(r"-r\d+x(\d+)(?:-again)?$")
_VERIFY_CHECK_LABEL = re.compile(
    r"^(?:c\d+-(?:finalist|confirm|verify)|verify)(?:-r\d+(?:x\d+)?)?(?:-again)?$",
    re.IGNORECASE,
)
_PASS_RATE_TOLERANCE = 0.05


def _held_back_label_allowed(label: str) -> bool:
    """Whether ``label`` is allowed to run held-back scenarios on a candidate."""
    return is_graded_label(label) or bool(_VERIFY_CHECK_LABEL.match(label.strip()))


def _enforce_held_back_check_run_gate(
    fix_run: AgentFixRun, request: CheckRunRequest
) -> None:
    """Restrict held-back scenario keys on candidate runs to finalist/verify labels."""
    fix_req = FixRequest.model_validate(fix_run.request)
    held_back = set(fix_req.held_back_scenario_keys)
    if not held_back:
        return
    if str(request.agent_version_id) == str(fix_run.base_agent_version_id):
        return
    requested_held = held_back.intersection(request.scenario_keys)
    if not requested_held:
        return
    if not _held_back_label_allowed(request.label):
        raise HostedHarnessError(
            "fix_held_back_search_refused",
            "held-back scenarios may only run under a finalist or verify check label",
            status_code=422,
        )


def _check_run_pass_rate(
    runs: list[HostedHarnessJob],
    fix_run: AgentFixRun,
    scenario_keys: list[str],
) -> tuple[float | None, dict[str, tuple[int, int]]]:
    """Compute scenario pass rate and per-scenario ``(passed, judged)`` counts."""
    wanted = set(scenario_keys)
    counts: dict[str, list[int]] = {}
    for run in runs:
        if run.state != HostedHarnessJob.State.COMPLETED:
            continue
        status = check_run_status(run, reader=fix_run)
        for rec in status.records:
            if rec.scenario_key not in wanted or rec.status != "ok":
                continue
            bucket = counts.setdefault(rec.scenario_key, [0, 0])
            bucket[1] += 1
            if rec.sub_goals and all(rec.sub_goals.values()):
                bucket[0] += 1
    per_scenario = {key: (pair[0], pair[1]) for key, pair in counts.items()}
    if not per_scenario:
        return None, per_scenario
    passed = sum(1 for ok, total in per_scenario.values() if ok * 2 > total)
    return passed / len(per_scenario), per_scenario


def _confirm_winner_verdict(
    fix_run: AgentFixRun,
    winner_id: UUID,
    report: EngineReport,
) -> None:
    """Confirm a winner's held-back and must-pass results against check runs."""
    fix_req = FixRequest.model_validate(fix_run.request)
    held_keys = list(fix_req.held_back_scenario_keys)
    protected_keys = list(fix_req.protected_scenario_keys)
    if not held_keys and not protected_keys:
        return
    winner = AgentFixCandidate.no_workspace_objects.filter(
        fix_run=fix_run, id=winner_id
    ).first()
    if winner is None:
        return
    winner_update = next(
        (one for one in report.candidates if one.candidate_id == winner_id),
        None,
    )
    verdict: CandidateVerdict | None = (
        winner_update.verdict
        if winner_update is not None and winner_update.verdict is not None
        else (
            CandidateVerdict.model_validate(winner.verdict)
            if isinstance(winner.verdict, Mapping)
            else None
        )
    )
    if verdict is None and report.ending != Ending.READY:
        return
    base_runs, final_runs = graded_check_runs(fix_run, winner)
    completed_final = [
        run for run in final_runs if run.state == HostedHarnessJob.State.COMPLETED
    ]
    if held_keys:
        if not completed_final:
            raise HostedHarnessError(
                "fix_winner_unconfirmed",
                "a winner requires a completed finalist check run for held-back cases",
                status_code=422,
            )
        cand_held_rate, cand_held = _check_run_pass_rate(
            completed_final, fix_run, held_keys
        )
        if cand_held_rate is None or not set(held_keys).issubset(cand_held):
            raise HostedHarnessError(
                "fix_winner_unconfirmed",
                "the winner's finalist check runs did not judge all held-back cases",
                status_code=422,
            )
        if verdict is not None and verdict.held_back_pass_rate is not None:
            reported_cand_held = verdict.held_back_pass_rate[1]
            if abs(reported_cand_held - cand_held_rate) > _PASS_RATE_TOLERANCE:
                raise HostedHarnessError(
                    "fix_verdict_mismatch",
                    "reported held-back pass rate does not match platform check runs",
                    status_code=422,
                )
    if protected_keys and completed_final:
        _, cand_protected = _check_run_pass_rate(
            completed_final, fix_run, protected_keys
        )
        _, base_protected = _check_run_pass_rate(base_runs, fix_run, protected_keys)
        if cand_protected:
            unreported_regressions = [
                key
                for key in protected_keys
                if key in cand_protected
                and cand_protected[key][0] * 2 <= cand_protected[key][1]
                and (
                    key not in base_protected
                    or base_protected[key][0] * 2 > base_protected[key][1]
                )
            ]
            if (
                verdict is not None
                and verdict.accepted
                and unreported_regressions
                and not verdict.must_pass_regressions
                and not verdict.must_pass_within_noise
            ):
                raise HostedHarnessError(
                    "fix_verdict_mismatch",
                    "reported must-pass verdict disagrees with platform check runs",
                    status_code=422,
                )


def start_check_run(fix_run: AgentFixRun, request: CheckRunRequest) -> HostedHarnessJob:
    """Run some of the environment's scenarios on the base version or a candidate, the
    same way the failed run ran. The same label returns the same run, so an engine that
    resumes does not pay twice."""
    version_id = str(request.agent_version_id)
    allowed = {str(fix_run.base_agent_version_id)} | {
        str(one)
        for one in fix_run.candidates.values_list("agent_version_id", flat=True)
    }
    if version_id not in allowed:
        raise HostedHarnessError(
            "fix_version_unknown",
            "check runs may use the base version or this fix's candidates",
            status_code=422,
        )
    _enforce_held_back_check_run_gate(fix_run, request)
    packed_match = _PACKED_LABEL_TRIALS.search(request.label)
    if packed_match is not None:
        label_trials = int(packed_match.group(1))
        if label_trials < 2 or label_trials != request.trials:
            raise HostedHarnessError(
                "fix_label_trials_mismatch",
                f"packed label {request.label!r} requires trials={label_trials} (>= 2), "
                f"got trials={request.trials}",
                status_code=422,
            )
    environment = fix_run.environment
    kind = agent_kind(environment)
    is_variations = request.label == VARIATIONS_LABEL
    options = kind.run_options(fix_run, version_id)
    parallelism = (
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM
        if is_variations
        else check_run_parallelism(fix_run)
    )
    finished = _finished_earlier(
        fix_run,
        request,
        options,
        None if is_variations else parallelism,
    )
    canceled_q = Q(
        state__in=(
            HostedHarnessJob.State.CANCELED,
            HostedHarnessJob.State.CLEANING_UP,
        )
    ) | Q(cancel_requested_at__isnull=False)
    canceled_count = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run, fix_label=request.label, deleted=False
        )
        .filter(canceled_q)
        .count()
    )
    idempotency_key = (
        f"fix:{fix_run.id}:{request.label}:r{canceled_count}"
        if canceled_count > 0
        else f"fix:{fix_run.id}:{request.label}"
    )
    replay = (
        finished is not None
        or HostedHarnessJob.no_workspace_objects.filter(
            environment=environment,
            idempotency_key=run_idempotency_key(environment, idempotency_key),
        )
        .exclude(canceled_q)
        .exists()
    )
    executions = len(request.scenario_keys) * request.trials
    if not replay:
        # Before the usage check, which counts against the organization's quota.
        _require_budget(fix_run, executions)
        require_harness_call_usage(environment)
    with transaction.atomic():
        locked = _locked_running(fix_run.id)
        if not is_variations:
            locked_parallelism = check_run_parallelism(locked)
            if locked_parallelism != parallelism:
                parallelism = locked_parallelism
                finished = _finished_earlier(locked, request, options, parallelism)
        if finished is not None:
            if not is_variations:
                _latch_parallelism(locked, parallelism)
                fix_run.engine_notes = locked.engine_notes
            # Read under the fix's lock: the same request, sent twice at once, adopts once.
            adopted_by, graded_at = (
                HostedHarnessJob.no_workspace_objects.filter(id=finished.id)
                .values_list("graded_for_id", "graded_at")
                .get()
            )
            # A run a winner already graded keeps its grading, and its bill, with that
            # fix: this one reads the grading through its lineage (graded_check_runs).
            if (
                is_graded_label(request.label)
                and adopted_by != locked.id
                and graded_at is None
            ):
                # Reusing a finished baseline costs no simulation; if this retry wins,
                # _grade_winner caps its evals to what remains of this fix's budget.
                HostedHarnessJob.no_workspace_objects.filter(id=finished.id).update(
                    graded_for=locked
                )
                finished.graded_for = locked
            return finished
        if not HostedHarnessJob.no_workspace_objects.filter(
            environment=environment,
            idempotency_key=run_idempotency_key(environment, idempotency_key),
        ).exists():
            _require_budget(locked, executions)
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=request.scenario_keys,
            trials=request.trials,
            idempotency_key=idempotency_key,
            fix_run=locked,
            seed=_repeat_seed(locked, request.repeat),
            parallelism=parallelism,
            apply_policy=False,
            **kind.run_options(locked, version_id),
        )
        if created:
            # The engine's name for the run: the read says which candidate and check it served.
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                fix_label=request.label
            )
            run.fix_label = request.label
            transaction.on_commit(lambda: dispatch_run(run))
    return run


def cancel_check_run(
    fix_run: AgentFixRun,
    run_id: UUID | str,
    *,
    reason: str = "",
) -> HostedHarnessJob:
    """Cancel an active non-baseline check run owned by ``fix_run``.

    Idempotent when the check run is already terminal. Refuses baseline check runs
    and check runs outside ``fix_run``'s own organization/workspace/environment.
    """
    raw_reason = (reason or "").strip() or "sibling_failed"
    try:
        run_uuid = run_id if isinstance(run_id, UUID) else UUID(str(run_id))
    except ValueError as exc:
        raise HostedHarnessError("not_found", "Not found", status_code=404) from exc
    current_fix = AgentFixRun.no_workspace_objects.get(id=fix_run.id)
    if current_fix.state != AgentFixRun.State.RUNNING:
        raise HostedHarnessError(
            "fix_run_not_running",
            f"the fix is {current_fix.state}",
            status_code=409,
        )
    with transaction.atomic():
        # Lock only HostedHarnessJob (never AgentFixRun FOR UPDATE + HostedHarnessJob
        # FOR UPDATE together) to avoid Postgres FK FOR KEY SHARE deadlocks against
        # concurrent HostedHarnessJob updates (e.g. register_attempt / poll).
        run_qs = HostedHarnessJob.no_workspace_objects.select_for_update(
            of=("self",)
        ).filter(
            id=run_uuid,
            fix_run_id=current_fix.id,
            organization_id=current_fix.organization_id,
            environment_id=current_fix.environment_id,
            deleted=False,
        )
        if current_fix.workspace_id is None:
            run_qs = run_qs.filter(workspace_id__isnull=True)
        else:
            run_qs = run_qs.filter(workspace_id=current_fix.workspace_id)
        run = run_qs.first()
        if run is None:
            raise HostedHarnessError("not_found", "Not found", status_code=404)
        if (
            run.agent_version_id == current_fix.base_agent_version_id
            or is_baseline_label(run.fix_label or "")
        ):
            raise HostedHarnessError(
                "fix_baseline_cancel_refused",
                "baseline check runs cannot be canceled by the engine",
                status_code=409,
            )
        if run.state in FINISHED_RUN_STATES:
            return run
        updated = (
            run
            if run.state == HostedHarnessJob.State.CLEANING_UP
            else request_cancellation(run, FIX_SIBLING_CANCEL_REASON)
        )
        transaction.on_commit(
            partial(cancel_check_run_workflow, updated.id),
            robust=True,
        )
    logger.info(
        "agent_fix_check_run_cancel_requested",
        fix_run=str(current_fix.id),
        run=str(updated.id),
        label=updated.fix_label,
        state=updated.state,
        reason=raw_reason,
    )
    return updated


def _latch_parallelism(locked: AgentFixRun, parallelism: int) -> None:
    """Pin a fix's reused baseline parallelism on its own row so a mid-run snapshot
    upgrade cannot split later repeats or candidates onto a higher parallelism."""
    notes = (
        dict(locked.engine_notes) if isinstance(locked.engine_notes, Mapping) else {}
    )
    if notes.get("check_run_parallelism") == parallelism:
        return
    notes["check_run_parallelism"] = parallelism
    locked.engine_notes = notes
    locked.save(update_fields=["engine_notes", "updated_at"])


def _repeat_seed(fix_run: AgentFixRun, repeat: int) -> int:
    """One seed for a repeat, in both arms: the arms stay paired and the repeats differ. A
    retry keeps the seeds of the fix it retries, so it pairs with what it reuses."""
    digest = hashlib.sha256(f"{fix_lineage(fix_run)[-1]}:{repeat}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def _finished_earlier(
    fix_run: AgentFixRun,
    request: CheckRunRequest,
    options: dict[str, Any],
    parallelism: int | None,
) -> HostedHarnessJob | None:
    """The same check, finished by a failed fix this one retries: the user paid for it
    once, so it is read again instead of run again. Same label (or the label the engine asked
    again under), versions, scenarios, trials, parallelism, and usable trial results; a run
    that failed, was canceled, or ended with too many errored trials is run again."""
    earlier = fix_lineage(fix_run)[1:]
    picks = options.get("picks")
    if not earlier or picks is None:
        return None
    wanted = tuple(
        str(one)
        for one in (
            picks.agent_version_id,
            picks.environment_version_id,
            picks.suite_version_id,
        )
    )
    for run in HostedHarnessJob.no_workspace_objects.filter(
        fix_run_id__in=earlier,
        fix_label__in=(request.label, f"{request.label}{AGAIN_SUFFIX}"),
        state=HostedHarnessJob.State.COMPLETED,
        deleted=False,
    ).order_by("-created_at"):
        pins = (run.agent_version_id, run.environment_version_id, run.suite_version_id)
        if tuple(str(one) for one in pins) == wanted and answers_request(
            run,
            scenario_keys=request.scenario_keys,
            trials=request.trials,
            parallelism=parallelism,
        ):
            return run
    return None


def dispatch_run(run: HostedHarnessJob) -> None:
    """Start the check run's workflow; if it cannot start, the run fails at once instead of
    waiting queued for a workflow that will never come."""

    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            public_base_url(),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except HostedHarnessError as exc:
        fail_unscheduled_run(run, exc.message, code=exc.code)
    except Exception:
        logger.exception("agent_fix_check_run_dispatch_failed", run=str(run.id))
        fail_unscheduled_run(run, "the check run could not be scheduled")


def _require_budget(fix_run: AgentFixRun, executions: int) -> None:
    budget = Decimal(str(fix_run.request["budget_usd"]))
    worst = effective_usd_per_execution(fix_run)
    needed = committed_usd(fix_run, per_execution_usd=worst) + executions * worst
    if needed > budget:
        raise HostedHarnessError(
            "fix_budget_exhausted",
            f"this check would bring the fix to ${needed:.2f} of its ${budget:.2f} budget",
            status_code=402,
        )


def _grade_winner(fix_run: AgentFixRun, winner_id: Any) -> None:
    """Queue the platform's evals of the baseline and the winner's final check, the runs its
    warnings compare. A fix's check runs are graded only now, so a fix with no winner pays
    for none. Called inside the report's transaction: the jobs start once it commits."""
    configs = list(
        runnable_eval_configs(fix_run.environment.run_test_id).order_by(
            "created_at", "id"
        )
    )
    if configs:
        winner = AgentFixCandidate.no_workspace_objects.get(
            fix_run=fix_run, id=winner_id
        )
        base, final = graded_check_runs(fix_run, winner)
        # A baseline an earlier winner claimed stays that winner's, in its read and in the
        # bill of its own grading. It is queued and priced again only where a finished call
        # lacks a verdict of a current eval: a grading that failed or never reached it, or
        # an eval added since. The queue skips every sealed verdict, so that top-up grades
        # only what is missing, and this fix pays for it (AgentFixEvalTopUp).
        claimed = [
            run for run in base if fix_run.id not in (run.fix_run_id, run.graded_for_id)
        ]
        lacking = runs_lacking_verdicts(claimed, [str(one.id) for one in configs])
        runs = [
            run
            for run in (*base, *final)
            if fix_run.id in (run.fix_run_id, run.graded_for_id) or run.id in lacking
        ]
        configs = _evals_within_budget(fix_run, configs, runs)
    else:
        runs, lacking = [], set()
    # Persist the exact count of queued evals (including 0) inside the report transaction so
    # committed_usd holds only what was actually queued — even if a run is still in CSAT
    # EVALUATING or another eval is added to the environment mid-grading.
    fix_run.engine_notes = {
        **(fix_run.engine_notes or {}),
        "grading_eval_count": len(configs),
    }
    fix_run.save(update_fields=["engine_notes", "updated_at"])
    if not configs:
        return
    for run in runs:
        execution = run.test_execution
        if execution is None:
            continue
        # Every config in one pass: queueing one reopens a call's eval side, so a
        # call per config would leave all but the first config ungraded.
        try:
            # A fix's own check runs, regraded by a machine loop: never a
            # person's history, and this queue never replaces an answer.
            counts = queue_evals_for_finished_calls(
                execution,
                configs,
                keep_replaced=False,
                bill_to=fix_run.id if run.id in lacking else None,
            )
        except ValueError:
            # A cancelled run is never graded; its evals read as not finished.
            logger.warning(
                "agent_fix_grading_not_queued",
                fix_run=str(fix_run.id),
                run=str(run.id),
                exc_info=True,
            )
            continue
        if run.id in lacking and any(one["queued"] for one in counts.values()):
            AgentFixEvalTopUp.no_workspace_objects.get_or_create(
                fix_run=fix_run, run=run
            )
        # A run with nothing queued, and none graded before, is left for the next
        # winner. The dispatch runs once the report commits, so the claim comes after it.
        if any(one["queued"] or one["skipped_existing"] for one in counts.values()):
            transaction.on_commit(
                _graded_once_dispatched(
                    run.id,
                    [str(one.id) for one in configs],
                    fix_run_id=fix_run.id,
                ),
                robust=True,
            )


def _graded_once_dispatched(
    run_id: Any, config_ids: list[str], *, fix_run_id: Any = None
) -> Callable[[], None]:
    def mark() -> None:
        """Claim the run once its grading reached a call: the winner's Epoch then pays
        for its evals and keeps its read. Whether a finished call still lacks a verdict
        is read from the calls (runs_lacking_verdicts), so a later winner tops up what
        this grading did not finish."""
        run = HostedHarnessJob.no_workspace_objects.filter(id=run_id).first()
        if run is None:
            return
        calls = CallExecution.objects.filter(test_execution_id=run.test_execution_id)
        if not calls.filter(eval_outputs__has_any_keys=config_ids).exists():
            return
        HostedHarnessJob.no_workspace_objects.filter(id=run_id).update(
            graded_at=timezone.now()
        )
        target_id = fix_run_id or run.graded_for_id or run.fix_run_id
        if target_id is None:
            return
        target = AgentFixRun.no_workspace_objects.filter(id=target_id).first()
        if target is None:
            return
        notify_epoch_update(
            fix_run_id=target.id,
            organization_id=target.organization_id,
            environment_id=target.environment_id,
            workspace_id=target.workspace_id,
            event="eval_grading_updated",
            state=str(target.state),
            stage=str(target.stage or ""),
            step=str(target.step or ""),
        )

    return mark


def _evals_within_budget(
    fix_run: AgentFixRun,
    configs: list[SimulateEvalConfig],
    runs: list[HostedHarnessJob],
) -> list[SimulateEvalConfig]:
    """The evals a winner's grading may queue on ``runs`` within the fix's limit: the
    oldest first, as many as fit at their worst case on every execution graded. Evals are
    not held while a fix has no winner, so grading runs only the configs that fit within
    what remains of the budget."""
    executions = sum(run.scenario_count for run in runs if run.test_execution_id)
    per_eval = executions * Decimal(settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL)
    if per_eval <= 0:
        return configs
    budget = Decimal(str(fix_run.request["budget_usd"]))
    # What the fix holds without any eval's reserve: the evals queued here are priced
    # below, from this same list, so no eval is counted twice or from another read.
    left = budget - committed_usd(fix_run, eval_count=0)
    fitting = max(0, min(len(configs), int(left / per_eval)))
    if fitting < len(configs):
        logger.warning(
            "agent_fix_grading_over_budget",
            fix_run=str(fix_run.id),
            graded=[str(one.id) for one in configs[:fitting]],
            not_graded=[str(one.id) for one in configs[fitting:]],
        )
    return configs[:fitting]


def apply_report(fix_run: AgentFixRun, report: EngineReport) -> AgentFixRun:
    """Record the engine's progress; a report with an ending closes the run."""
    with transaction.atomic():
        locked = _locked_running(fix_run.id)
        if report.winner_candidate_id:
            _confirm_winner_verdict(locked, report.winner_candidate_id, report)
        prev_stage = locked.stage
        prev_step = locked.step
        prev_plan = locked.plan
        prev_diagnosis = locked.diagnosis
        track_candidates = report.ending is None and bool(
            report.candidates or report.winner_candidate_id
        )
        prev_candidates = (
            {
                row["id"]: (row["outcome"], row["verdict"])
                for row in AgentFixCandidate.no_workspace_objects.filter(
                    fix_run=locked
                ).values("id", "outcome", "verdict")
            }
            if track_candidates
            else None
        )
        locked.stage = report.stage
        locked.heartbeat_at = timezone.now()
        # An engine that does not send them keeps what an earlier report said.
        if report.step is not None:
            locked.step = report.step
        if report.plan is not None:
            locked.plan = report.plan.model_dump(mode="json")
        if report.diagnosis is not None:
            locked.diagnosis = report.diagnosis.model_dump(mode="json")
        if report.lost_models or report.last_error or report.checkpoint is not None:
            locked.engine_notes = _engine_notes(locked.engine_notes, report)
        if report.ending is not None:
            exclude = {
                "candidates",
                "step",
                "plan",
                "diagnosis",
                "lost_models",
                "last_error",
                "checkpoint",
            }
            if report.stopped_at_budget is None:
                exclude.add("stopped_at_budget")
            locked.report = report.model_dump(mode="json", exclude=exclude)
        locked.save(
            update_fields=[
                "stage",
                "step",
                "plan",
                "diagnosis",
                "heartbeat_at",
                "report",
                "engine_notes",
                "updated_at",
            ]
        )
        for update in report.candidates:
            candidate_qs = AgentFixCandidate.no_workspace_objects.filter(
                fix_run=locked, id=update.candidate_id
            )
            if update.outcome != CandidateOutcome.WINNER:
                candidate_qs = candidate_qs.exclude(outcome=CandidateOutcome.WINNER)
            candidate_qs.update(
                outcome=update.outcome,
                verdict=update.verdict.model_dump(mode="json")
                if update.verdict
                else None,
                updated_at=timezone.now(),
            )
        if report.winner_candidate_id:
            now_winner = timezone.now()
            promoted = AgentFixCandidate.no_workspace_objects.filter(
                fix_run=locked, id=report.winner_candidate_id
            ).update(outcome=CandidateOutcome.WINNER, updated_at=now_winner)
            if promoted:
                AgentFixCandidate.no_workspace_objects.filter(
                    fix_run=locked, outcome=CandidateOutcome.WINNER
                ).exclude(id=report.winner_candidate_id).update(
                    outcome=CandidateOutcome.FINALIST, updated_at=now_winner
                )
            _grade_winner(locked, report.winner_candidate_id)
        if report.ending is not None and report.ending not in (
            Ending.OUT_OF_BUDGET,
            Ending.OUT_OF_TIME,
        ):
            # A launch that died left candidates no later report names: none of them won.
            AgentFixCandidate.no_workspace_objects.filter(
                fix_run=locked, outcome=CandidateOutcome.PENDING
            ).exclude(id__in=[one.candidate_id for one in report.candidates]).update(
                outcome=CandidateOutcome.REJECTED, updated_at=timezone.now()
            )
        candidates_changed = False
        if track_candidates:
            curr_candidates = {
                row["id"]: (row["outcome"], row["verdict"])
                for row in AgentFixCandidate.no_workspace_objects.filter(
                    fix_run=locked
                ).values("id", "outcome", "verdict")
            }
            candidates_changed = curr_candidates != prev_candidates
        meaningful_change = (
            locked.stage != prev_stage
            or locked.step != prev_step
            or locked.plan != prev_plan
            or locked.diagnosis != prev_diagnosis
            or candidates_changed
        )
        if report.ending is None and meaningful_change:
            schedule_epoch_update(locked, event="stage_changed")
    if report.ending is None:
        return locked
    return close_fix_run(
        locked.id,
        _ENDING_STATES[report.ending],
        failure=_ending_failure(locked, report),
        expected_segment=resume_segment(locked),
    )


LAST_ERROR_CHARS = 500


def _engine_notes(
    stored: dict[str, Any] | None, report: EngineReport
) -> dict[str, Any]:
    """Every model a launch lost, with when it was first reported lost, for the next
    launch's brief, and the last error an engine sent, for the failure of a fix whose
    launches all stopped. The engine names its brief's models again in every report, so
    a model already noted keeps its time."""
    stored = stored or {}
    now = timezone.now().isoformat()
    lost = dict(stored.get("lost_models") or {})
    for model in report.lost_models:
        lost.setdefault(model, now)
    notes = {
        **stored,  # Preserve server-owned accounting when updating report fields.
        "lost_models": lost,
        "last_error": (report.last_error or "")[:LAST_ERROR_CHARS]
        or stored.get("last_error"),
    }
    if report.checkpoint is not None:
        notes["_checkpoint"] = report.checkpoint
    return notes


def _ending_failure(
    fix_run: AgentFixRun, report: EngineReport
) -> dict[str, str] | None:
    """What the read says a failed fix failed on. A failure the user can fix keeps the
    platform's own words for it; ours gets fixed copy and an alert, since the summary is
    the engine's own error text."""
    if report.ending != Ending.FAILED:
        return None
    if report.failure is not None and report.failure.owner == FailureOwner.USER:
        return {"code": report.failure.code, "message": report.failure.message}
    logger.error(
        "agent_fix_engine_failed",
        fix_run=str(fix_run.id),
        failure=report.failure.model_dump(mode="json") if report.failure else None,
        summary=report.summary[:1000],
    )
    return {
        "code": "fix_engine_failed",
        "message": "the engine hit an error it could not recover from",
    }


def load_object(key: str) -> bytes | None:
    if not key:
        return None
    response = None
    try:
        response = get_private_object(key, client=get_storage_client())
        return response.read()
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def _load_if_stored(key: str) -> bytes | None:
    try:
        return load_object(key)
    except S3Error as exc:
        if exc.code == "NoSuchKey":
            return None
        raise


def _object_key(fix_run: AgentFixRun, name: str) -> str:
    return fix_object_key(fix_run.organization_id, fix_run.id, name)


def fix_object_key(organization_id: Any, fix_run_id: Any, name: str) -> str:
    return f"agent-fix/{organization_id}/{fix_run_id}/{name}"


def _put(key: str, body: bytes, content_type: str) -> None:
    client: Any = get_storage_client()
    put_private_object(
        key,
        io.BytesIO(body),
        len(body),
        content_type=content_type,
        client=client,
    )


def _remove(key: str) -> None:
    try:
        client: Any = get_storage_client()
        if getattr(client, "remove_object", None) is None:
            return
        remove_private_object(key, client=client)
    except S3Error as exc:
        if exc.code == "NoSuchKey":
            return
        logger.warning(
            "agent_fix_outside_tree_cleanup_failed",
            object_key=key,
            error_type=type(exc).__name__,
        )
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask refusal
        logger.warning(
            "agent_fix_outside_tree_cleanup_failed",
            object_key=key,
            error_type=type(exc).__name__,
        )
