import hashlib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import structlog

from simulate.services.harness_github import (
    ReadCredential,
    github_get,
    read_credential,
    safe_repository,
)

logger = structlog.get_logger(__name__)

_ACCEPT = "application/vnd.github+json"
_DOC_NAMES = frozenset(
    {
        "readme",
        "license",
        "licence",
        "copying",
        "changelog",
        "contributing",
        "notice",
    }
)
_DOC_EXTENSIONS = frozenset({"", ".md", ".mdx", ".rst", ".txt"})
_DOC_FOLDERS = frozenset({"docs", "doc"})


def _is_docs(name: str, kind: str) -> bool:
    lowered = name.lower()
    if kind == "tree":
        return lowered in _DOC_FOLDERS
    root, extension = os.path.splitext(lowered)
    return root in _DOC_NAMES and extension in _DOC_EXTENSIONS


def _repository_path(source: Mapping[str, Any]) -> str | None:
    repository_id = source.get("repository_id")
    if repository_id is not None:
        return f"/repositories/{int(repository_id)}"
    repository = str(source.get("repository") or "")
    if not safe_repository(repository):
        return None
    return f"/repos/{quote(repository, safe='/')}"


@contextmanager
def _credential(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> Iterator[ReadCredential]:
    installation_id = source.get("installation_id")
    if source.get("visibility") == "private" and installation_id:
        from integrations.services.github_app import installation_credential

        with installation_credential(str(installation_id)) as token:
            yield ReadCredential(token, str(installation_id), workspace_owned=True)
        return
    with read_credential(organization_id, workspace_id, allow_public=True) as found:
        yield found


def _body(path: str, credential: ReadCredential) -> Mapping[str, Any] | None:
    response = github_get(
        path, accept=_ACCEPT, credential=credential, purpose="code_digest"
    )
    if response.status != "ok" or not isinstance(response.body, Mapping):
        return None
    return response.body


def _digest_of(
    base: str, commit_sha: str, subfolder: str, credential: ReadCredential
) -> str | None:
    commit = _body(f"{base}/git/commits/{quote(commit_sha, safe='')}", credential)
    tree_sha = ((commit or {}).get("tree") or {}).get("sha")
    if not tree_sha:
        return None
    for segment in [part for part in subfolder.strip("/").split("/") if part]:
        listing = _body(f"{base}/git/trees/{quote(str(tree_sha), safe='')}", credential)
        entries = (listing or {}).get("tree") or []
        match = next(
            (
                entry
                for entry in entries
                if entry.get("path") == segment and entry.get("type") == "tree"
            ),
            None,
        )
        if match is None:
            return None
        tree_sha = match.get("sha")
    listing = _body(f"{base}/git/trees/{quote(str(tree_sha), safe='')}", credential)
    if listing is None or listing.get("truncated"):
        return None
    lines = sorted(
        f"{entry.get('mode')} {entry.get('type')} {entry.get('sha')} {entry.get('path')}"
        for entry in listing.get("tree") or []
        if not _is_docs(str(entry.get("path") or ""), str(entry.get("type") or ""))
    )
    if not lines:
        return None
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def code_digest(
    *,
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    commit_sha: str,
) -> str | None:
    base = _repository_path(source)
    if base is None or not commit_sha:
        return None
    try:
        with _credential(organization_id, workspace_id, source) as credential:
            return _digest_of(
                base, commit_sha, str(source.get("subfolder") or ""), credential
            )
    except Exception as exc:  # noqa: BLE001 - the mark is best effort, never blocks a version
        logger.warning("github_code_digest_failed", error=type(exc).__name__)
        return None
