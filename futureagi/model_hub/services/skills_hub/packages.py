"""Content-addressed manifests and bounded, in-memory skill archives.

No archive is extracted to disk and no uploaded script is executed.
"""

from __future__ import annotations

import hashlib
import io
import json
import lzma
import posixpath
import re
import stat
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from model_hub.services.skills_hub import langfuse_lock, limits
from model_hub.services.skills_hub.checks import (
    parse_frontmatter,
    path_directory_collisions,
    path_is_valid,
    run_checks,
    text_is_valid,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.types import FileInput
from model_hub.services.skills_hub.zip_directory import (
    ZipDirectoryTooLarge,
    preflight_zip_directory,
)

_LOCK_PATH = ".futureagi-skills.lock.json"
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def file_sha256(content: str) -> str:
    """Hash the exact UTF-8 bytes, preserving newlines and Unicode."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def manifest_digest(files: Iterable[Mapping[str, Any]]) -> str:
    """Hash canonical path/hash pairs independently of input order."""
    manifest = sorted(
        [
            [
                file["path"],
                file["sha256"] if "sha256" in file else file_sha256(file["content"]),
            ]
            for file in files
        ]
    )
    encoded = json.dumps(manifest, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _too_large(message: str) -> SkillsHubError:
    return SkillsHubError("payload_too_large", message, status=413)


def _unzipped_message() -> str:
    return (
        "Keep the uncompressed import within "
        f"{limits.format_bytes(limits.MAX_UNZIPPED_BYTES)}."
    )


def build_zip(
    skills: list[dict], *, origin: str, skipped: list[dict] | None = None
) -> bytes:
    """Build byte-identical downloads for identical skill and lock metadata."""
    if len(skills) > limits.MAX_DOWNLOAD_SKILLS:
        raise _too_large(
            f"Download at most {limits.MAX_DOWNLOAD_SKILLS} skills at a time."
        )
    entries: dict[str, bytes] = {}
    lock_skills = []
    names: set[str] = set()
    download_total = 0
    for skill in sorted(skills, key=lambda entry: entry["name"]):
        name = skill["name"]
        if (
            len(name) > limits.MAX_NAME
            or not re.fullmatch(limits.NAME_RE, name)
            or name in names
        ):
            raise SkillsHubError(
                "import_invalid",
                "Each downloaded skill needs a unique valid name.",
                status=400,
            )
        names.add(name)
        # Stored skills are checked against the STORED_MAX_* bounds, so lowering
        # a setting does not make skills stored under the defaults undownloadable.
        if len(skill["files"]) > limits.STORED_MAX_FILES:
            raise _too_large(f"Keep each skill within {limits.STORED_MAX_FILES} files.")
        if path_directory_collisions([file["path"] for file in skill["files"]]):
            raise SkillsHubError(
                "import_invalid", "A file path cannot also be a directory.", status=400
            )
        paths: set[str] = set()
        total = 0
        for file in skill["files"]:
            path, content = file["path"], file["content"]
            if (
                not path_is_valid(path)
                or path.casefold() in paths
                or not text_is_valid(content)
            ):
                raise SkillsHubError(
                    "import_invalid",
                    "Download files must have unique safe paths and UTF-8 text.",
                    status=400,
                )
            paths.add(path.casefold())
            encoded = content.encode("utf-8")
            total += len(encoded)
            if (
                len(encoded) > limits.STORED_MAX_FILE_BYTES
                or total > limits.STORED_MAX_VERSION_BYTES
            ):
                raise _too_large("The skill exceeds the file or total size limit.")
            download_total += len(encoded)
            if download_total > limits.MAX_DOWNLOAD_BYTES:
                raise _too_large(
                    "Keep each download within "
                    f"{limits.format_bytes(limits.MAX_DOWNLOAD_BYTES)}."
                )
            entries[f"{name}/{path}"] = encoded
        lock_skills.append(
            {
                key: skill[key]
                for key in ("name", "version", "version_id", "digest", "label")
            }
        )
    lock = {
        "schema": 1,
        "origin": origin,
        "skills": lock_skills,
        "skipped": sorted(
            skipped or [], key=lambda entry: (entry["name"], entry["reason"])
        ),
    }
    entries[_LOCK_PATH] = json.dumps(
        lock, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    output = io.BytesIO()
    with zipfile.ZipFile(
        output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for path, content in sorted(entries.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(
                info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
            )
    return output.getvalue()


def is_ignored_path(path: str) -> bool:
    parts = path.split("/")
    return "__MACOSX" in parts or ".git" in parts or parts[-1] == ".DS_Store"


def is_nested_skill_md(relative: str) -> bool:
    """A SKILL.md below the skill's own root, in any letter case.

    Case matters on neither macOS nor Windows, so a nested skill.md would be
    read there as a second skill.
    """
    directory, name = posixpath.split(relative)
    return bool(directory) and name.casefold() == "skill.md"


def _reject(rejected: list[dict], path: str, reason: str) -> None:
    rejected.append({"path": path, "reason": reason})


def decode_text_file(path: str, raw: bytes, rejected: list[dict]) -> str | None:
    if path.lower().endswith(".zip") or raw.startswith(_ZIP_MAGIC):
        _reject(rejected, path, "nested_zip")
        return None
    if len(raw) > limits.MAX_FILE_BYTES:
        _reject(rejected, path, "file_too_large")
        return None
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        _reject(rejected, path, "file_not_text")
        return None
    if not text_is_valid(content):
        _reject(rejected, path, "file_not_text")
        return None
    return content


def _zip_files(
    filename: str,
    raw: bytes,
    rejected: list[dict],
    skipped: list[str],
    budget: dict,
    *,
    server_built: bool = False,
) -> dict[str, str]:
    # A server-built archive wraps content the caller has already bounded by
    # file count and version bytes; its ZIP framing must not count against the
    # uploaded-ZIP bound. Entry, member and uncompressed bounds still apply.
    if not server_built and len(raw) > limits.MAX_ZIP_BYTES:
        _reject(rejected, filename, "compressed_too_large")
        return {}
    files: dict[str, str] = {}
    try:
        try:
            budget["entries"] += preflight_zip_directory(
                raw, max_entries=limits.MAX_ZIP_ENTRIES - budget["entries"]
            )
        except ZipDirectoryTooLarge as exc:
            raise _too_large(
                f"Keep ZIP imports within {limits.MAX_ZIP_ENTRIES:,} entries "
                f"and {limits.format_bytes(limits.MAX_ZIP_BYTES)} of directory "
                "metadata."
            ) from exc
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            budget["bytes"] += sum(entry.file_size for entry in entries)
            if budget["bytes"] > limits.MAX_UNZIPPED_BYTES:
                raise _too_large(_unzipped_message())
            counts = Counter(
                entry.orig_filename.rstrip("/").casefold() for entry in entries
            )
            for entry in entries:
                # orig_filename preserves NULs, which ZipInfo.filename truncates.
                path = entry.orig_filename
                directory = entry.is_dir()
                checked_path = path[:-1] if directory else path
                if not path_is_valid(checked_path):
                    _reject(rejected, path, "path_invalid")
                    continue
                if is_ignored_path(checked_path):
                    skipped.append(path)
                    continue
                reason = archive_member_rejection(entry, checked_path, counts)
                if reason:
                    _reject(rejected, path, reason)
                    continue
                if directory:
                    continue
                try:
                    with archive.open(entry) as source:
                        # The central directory is checked first; never trust read()
                        # without a cap, even when the declared size looks small.
                        data = source.read(entry.file_size + 1)
                    if len(data) != entry.file_size:
                        _reject(rejected, path, "size_mismatch")
                        continue
                    content = decode_text_file(path, data, rejected)
                    if content is not None:
                        files[path] = content
                except (
                    zipfile.BadZipFile,
                    NotImplementedError,
                    RuntimeError,
                    EOFError,
                    zlib.error,
                    lzma.LZMAError,
                    OSError,
                ):
                    _reject(rejected, path, "archive_invalid")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, ValueError):
        _reject(rejected, filename, "archive_invalid")
        return {}
    return files


def archive_member_rejection(
    entry: zipfile.ZipInfo, path: str, counts: Counter
) -> str | None:
    mode = stat.S_IFMT(entry.external_attr >> 16)
    if mode == stat.S_IFLNK:
        return "symlink"
    if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
        return "special_file"
    if entry.flag_bits & (1 | 64):
        return "encrypted"
    if counts[path.casefold()] > 1:
        return "path_duplicate"
    if entry.file_size > limits.MAX_FILE_BYTES:
        return "file_too_large"
    if entry.file_size > limits.MAX_ZIP_RATIO * entry.compress_size:
        return "compression_ratio"
    if path.lower().endswith(".zip"):
        return "nested_zip"
    return None


def _bundles(
    files: dict[str, str],
    source: str,
    fallback_name: str,
    rejected: list[dict],
    *,
    filename: str | None = None,
    omissions: list[dict] | None = None,
    lock_rejections: list[dict] | None = None,
    retain_nested: bool = False,
) -> list[dict]:
    """Group files by outermost SKILL.md; a nested SKILL.md is reported, not bundled.

    ``retain_nested`` keeps it in the bundle for retained plans: they verify the
    source digest over every member, and the rejection blocks their acceptance.
    """
    roots: list[str] = []
    for path in sorted(files, key=lambda item: (item.count("/"), item)):
        root, basename = posixpath.split(path)
        if basename.casefold() != "skill.md":
            continue
        if any(not parent or root.startswith(parent + "/") for parent in roots):
            _reject(rejected, path, "ignored_nested")
        elif basename == "SKILL.md":
            roots.append(root)
    # Retained plans track rejected members as blockers separately from check errors.
    locks = langfuse_lock.install_locks(
        files, roots, lock_rejections or omissions or []
    )
    bundles = []
    for root in roots:
        prefix = root + "/" if root else ""
        bundle_files: list[FileInput] = [
            {"path": path[len(prefix) :], "content": content}
            for path, content in sorted(files.items())
            if path.startswith(prefix)
            and (retain_nested or not is_nested_skill_md(path[len(prefix) :]))
        ]
        checks = run_checks(bundle_files)
        omitted = [
            dict(item)
            for item in omissions or []
            if item["path"].casefold().startswith(prefix.casefold())
            and item["reason"] != "ignored_nested"
        ]
        for item in omitted:
            checks["items"].append(
                {
                    "code": "import_incomplete",
                    "severity": "error",
                    "path": item["path"],
                    "message": f"Omitted input: {item['reason']}. Review a supported subset explicitly.",
                }
            )
        checks["summary"]["errors"] += len(omitted)
        frontmatter, _, _ = parse_frontmatter(files[prefix + "SKILL.md"])
        name = (frontmatter or {}).get("name")
        if note := langfuse_lock.lock_note(locks, root, name):
            checks["items"].append(
                {"code": "langfuse_lock", "severity": "info", "message": note}
            )
            checks["summary"]["infos"] += 1
        if (
            not isinstance(name, str)
            or len(name) > limits.MAX_NAME
            or not re.fullmatch(limits.NAME_RE, name)
        ):
            name = posixpath.basename(root) or fallback_name
        key = hashlib.sha256(
            json.dumps([source, root], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        bundles.append(
            {
                "key": key,
                "root": root,
                "filename": filename if filename is not None else prefix + "SKILL.md",
                "name": name,
                "files": bundle_files,
                "checks": checks,
                "omissions": omitted,
            }
        )
    if not roots and files:
        _reject(rejected, source, "root_missing")
    return bundles


def parse_upload(
    uploads: list[tuple[str, bytes]], *, server_built: bool = False
) -> dict:
    """Read ZIPs and loose paths with shared limits and outermost bundle roots.

    Malformed members are reported without opening them. Import-wide count/size
    limits fail the whole request rather than returning a silently partial import.
    ``server_built`` marks ZIPs the server packed from already bounded content,
    which the uploaded-ZIP size bound does not apply to.
    """
    rejected: list[dict] = []
    skipped: list[str] = []
    bundles: list[dict] = []
    loose: list[tuple[str, bytes]] = []
    budget = {"entries": 0, "bytes": 0}
    for index, (filename, raw) in enumerate(uploads):
        if not path_is_valid(filename):
            _reject(rejected, filename, "path_invalid")
            continue
        if is_ignored_path(filename):
            skipped.append(filename)
            continue
        if filename.lower().endswith(".zip") or raw.startswith(_ZIP_MAGIC):
            rejection_start = len(rejected)
            files = _zip_files(
                filename, raw, rejected, skipped, budget, server_built=server_built
            )
            bundles.extend(
                _bundles(
                    files,
                    f"{index}:{filename}",
                    posixpath.splitext(posixpath.basename(filename))[0],
                    rejected,
                    filename=filename,
                    omissions=rejected[rejection_start:],
                )
            )
        else:
            loose.append((filename, raw))
    if len(loose) > limits.MAX_LOOSE_FILES:
        raise _too_large(
            f"Upload at most {limits.MAX_LOOSE_FILES} loose files at a time."
        )
    budget["bytes"] += sum(len(raw) for _, raw in loose)
    if budget["bytes"] > limits.MAX_UNZIPPED_BYTES:
        raise _too_large(_unzipped_message())
    counts = Counter(path.casefold() for path, _ in loose)
    loose_files = {}
    rejection_start = len(rejected)
    for path, raw in loose:
        if counts[path.casefold()] > 1:
            _reject(rejected, path, "path_duplicate")
            continue
        content = decode_text_file(path, raw, rejected)
        if content is not None:
            loose_files[path] = content
    bundles.extend(
        _bundles(
            loose_files,
            "loose",
            "skill",
            rejected,
            omissions=rejected[rejection_start:],
        )
    )
    if len(bundles) > limits.MAX_IMPORT_SKILLS:
        raise _too_large(f"Import at most {limits.MAX_IMPORT_SKILLS} skills at a time.")
    return {"bundles": bundles, "rejected": rejected, "skipped": skipped}


# Compatibility for existing package consumers; repository imports use the public seams.
_entry_rejection = archive_member_rejection
_decode_file = decode_text_file
_ignored = is_ignored_path
