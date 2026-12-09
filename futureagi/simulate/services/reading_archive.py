"""Scope a repository archive to the selected agent subfolder before handing it
to an ephemeral reading sandbox.

Stored commit archives in object storage stay whole so multiple agents in one
monorepo share them. Before a reading sandbox starts for a specific subfolder,
unrelated sibling folders (such as other demos or services in a monorepo) are
pruned while keeping:

1. Everything inside the selected subfolder.
2. Direct files in ancestor directories above the subfolder (root manifests,
   lockfiles, Dockerfiles, and config files that may apply to it).
3. Any sibling directory explicitly referenced by code, manifests, or symlinks
   in the subfolder (e.g. a shared library like ``shared/`` or ``packages/core``).
"""

from __future__ import annotations

import ast
import io
import posixpath
import re
import tarfile
from pathlib import PurePosixPath

import structlog

logger = structlog.get_logger(__name__)

_MAX_SCAN_FILE_BYTES = 256 * 1024
_MAX_SCAN_TOTAL_BYTES = 4 * 1024 * 1024
_MAX_TRANSITIVE_ROUNDS = 4

_CODE_AND_CONFIG_SUFFIXES = frozenset(
    {
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".mts",
        ".cts",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".cfg",
        ".ini",
    }
)
_CODE_AND_CONFIG_NAMES = frozenset({"dockerfile", "makefile", "justfile"})

_PY_IMPORT_FALLBACK_RE = re.compile(
    r"^\s*(?:from\s+(\.*)([A-Za-z_][A-Za-z0-9_]*)|import\s+([A-Za-z_][A-Za-z0-9_]*))",
    re.MULTILINE,
)
_REL_PARENT_REF_RE = re.compile(r"(?:\.\./)+[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")


def _clean_subfolder(subfolder: str | None) -> tuple[str, ...] | None:
    raw = str(subfolder or "").strip().replace("\\", "/").strip("/")
    if not raw:
        return None
    parts = tuple(raw.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _member_parts(name: str) -> tuple[str, ...]:
    cleaned = name.replace("\\", "/").lstrip("/")
    parts = [part for part in cleaned.split("/") if part and part != "."]
    return tuple(parts)


def _is_scannable(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return False
    filename = rel_parts[-1]
    lower = filename.lower()
    if lower in _CODE_AND_CONFIG_NAMES or lower.startswith(
        ("dockerfile.", "docker-compose")
    ):
        return True
    suffix = PurePosixPath(lower).suffix
    return suffix in _CODE_AND_CONFIG_SUFFIXES


def _python_imported_roots(source: str) -> tuple[set[str], list[tuple[int, str]]]:
    """Return ``(absolute_top_level_modules, relative_imports)`` for a Python file.

    ``relative_imports`` contains ``(dot_level, module_first_part)`` pairs where
    ``dot_level >= 2`` climbs out of the file's directory.
    """
    absolute: set[str] = set()
    relative: list[tuple[int, str]] = []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        for match in _PY_IMPORT_FALLBACK_RE.finditer(source):
            dots, from_mod, import_mod = match.groups()
            if from_mod:
                if dots:
                    if len(dots) >= 2:
                        relative.append((len(dots), from_mod))
                else:
                    absolute.add(from_mod)
            elif import_mod:
                absolute.add(import_mod)
        return absolute, relative

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = (alias.name or "").split(".", 1)[0]
                if root:
                    absolute.add(root)
        elif isinstance(node, ast.ImportFrom):
            mod_root = (node.module or "").split(".", 1)[0]
            if node.level == 0:
                if mod_root:
                    absolute.add(mod_root)
            elif node.level >= 2:
                if mod_root:
                    relative.append((node.level, mod_root))
                else:
                    for alias in node.names:
                        name = (alias.name or "").split(".", 1)[0]
                        if name and name != "*":
                            relative.append((node.level, name))
    return absolute, relative


def _sibling_key_for_path(
    rel_parts: tuple[str, ...], sub_parts: tuple[str, ...]
) -> tuple[str, ...] | None:
    """If ``rel_parts`` sits inside a sibling directory at any ancestor level of
    ``sub_parts``, return that sibling directory's path tuple; otherwise ``None``."""
    for depth in range(len(sub_parts)):
        if len(rel_parts) <= depth:
            return None
        if rel_parts[:depth] != sub_parts[:depth]:
            return None
        if rel_parts[depth] != sub_parts[depth]:
            # A direct file at this ancestor level (len == depth + 1) is NOT a sibling dir;
            # callers pass directory paths or file paths with len > depth + 1.
            return rel_parts[: depth + 1]
    return None


def _resolve_relative_target(
    from_dir: tuple[str, ...], raw_ref: str
) -> tuple[str, ...] | None:
    joined = posixpath.normpath(posixpath.join(*from_dir, raw_ref))
    if joined in (".", "") or joined.startswith(".."):
        return None
    return tuple(part for part in joined.split("/") if part and part != ".")


def scope_archive_to_subfolder(source_archive: bytes, subfolder: str | None) -> bytes:
    """Return a tar.gz scoped to ``subfolder`` (plus ancestor files and any
    referenced sibling directories), or ``source_archive`` unchanged when no
    scoping applies or the archive cannot be parsed."""
    sub_parts = _clean_subfolder(subfolder)
    if not sub_parts or not source_archive:
        return source_archive

    try:
        with tarfile.open(fileobj=io.BytesIO(source_archive), mode="r:gz") as reader:
            members: list[tuple[tarfile.TarInfo, bytes | None]] = []
            for info in reader.getmembers():
                payload: bytes | None = None
                if info.isfile():
                    extracted = reader.extractfile(info)
                    payload = extracted.read() if extracted is not None else b""
                members.append((info, payload))
    except (tarfile.TarError, OSError, EOFError, ValueError):
        return source_archive

    if not members:
        return source_archive

    parsed: list[tuple[tarfile.TarInfo, bytes | None, tuple[str, ...]]] = []
    has_source_root = any(
        (parts := _member_parts(info.name)) and parts[0] == "source"
        for info, _ in members
    )
    root_prefix = ("source",) if has_source_root else ()
    for info, payload in members:
        parts = _member_parts(info.name)
        if root_prefix:
            if not parts:
                rel: tuple[str, ...] = ()
            elif parts[0] == "source":
                rel = parts[1:]
            else:
                # Unexpected entry outside source/; keep untouched.
                return source_archive
        else:
            rel = parts
        parsed.append((info, payload, rel))

    sub_len = len(sub_parts)
    has_subfolder_file = any(
        rel[:sub_len] == sub_parts and (info.isfile() or info.issym())
        for info, _payload, rel in parsed
    )
    if not has_subfolder_file:
        return source_archive

    # Discover all sibling directory tuples present at every ancestor level of sub_parts.
    sibling_dirs: set[tuple[str, ...]] = set()
    for info, _payload, rel in parsed:
        if len(rel) == 0:
            continue
        for depth in range(sub_len):
            if len(rel) <= depth or rel[:depth] != sub_parts[:depth]:
                break
            if rel[depth] != sub_parts[depth]:
                # Either a directory entry at depth or a child entry beneath a sibling dir.
                if info.isdir() or len(rel) > depth + 1:
                    sibling_dirs.add(rel[: depth + 1])
                break

    if not sibling_dirs:
        return source_archive

    # Map sibling name variants (raw and underscore-normalized) at each ancestor level
    # so Python imports can resolve shared sibling packages.
    siblings_by_name: dict[str, set[tuple[str, ...]]] = {}
    for sib in sibling_dirs:
        name = sib[-1]
        siblings_by_name.setdefault(name, set()).add(sib)
        normalized = name.replace("-", "_")
        siblings_by_name.setdefault(normalized, set()).add(sib)

    kept_siblings: set[tuple[str, ...]] = set()
    scanned_scopes: set[tuple[str, ...]] = set()
    pending_scopes: list[tuple[str, ...]] = [sub_parts]
    bytes_scanned = 0

    for _round in range(_MAX_TRANSITIVE_ROUNDS + 1):
        if not pending_scopes:
            break
        current_scopes = list(pending_scopes)
        pending_scopes = []
        for scope in current_scopes:
            if scope in scanned_scopes:
                continue
            scanned_scopes.add(scope)
            scope_len = len(scope)
            for info, payload, rel in parsed:
                if len(rel) < scope_len or rel[:scope_len] != scope:
                    continue
                if (info.issym() or info.islnk()) and info.linkname:
                    if info.islnk():
                        raw_parts = _member_parts(info.linkname)
                        target: tuple[str, ...] | None = (
                            raw_parts[1:]
                            if root_prefix and raw_parts and raw_parts[0] == "source"
                            else raw_parts
                        )
                    else:
                        target = _resolve_relative_target(rel[:-1], info.linkname)
                    if target:
                        matched_sib = _sibling_key_for_path(target, sub_parts)
                        if (
                            matched_sib is not None
                            and matched_sib in sibling_dirs
                            and matched_sib not in kept_siblings
                        ):
                            kept_siblings.add(matched_sib)
                            pending_scopes.append(matched_sib)
                    continue
                if not info.isfile() or payload is None or not _is_scannable(rel):
                    continue
                if (
                    len(payload) > _MAX_SCAN_FILE_BYTES
                    or bytes_scanned >= _MAX_SCAN_TOTAL_BYTES
                ):
                    continue
                bytes_scanned += len(payload)
                text = payload.decode("utf-8", errors="ignore")

                # Relative parent references (../sibling/...) across Python, JS/TS, configs.
                for match in _REL_PARENT_REF_RE.finditer(text):
                    target = _resolve_relative_target(rel[:-1], match.group(0))
                    if target:
                        matched_sib = _sibling_key_for_path(target, sub_parts)
                        if (
                            matched_sib is not None
                            and matched_sib in sibling_dirs
                            and matched_sib not in kept_siblings
                        ):
                            kept_siblings.add(matched_sib)
                            pending_scopes.append(matched_sib)

                # Python imports referencing sibling packages.
                if rel[-1].lower().endswith(".py"):
                    abs_mods, rel_mods = _python_imported_roots(text)
                    for mod in abs_mods:
                        for sib in siblings_by_name.get(mod, ()):
                            if sib not in kept_siblings:
                                kept_siblings.add(sib)
                                pending_scopes.append(sib)
                    file_dir = rel[:-1]
                    for level, mod in rel_mods:
                        climb = level - 1
                        if climb <= len(file_dir):
                            base_dir = file_dir[: len(file_dir) - climb]
                            candidate = base_dir + (mod,)
                            for sib in sibling_dirs:
                                if sib[:-1] == base_dir and (
                                    sib[-1] == mod
                                    or sib[-1].replace("-", "_") == mod
                                ):
                                    if sib not in kept_siblings:
                                        kept_siblings.add(sib)
                                        pending_scopes.append(sib)
                            if candidate in sibling_dirs and candidate not in kept_siblings:
                                kept_siblings.add(candidate)
                                pending_scopes.append(candidate)

    pruned_siblings = sibling_dirs - kept_siblings
    if not pruned_siblings:
        return source_archive

    def _should_keep(info: tarfile.TarInfo, rel: tuple[str, ...]) -> bool:
        if not rel:
            return True
        if rel[:sub_len] == sub_parts:
            return True
        # Ancestor directories along sub_parts and direct files in those ancestors.
        for depth in range(sub_len):
            if len(rel) <= depth or rel[:depth] != sub_parts[:depth]:
                return False
            if rel[depth] == sub_parts[depth]:
                if len(rel) == depth + 1:
                    return True
                continue
            # Sibling entry at `depth`.
            if len(rel) == depth + 1 and not info.isdir():
                # Direct file/symlink in an ancestor directory above subfolder (e.g. root pyproject.toml).
                return True
            sib_key = rel[: depth + 1]
            return sib_key in kept_siblings
        return True

    out = io.BytesIO()
    kept_count = 0
    with tarfile.open(fileobj=out, mode="w:gz") as writer:
        for info, payload, rel in parsed:
            if not _should_keep(info, rel):
                continue
            kept_count += 1
            if info.isfile() and payload is not None:
                writer.addfile(info, io.BytesIO(payload))
            else:
                writer.addfile(info)

    logger.info(
        "reading_archive_scoped_to_subfolder",
        subfolder="/".join(sub_parts),
        pruned_siblings=len(pruned_siblings),
        kept_siblings=len(kept_siblings),
        kept_entries=kept_count,
    )
    return out.getvalue()
