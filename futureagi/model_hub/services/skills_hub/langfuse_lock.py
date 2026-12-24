"""Read Langfuse CLI install metadata offline. The lock contains no file hashes.

Schema and relative paths: langfuse/langfuse-cli@b9fd7f3, src/skills/{lock,api}.ts
and src/skills.ts. Only paths inside the uploaded tree are eligible.
"""

import json
import posixpath
import re

from model_hub.services.skills_hub.checks import path_is_valid

LOCKFILE = "langfuse-skills.lock"


def _version(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**53 - 1


def _selector(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if value.keys() == {"version"}:
        return _version(value["version"])
    return (
        value.keys() == {"label"}
        and isinstance(value["label"], str)
        and bool(value["label"])
    )


def _entries(text: str) -> dict[str, dict] | None:
    try:
        lock = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(lock, dict)
        or lock.keys() != {"lockVersion", "skills"}
        or type(lock["lockVersion"]) is not int
        or lock["lockVersion"] != 1
        or not isinstance(lock["skills"], list)
    ):
        return None
    entries = {}
    for entry in lock["skills"]:
        if (
            not isinstance(entry, dict)
            or entry.keys() != {"path", "name", "selector", "version"}
            or not path_is_valid(entry["path"])
            or entry["path"] in entries
            or not isinstance(entry["name"], str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", entry["name"])
            or not _selector(entry["selector"])
            or not _version(entry["version"])
        ):
            return None
        entries[entry["path"]] = entry
    return entries


def is_install_lock(path: str, roots: list[str]) -> bool:
    """Only a lock above a skill root is metadata. Preserve files inside skills."""
    if posixpath.basename(path) != LOCKFILE:
        return False
    prefix = path.removesuffix(LOCKFILE)
    return any(root and root.startswith(prefix) for root in roots)


def install_locks(
    files: dict[str, str], roots: list[str], rejected: list[dict]
) -> dict[str, dict | None]:
    """Index ancestor locks once per group. Never trust a rejected file."""
    locks = {
        path.removesuffix(LOCKFILE): _entries(text)
        for path, text in files.items()
        if is_install_lock(path, roots)
    }
    for finding in rejected:
        path = finding["path"]
        if is_install_lock(path, roots):
            locks[path.removesuffix(LOCKFILE)] = None
    return locks


def lock_note(locks: dict[str, dict | None], root: str, name: object) -> str | None:
    """Report only metadata matches, never inferred names or content integrity."""
    prefix = max((p for p in locks if root.startswith(p)), key=len, default=None)
    if prefix is None:
        if posixpath.dirname(root).split("/")[-2:] == [".agents", "skills"]:
            return "Langfuse lockfile missing."
        return None
    entries = locks[prefix]
    if entries is None:
        return "Langfuse lockfile invalid."
    entry = entries.get(root[len(prefix) :])
    if entry is None:
        return "Langfuse lock entry missing for this path."
    version = entry["version"]
    if entry["name"] != name or entry["selector"].get("version", version) != version:
        return "Langfuse lock mismatch. Check the skill name and pinned version."
    return f"Langfuse lock matched (v{version}). File contents unverified."
