"""The code of an agent version, read from its stored archive: the file tree, one
file, and the files that changed against another version. GitHub is contacted
only for a commit no build stored; members are read from the tar and never
extracted to disk."""

from __future__ import annotations

import hashlib
import io
import posixpath
import tarfile
from dataclasses import dataclass
from functools import cached_property, partial
from typing import Any

import structlog
from django.core.cache import cache
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models import AgentVersion, HarnessAgentVersionRuntime
from simulate.services.code_archives import stored_commit_archive
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.private_storage import get_private_object
from tfc.utils.storage_client import get_storage_client

logger = structlog.get_logger(__name__)

MAX_FILE_BYTES = 1024 * 1024
MAX_TREE_ENTRIES = 5000
# How much of a member decides text from binary; a 1 MiB cap is applied by size.
_SNIFF_BYTES = 64 * 1024
_ROOT = "source/"
_CACHE_SECONDS = 24 * 3600
_LANGUAGES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".md": "markdown",
    ".txt": "plaintext",
    ".sh": "shell",
    ".html": "html",
    ".css": "css",
    ".sql": "sql",
    ".env": "ini",
    ".ini": "ini",
    ".cfg": "ini",
    ".xml": "xml",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
}

KIND_TEXT = "text"
KIND_BINARY = "binary"
KIND_TOO_LARGE = "too_large"


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    kind: str
    sha256: str


@dataclass(frozen=True)
class VersionCode:
    """A version's code: where it lives (an identity known before any download),
    the folder the agent is in, and a loader for the bytes, read at most once."""

    identity: str
    subfolder: str
    load: Any

    @cached_property
    def archive(self) -> bytes:
        archive: bytes | None = self.load()
        if archive is None:
            raise _unavailable()
        return archive


def _runtime(version: AgentVersion) -> HarnessAgentVersionRuntime | None:
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version)
        .defer("credential_blob", "diff")
        .first()
    )


def _no_code() -> HostedHarnessError:
    return HostedHarnessError(
        "no_code", "This version has no code to show", status_code=404
    )


def _unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "archive_unavailable",
        "Code is temporarily unavailable",
        status_code=503,
        retryable=True,
    )


def _read_object(key: str) -> bytes | None:
    response = None
    try:
        response = get_private_object(key, client=get_storage_client())
        return response.read()
    except (S3Error, HTTPError):
        logger.warning("agent_code_object_unreadable", object_key=key, exc_info=True)
        return None
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def _not_kept() -> HostedHarnessError:
    return HostedHarnessError(
        "code_not_kept",
        "The code for this version is no longer on GitHub",
        status_code=404,
    )


def _github_archive(
    organization_id: Any,
    workspace_id: Any,
    source: dict[str, Any],
    repository: str,
    commit: str,
) -> bytes:
    stored = stored_commit_archive(
        organization_id=organization_id,
        workspace_id=workspace_id,
        repository=repository,
        commit_sha=commit,
    )
    if stored is not None:
        return stored
    from simulate.services.hosted_harness_gateway import acquire_source_archive

    try:
        archive, _commit = acquire_source_archive(
            organization_id,
            workspace_id,
            {**source, "kind": "github", "commit_sha": commit},
            label=f"code-{commit[:12]}",
        )
    except HostedHarnessError as exc:
        if exc.code == "github_ref_not_found":
            raise _not_kept() from exc
        if exc.retryable:
            raise _unavailable() from exc
        raise
    return archive


def version_code(version: AgentVersion) -> VersionCode:
    """The archive a version's code is read from, with the folder the agent lives
    in; ``no_code`` for a version without one. A GitHub commit no build stored is
    fetched once and stored; ``code_not_kept`` when GitHub no longer has it,
    ``archive_unavailable`` when it cannot be read now."""
    from simulate.services.hosted_harness_gateway import _source_object_key

    runtime = _runtime(version)
    if runtime is None:
        raise _no_code()
    source = runtime.source or {}
    kind = runtime.source_kind
    subfolder = str(source.get("subfolder") or "").strip("/")
    organization_id = version.organization_id
    workspace_id = version.workspace_id
    if kind == HarnessAgentVersionRuntime.SourceKind.GITHUB:
        repository = str(source.get("repository") or "").lower()
        commit = str(source.get("commit_sha") or "").lower()
        if not repository or not commit:
            raise _no_code()
        return VersionCode(
            identity=f"github:{organization_id}:{workspace_id}:{repository}:{commit}",
            subfolder=subfolder,
            load=lambda: _github_archive(
                organization_id, workspace_id, dict(source), repository, commit
            ),
        )
    if kind == HarnessAgentVersionRuntime.SourceKind.ARCHIVE:
        artifact = str(source.get("archive_artifact_id") or "")
        if not artifact:
            raise _no_code()
        return VersionCode(
            identity=f"archive:{organization_id}:{artifact}",
            subfolder=subfolder,
            load=lambda: _read_object(_source_object_key(organization_id, artifact)),
        )
    raise _no_code()


def safe_path(raw: str) -> str:
    """A path relative to the archive's ``source/`` root, or ``path_outside_archive``."""
    candidate = str(raw or "").strip()
    if (
        not candidate
        or candidate.startswith("/")
        or "\\" in candidate
        or any(part in ("", ".", "..") for part in candidate.split("/"))
    ):
        raise HostedHarnessError(
            "path_outside_archive",
            "the path must name a file inside the version's code",
            status_code=400,
            details={"path": raw},
        )
    return candidate


def _kind(head: bytes, size: int) -> str:
    if size > MAX_FILE_BYTES:
        return KIND_TOO_LARGE
    if b"\x00" in head:
        return KIND_BINARY
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        # A multi-byte character cut at the sniff boundary is still text.
        if len(head) < _SNIFF_BYTES:
            return KIND_BINARY
        try:
            head[:-4].decode("utf-8")
        except UnicodeDecodeError:
            return KIND_BINARY
    return KIND_TEXT


def archive_index(code: VersionCode) -> dict[str, Entry]:
    """Every regular file under ``source/``, by path relative to it. Cached by the
    archive's identity, which is known before any download, so a tree or a diff
    on a known archive never touches storage; the bytes are read once per miss."""
    key = f"agent-code:index:{code.identity}"
    cached = cache.get(key)
    if cached is not None:
        return {path: Entry(**entry) for path, entry in cached.items()}
    from simulate.services.harness_versioning.archives import (
        MAX_ARCHIVE_ENTRIES,
        MAX_ARCHIVE_FILES,
        MAX_ARCHIVE_INFLATED_BYTES,
    )

    entries: dict[str, Entry] = {}
    seen = files = inflated = 0
    with tarfile.open(fileobj=io.BytesIO(code.archive), mode="r:gz") as tar:
        for member in tar:
            seen += 1
            if member.isfile():
                files += 1
                inflated += member.size
            if (
                seen > MAX_ARCHIVE_ENTRIES
                or files > MAX_ARCHIVE_FILES
                or inflated > MAX_ARCHIVE_INFLATED_BYTES
            ):
                raise HostedHarnessError(
                    "code_too_large",
                    "This version's code is too large to show here",
                    status_code=422,
                )
            if not member.isfile() or not member.name.startswith(_ROOT):
                continue
            path = member.name[len(_ROOT) :]
            if not path or any(part in ("", ".", "..") for part in path.split("/")):
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            head = handle.read(_SNIFF_BYTES)
            digest = hashlib.sha256(head)
            for chunk in iter(partial(handle.read, 1 << 20), b""):
                digest.update(chunk)
            entries[path] = Entry(
                path=path,
                size=member.size,
                kind=_kind(head, member.size),
                sha256=digest.hexdigest(),
            )
    cache.set(
        key, {path: entry.__dict__ for path, entry in entries.items()}, _CACHE_SECONDS
    )
    return entries


def _within(path: str, subfolder: str) -> bool:
    return not subfolder or path == subfolder or path.startswith(subfolder + "/")


def tree(version: AgentVersion) -> dict[str, Any]:
    code = version_code(version)
    files = [
        {"path": entry.path, "size": entry.size, "kind": entry.kind}
        for entry in sorted(archive_index(code).values(), key=lambda one: one.path)
        if _within(entry.path, code.subfolder)
    ]
    return {
        "subfolder": code.subfolder,
        "files": files[:MAX_TREE_ENTRIES],
        "truncated": len(files) > MAX_TREE_ENTRIES,
    }


# An example of an environment file lists the names of the settings, not their values.
_TEMPLATE_ENDINGS = (".example", ".sample", ".template", ".dist")


def holds_secrets(path: str) -> bool:
    """Whether a file is one that holds keys, by its name: an agent gets no content."""
    from simulate.services.harness_source_inspection import _is_alk_sensitive_file

    name = posixpath.basename(path).lower()
    if name.startswith(".env") and name.endswith(_TEMPLATE_ENDINGS):
        return False
    return (
        name.startswith(".env") or name.endswith(".env") or _is_alk_sensitive_file(name)
    )


def read_file(
    version: AgentVersion, raw_path: str, *, for_agent: bool = False
) -> dict[str, Any]:
    """One stored file; ``for_agent`` leaves out the content of one that holds_secrets."""
    path = safe_path(raw_path)
    code = version_code(version)
    entry = archive_index(code).get(path)
    if entry is None:
        raise HostedHarnessError(
            "file_not_found", "no such file in this version", status_code=404
        )
    language = _LANGUAGES.get(posixpath.splitext(path)[1].lower(), "plaintext")
    if entry.kind != KIND_TEXT or (for_agent and holds_secrets(path)):
        return {
            "path": path,
            "size": entry.size,
            "kind": entry.kind,
            "language": language,
        }
    # Keyed by content hash, so an entry never goes stale; hashed so any path is
    # a safe cache key. A hit skips downloading and unpacking the whole archive.
    file_key = (
        "agent-code:file:"
        + hashlib.sha256(
            f"{code.identity}\0{path}\0{entry.sha256}".encode()
        ).hexdigest()
    )
    content = cache.get(file_key)
    if content is None:
        with tarfile.open(fileobj=io.BytesIO(code.archive), mode="r:gz") as tar:
            handle = tar.extractfile(_ROOT + path)
            raw = handle.read() if handle is not None else b""
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "path": path,
                "size": entry.size,
                "kind": KIND_BINARY,
                "language": language,
            }
        cache.set(file_key, content, _CACHE_SECONDS)
    return {
        "path": path,
        "size": entry.size,
        "kind": KIND_TEXT,
        "language": language,
        "content": content,
    }


def read_texts(code: VersionCode, paths: list[str]) -> dict[str, str]:
    """The UTF-8 text of each of ``paths`` found in the archive, read in one pass; a
    binary, oversized or missing member is left out."""
    wanted = set(paths)
    texts: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(code.archive), mode="r:gz") as tar:
        for member in tar:
            path = member.name[len(_ROOT) :]
            if (
                not member.isfile()
                or not member.name.startswith(_ROOT)
                or path not in wanted
                or member.size > MAX_FILE_BYTES
            ):
                continue
            handle = tar.extractfile(member)
            try:
                texts[path] = (handle.read() if handle else b"").decode("utf-8")
            except UnicodeDecodeError:
                continue
    return texts


def previous_version(version: AgentVersion) -> AgentVersion | None:
    """The version before this one by number; what ``changes`` compares against
    unless told otherwise."""
    return (
        AgentVersion.no_workspace_objects.filter(
            agent_definition_id=version.agent_definition_id,
            version_number__lt=version.version_number or 0,
        )
        .order_by("-version_number")
        .first()
    )


def changes(version: AgentVersion, against: AgentVersion | None) -> dict[str, Any]:
    """Files added, removed or modified in ``version`` since ``against``, under the
    version's folder, by each file's content hash; cached by the pair."""
    code = version_code(version)
    if against is None:
        return {"against": None, "files": [], "unavailable": "no_previous_version"}
    try:
        base = version_code(against)
    except HostedHarnessError as exc:
        if exc.code != "no_code":
            raise
        return {"against": str(against.id), "files": [], "unavailable": "no_code"}
    key = f"agent-code:changes:{base.identity}:{code.identity}:{code.subfolder}"
    cached = cache.get(key)
    if cached is not None:
        return {"against": str(against.id), "files": cached}
    before = {
        path: entry
        for path, entry in archive_index(base).items()
        if _within(path, code.subfolder)
    }
    after = {
        path: entry
        for path, entry in archive_index(code).items()
        if _within(path, code.subfolder)
    }
    files = [
        {"path": path, "status": "added"} for path in sorted(set(after) - set(before))
    ]
    files += [
        {"path": path, "status": "removed"} for path in sorted(set(before) - set(after))
    ]
    files += [
        {"path": path, "status": "modified"}
        for path in sorted(set(before) & set(after))
        if before[path].sha256 != after[path].sha256
    ]
    files.sort(key=lambda one: one["path"])
    cache.set(key, files, _CACHE_SECONDS)
    return {"against": str(against.id), "files": files}
