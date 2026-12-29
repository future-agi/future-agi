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
import fnmatch
import io
import json
import posixpath
import re
import tarfile
import tomllib
from pathlib import PurePosixPath

import structlog
import yaml

logger = structlog.get_logger(__name__)

_MAX_SCAN_FILE_BYTES = 256 * 1024
_MAX_SCAN_TOTAL_BYTES = 4 * 1024 * 1024
_MAX_TRANSITIVE_ROUNDS = 4
_MAX_ARCHIVE_FILES = 200_000
_MAX_ARCHIVE_INFLATED_BYTES = 512 * 1024 * 1024
_MAX_LOGGED_SIBLINGS = 20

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
    r"^[ \t]*(?:from\s+(\.*)([A-Za-z_][A-Za-z0-9_]*)|import\s+([A-Za-z_][A-Za-z0-9_]*))",
    re.MULTILINE,
)
_REL_PARENT_REF_RE = re.compile(r"(?:\.\./)+[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PYPROJECT = "pyproject.toml"
_PACKAGE_JSON = "package.json"
_PNPM_WORKSPACE = "pnpm-workspace.yaml"
_WORKSPACE_KINDS = (
    (_PYPROJECT, _PYPROJECT),
    (_PACKAGE_JSON, _PACKAGE_JSON),
    (_PNPM_WORKSPACE, _PACKAGE_JSON),
)
_NPM_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "peerDependencies")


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


def _fallback(source_archive: bytes, subfolder: str, reason: str, **extra) -> bytes:
    logger.warning(
        "reading_archive_not_scoped", subfolder=subfolder, reason=reason, **extra
    )
    return source_archive


def _archive_rel_paths(
    members: list[tarfile.TarInfo],
) -> tuple[tuple[str, ...], list[tuple[tarfile.TarInfo, tuple[str, ...]]]] | None:
    """The archive's root prefix and each member with its path under that root, or
    ``None`` when a member sits outside the ``source/`` root the others share."""
    has_source_root = any(
        (parts := _member_parts(info.name)) and parts[0] == "source" for info in members
    )
    root_prefix = ("source",) if has_source_root else ()
    parsed: list[tuple[tarfile.TarInfo, tuple[str, ...]]] = []
    for info in members:
        parts = _member_parts(info.name)
        if root_prefix and parts and parts[0] != "source":
            return None
        parsed.append((info, parts[1:] if root_prefix and parts else parts))
    return root_prefix, parsed


def _sibling_dirs(
    parsed: list[tuple[tarfile.TarInfo, tuple[str, ...]]], sub_parts: tuple[str, ...]
) -> set[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    for info, rel in parsed:
        for depth in range(len(sub_parts)):
            if len(rel) <= depth or rel[:depth] != sub_parts[:depth]:
                break
            if rel[depth] != sub_parts[depth]:
                if info.isdir() or len(rel) > depth + 1:
                    found.add(rel[: depth + 1])
                break
    return found


def _scan_payloads(
    reader: tarfile.TarFile, infos: list[tarfile.TarInfo], budget: int
) -> tuple[list[tuple[tarfile.TarInfo, str]], int]:
    """The text of each small code or config file in ``infos``, read in archive order
    while ``budget`` bytes last, and the bytes read."""
    texts: list[tuple[tarfile.TarInfo, str]] = []
    spent = 0
    for info in sorted(infos, key=lambda one: one.offset_data):
        if info.size > _MAX_SCAN_FILE_BYTES or spent + info.size > budget:
            continue
        extracted = reader.extractfile(info)
        if extracted is None:
            continue
        payload = extracted.read()
        spent += len(payload)
        texts.append((info, payload.decode("utf-8", errors="ignore")))
    return texts, spent


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [one for one in value if isinstance(one, str)]


def _python_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _load_manifest(manifest: str, text: str | None) -> dict | None:
    if text is None:
        return None
    try:
        if manifest == _PYPROJECT:
            data = tomllib.loads(text)
        elif manifest == _PNPM_WORKSPACE:
            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _workspace_patterns(manifest: str, root: dict) -> tuple[list[str], list[str]]:
    if manifest == _PYPROJECT:
        workspace = _table(_table(_table(root.get("tool")).get("uv")).get("workspace"))
        return _strings(workspace.get("members")), _strings(workspace.get("exclude"))
    if manifest == _PNPM_WORKSPACE:
        workspaces = root.get("packages")
    else:
        workspaces = root.get("workspaces")
        if isinstance(workspaces, dict):
            workspaces = workspaces.get("packages")
    patterns = _strings(workspaces)
    include = [one for one in patterns if not one.startswith("!")]
    exclude = [one[1:] for one in patterns if one.startswith("!")]
    return include, exclude


def _matches_pattern(path: tuple[str, ...], pattern: str) -> bool:
    parts = _member_parts(pattern.strip().rstrip("/"))
    if not parts:
        return False
    if "**" in parts:
        return fnmatch.fnmatchcase("/".join(path), "/".join(parts))
    return len(parts) == len(path) and all(
        fnmatch.fnmatchcase(segment, part)
        for segment, part in zip(path, parts, strict=True)
    )


def _declared_name(manifest: str, data: dict) -> str | None:
    if manifest == _PYPROJECT:
        name = _table(data.get("project")).get("name")
        return _python_name(name) if isinstance(name, str) and name else None
    name = data.get("name")
    return name if isinstance(name, str) and name else None


def _dependency_names(manifest: str, data: dict) -> set[str]:
    if manifest != _PYPROJECT:
        return {
            name
            for key in _NPM_DEPENDENCY_KEYS
            for name in _table(data.get(key))
            if isinstance(name, str)
        }
    names: set[str] = set()
    for requirement in _strings(_table(data.get("project")).get("dependencies")):
        match = _REQUIREMENT_NAME_RE.match(requirement)
        if match:
            names.add(_python_name(match.group(1)))
    sources = _table(_table(_table(data.get("tool")).get("uv")).get("sources"))
    for name, spec in sources.items():
        specs = spec if isinstance(spec, list) else [spec]
        if any(_table(one).get("workspace") is True for one in specs):
            names.add(_python_name(str(name)))
    return names


def _read_texts(
    reader: tarfile.TarFile,
    files_by_rel: dict[tuple[str, ...], tarfile.TarInfo],
    paths: list[tuple[str, ...]],
    budget: int,
) -> tuple[dict[tuple[str, ...], str], int]:
    rel_by_id = {id(files_by_rel[path]): path for path in paths if path in files_by_rel}
    infos = [files_by_rel[path] for path in paths if path in files_by_rel]
    texts, spent = _scan_payloads(reader, infos, budget)
    return {rel_by_id[id(info)]: text for info, text in texts}, spent


def _workspace_members(
    reader: tarfile.TarFile,
    files_by_rel: dict[tuple[str, ...], tarfile.TarInfo],
    sub_parts: tuple[str, ...],
    budget: int,
) -> tuple[set[tuple[str, ...]], int]:
    """Keeps every member when one fails to parse or the subfolder depends on none."""
    texts: dict[tuple[str, ...], str] = {}
    attempted: set[tuple[str, ...]] = set()
    spent = 0

    def read(paths: list[tuple[str, ...]]) -> None:
        nonlocal spent
        fresh = [one for one in dict.fromkeys(paths) if one not in attempted]
        attempted.update(fresh)
        loaded, used = _read_texts(reader, files_by_rel, fresh, budget - spent)
        texts.update(loaded)
        spent += used

    roots = [
        (sub_parts[:depth], workspace_file, manifest)
        for depth in range(len(sub_parts))
        for workspace_file, manifest in _WORKSPACE_KINDS
        if (*sub_parts[:depth], workspace_file) in files_by_rel
    ]
    read([(*ws, workspace_file) for ws, workspace_file, _manifest in roots])
    plans: list[tuple[str, list[tuple[str, ...]]]] = []
    for ws, workspace_file, manifest in roots:
        root = _load_manifest(workspace_file, texts.get((*ws, workspace_file)))
        if root is None:
            continue
        include, exclude = _workspace_patterns(workspace_file, root)
        if not include:
            continue
        ws_len = len(ws)
        members = sorted(
            rel[:-1]
            for rel in files_by_rel
            if len(rel) > ws_len + 1
            and rel[:ws_len] == ws
            and rel[-1] == manifest
            and rel[: len(sub_parts)] != sub_parts
            and sub_parts[: len(rel) - 1] != rel[:-1]
            and any(_matches_pattern(rel[ws_len:-1], one) for one in include)
            and not any(_matches_pattern(rel[ws_len:-1], one) for one in exclude)
        )
        if members:
            plans.append((manifest, members))
    read(
        [(*member, manifest) for manifest, members in plans for member in members]
        + [(*sub_parts, manifest) for manifest, _members in plans]
    )
    kept: set[tuple[str, ...]] = set()
    for manifest, members in plans:
        data_by_member: dict[tuple[str, ...], dict] = {}
        members_by_name: dict[str, list[tuple[str, ...]]] = {}
        unresolved = False
        for member in members:
            data = _load_manifest(manifest, texts.get((*member, manifest)))
            name = _declared_name(manifest, data) if data is not None else None
            if data is None or name is None:
                unresolved = True
                continue
            data_by_member[member] = data
            members_by_name.setdefault(name, []).append(member)
        own = _load_manifest(manifest, texts.get((*sub_parts, manifest)))
        wanted = (
            _dependency_names(manifest, own) & members_by_name.keys()
            if own is not None
            else set()
        )
        if unresolved or not wanted:
            kept.update(members)
            continue
        frontier = list(wanted)
        while frontier:
            for member in members_by_name[frontier.pop()]:
                kept.add(member)
                found = _dependency_names(manifest, data_by_member[member])
                for name in (found & members_by_name.keys()) - wanted:
                    wanted.add(name)
                    frontier.append(name)
    return kept, spent


def scope_archive_to_subfolder(source_archive: bytes, subfolder: str | None) -> bytes:
    """Return a tar.gz scoped to ``subfolder`` (plus ancestor files and any
    referenced sibling directories), or ``source_archive`` unchanged when no
    scoping applies or the archive cannot be parsed. Only small code and config
    files are read into memory; kept files are copied across as a stream."""
    sub_parts = _clean_subfolder(subfolder)
    if not sub_parts or not source_archive:
        return source_archive
    label = "/".join(sub_parts)
    try:
        with tarfile.open(fileobj=io.BytesIO(source_archive), mode="r:gz") as reader:
            return _scope(reader, source_archive, sub_parts, label)
    except (tarfile.TarError, OSError, EOFError, ValueError):
        logger.warning(
            "reading_archive_not_scoped",
            subfolder=label,
            reason="unreadable_archive",
            exc_info=True,
        )
        return source_archive


def _scope(
    reader: tarfile.TarFile,
    source_archive: bytes,
    sub_parts: tuple[str, ...],
    label: str,
) -> bytes:
    members = reader.getmembers()
    files = [info for info in members if info.isfile()]
    inflated = sum(info.size for info in files)
    if len(files) > _MAX_ARCHIVE_FILES or inflated > _MAX_ARCHIVE_INFLATED_BYTES:
        return _fallback(
            source_archive,
            label,
            "archive_too_large",
            files=len(files),
            inflated_bytes=inflated,
        )
    layout = _archive_rel_paths(members)
    if layout is None:
        return _fallback(source_archive, label, "entry_outside_source_root")
    root_prefix, parsed = layout
    sub_len = len(sub_parts)
    if not any(
        rel[:sub_len] == sub_parts and (info.isfile() or info.issym())
        for info, rel in parsed
    ):
        return _fallback(source_archive, label, "subfolder_not_in_archive")
    sibling_dirs = _sibling_dirs(parsed, sub_parts)
    if not sibling_dirs:
        return source_archive

    siblings_by_name: dict[str, set[tuple[str, ...]]] = {}
    for sib in sibling_dirs:
        siblings_by_name.setdefault(sib[-1], set()).add(sib)
        siblings_by_name.setdefault(sib[-1].replace("-", "_"), set()).add(sib)

    files_by_rel = {rel: info for info, rel in parsed if info.isfile()}
    workspace_members, budget_spent = _workspace_members(
        reader, files_by_rel, sub_parts, _MAX_SCAN_TOTAL_BYTES
    )
    kept_siblings: set[tuple[str, ...]] = set()
    kept_members: set[tuple[str, ...]] = set()
    pending_scopes: list[tuple[str, ...]] = [sub_parts]
    scanned_scopes: set[tuple[str, ...]] = set()
    budget = _MAX_SCAN_TOTAL_BYTES - budget_spent
    skipped_files = 0

    def keep(sib: tuple[str, ...] | None) -> None:
        if sib is not None and sib in sibling_dirs and sib not in kept_siblings:
            kept_siblings.add(sib)
            pending_scopes.append(sib)

    def keep_path(target: tuple[str, ...] | None) -> None:
        if target:
            keep(_sibling_key_for_path(target, sub_parts))

    for member in workspace_members:
        member_sib = _sibling_key_for_path(member, sub_parts)
        if member_sib == member:
            keep(member_sib)
        elif member_sib is not None and member_sib in sibling_dirs:
            kept_members.add(member)
            pending_scopes.append(member)

    rel_of = {id(info): rel for info, rel in parsed}
    for _round in range(_MAX_TRANSITIVE_ROUNDS + 1):
        if not pending_scopes:
            break
        current_scopes = [one for one in pending_scopes if one not in scanned_scopes]
        pending_scopes = []
        scanned_scopes.update(current_scopes)
        candidates: list[tarfile.TarInfo] = []
        for info, rel in parsed:
            if not any(rel[: len(scope)] == scope for scope in current_scopes):
                continue
            if (info.issym() or info.islnk()) and info.linkname:
                if info.islnk():
                    raw = _member_parts(info.linkname)
                    keep_path(
                        raw[1:] if root_prefix and raw and raw[0] == "source" else raw
                    )
                else:
                    keep_path(_resolve_relative_target(rel[:-1], info.linkname))
            elif info.isfile() and _is_scannable(rel):
                candidates.append(info)
        texts, spent = _scan_payloads(reader, candidates, budget)
        budget -= spent
        skipped_files += len(candidates) - len(texts)
        for info, text in texts:
            rel = rel_of[id(info)]
            for match in _REL_PARENT_REF_RE.finditer(text):
                keep_path(_resolve_relative_target(rel[:-1], match.group(0)))
            if not rel[-1].lower().endswith(".py"):
                continue
            abs_mods, rel_mods = _python_imported_roots(text)
            for mod in abs_mods:
                for sib in siblings_by_name.get(mod, ()):
                    keep(sib)
            file_dir = rel[:-1]
            for level, mod in rel_mods:
                climb = level - 1
                if climb > len(file_dir):
                    continue
                base_dir = file_dir[: len(file_dir) - climb]
                for sib in sibling_dirs:
                    if sib[:-1] == base_dir and mod in (
                        sib[-1],
                        sib[-1].replace("-", "_"),
                    ):
                        keep(sib)

    pruned_siblings = sibling_dirs - kept_siblings
    if not pruned_siblings:
        return source_archive

    def should_keep(info: tarfile.TarInfo, rel: tuple[str, ...]) -> bool:
        if not rel or rel[:sub_len] == sub_parts:
            return True
        for depth in range(sub_len):
            if len(rel) <= depth or rel[:depth] != sub_parts[:depth]:
                return False
            if rel[depth] == sub_parts[depth]:
                if len(rel) == depth + 1:
                    return True
                continue
            if len(rel) == depth + 1 and not info.isdir():
                return True
            return rel[: depth + 1] in kept_siblings or any(
                rel[: len(member)] == member
                or (info.isdir() and member[: len(rel)] == rel)
                for member in kept_members
            )
        return True

    out = io.BytesIO()
    kept_count = 0
    with tarfile.open(fileobj=out, mode="w:gz") as writer:
        for info, rel in parsed:
            if not should_keep(info, rel):
                continue
            kept_count += 1
            writer.addfile(info, reader.extractfile(info) if info.isfile() else None)

    logger.info(
        "reading_archive_scoped_to_subfolder",
        subfolder=label,
        pruned_siblings=sorted("/".join(one) for one in pruned_siblings)[
            :_MAX_LOGGED_SIBLINGS
        ],
        pruned_count=len(pruned_siblings),
        kept_siblings=sorted("/".join(one) for one in kept_siblings)[
            :_MAX_LOGGED_SIBLINGS
        ],
        kept_workspace_members=sorted("/".join(one) for one in kept_members)[
            :_MAX_LOGGED_SIBLINGS
        ],
        kept_entries=kept_count,
        unscanned_files=skipped_files,
    )
    return out.getvalue()
