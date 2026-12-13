"""Allowlisted pre-build and mid-build overrides (PLAT-3 §6.1, C6).

Overrides come strictly from closed allowlists — no free text, no shell commands.
``NATIVE_PYTHONS`` is pinned byte-for-byte to ALK ``_NATIVE_PYTHONS`` via
``tests/fixtures/alk_native_pythons.v1.json``.
"""

from __future__ import annotations

import io
import re
import tarfile
import tomllib
from collections.abc import Mapping
from typing import Any, Protocol

NATIVE_PYTHONS: tuple[str, ...] = ("3.12", "3.13", "3.11", "3.14")
NODE_LOCKFILE: tuple[str, ...] = ("use_committed", "ignore_and_resolve")
PYTHON_EXTRA_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*$")
MAX_PYTHON_EXTRA_CHARS = 40
MAX_PYTHON_EXTRAS = 8
ALLOWED_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {"python_version", "node_lockfile", "python_extras"}
)

_MAX_PYPROJECT_BYTES = 1_048_576


class SourceInspectionLike(Protocol):
    """Duck-typed protocol matching PLAT-2 ``SourceInspection``."""

    python_extras: tuple[str, ...]


def _invalid(message: str, *, field: str | None = None):
    from simulate.services.hosted_harness import HostedHarnessError

    details = {"field": field} if field else {}
    return HostedHarnessError(
        "build_override_invalid",
        message,
        status_code=400,
        details=details,
    )


def validate_overrides(
    raw: Mapping[str, Any] | None,
    inspection: SourceInspectionLike | Any | None = None,
) -> dict[str, Any]:
    """Validate build overrides against closed allowlists and optional source inspection.

    Raises ``HostedHarnessError("build_override_invalid", ..., status_code=400)`` on
    any unknown key, non-allowlisted value, or undeclared Python extra.
    """
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _invalid("Build options must be an object.")
    unknown = sorted(str(k) for k in raw if k not in ALLOWED_OVERRIDE_KEYS)
    if unknown:
        raise _invalid(
            f"Unsupported build option(s): {', '.join(unknown)}.",
            field=unknown[0],
        )

    validated: dict[str, Any] = {}

    if "python_version" in raw and raw["python_version"] is not None:
        py = raw["python_version"]
        if not isinstance(py, str) or py not in NATIVE_PYTHONS:
            raise _invalid(
                f"python_version must be one of: {', '.join(NATIVE_PYTHONS)}.",
                field="python_version",
            )
        validated["python_version"] = py

    if "node_lockfile" in raw and raw["node_lockfile"] is not None:
        lockfile = raw["node_lockfile"]
        if not isinstance(lockfile, str) or lockfile not in NODE_LOCKFILE:
            raise _invalid(
                f"node_lockfile must be one of: {', '.join(NODE_LOCKFILE)}.",
                field="node_lockfile",
            )
        validated["node_lockfile"] = lockfile

    if "python_extras" in raw and raw["python_extras"] is not None:
        extras = raw["python_extras"]
        if not isinstance(extras, (list, tuple)):
            raise _invalid(
                "python_extras must be a list of extra names.",
                field="python_extras",
            )
        if len(extras) > MAX_PYTHON_EXTRAS:
            raise _invalid(
                f"At most {MAX_PYTHON_EXTRAS} python_extras may be selected.",
                field="python_extras",
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in extras:
            if (
                not isinstance(item, str)
                or len(item) > MAX_PYTHON_EXTRA_CHARS
                or not PYTHON_EXTRA_RE.fullmatch(item)
            ):
                raise _invalid(
                    "Each python_extras entry must be a valid PEP 508 extra name (max 40 chars).",
                    field="python_extras",
                )
            if item not in seen:
                seen.add(item)
                cleaned.append(item)
        if inspection is not None:
            declared = set(getattr(inspection, "python_extras", ()) or ())
            undeclared = [item for item in cleaned if item not in declared]
            if undeclared:
                raise _invalid(
                    f"Undeclared python_extras: {', '.join(undeclared)}.",
                    field="python_extras",
                )
        if cleaned:
            validated["python_extras"] = cleaned

    return validated


def _normalize_tar_path(member_name: str, subfolder: str | None) -> str | None:
    path = member_name.strip()
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("source/"):
        path = path[len("source/") :]
    if not path or path.startswith("/") or ".." in path.split("/"):
        return None
    folder = (subfolder or "").strip("/")
    if folder:
        if path.startswith(f"{folder}/"):
            return path[len(folder) + 1 :]
        return None
    return path


def declared_python_extras_from_archive(
    source_archive: bytes,
    *,
    subfolder: str | None = None,
) -> tuple[str, ...]:
    """Read optional dependency extra names declared in ``pyproject.toml``."""
    if not source_archive:
        return ()
    pyproject_bytes: bytes | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(source_archive), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or member.size > _MAX_PYPROJECT_BYTES:
                    continue
                rel = _normalize_tar_path(member.name, subfolder)
                if rel == "pyproject.toml":
                    handle = tar.extractfile(member)
                    if handle is not None:
                        pyproject_bytes = handle.read(_MAX_PYPROJECT_BYTES + 1)
                    break
    except (tarfile.TarError, OSError, EOFError):
        return ()

    if not pyproject_bytes or len(pyproject_bytes) > _MAX_PYPROJECT_BYTES:
        return ()
    try:
        parsed = tomllib.loads(pyproject_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()

    found: list[str] = []
    seen: set[str] = set()
    project = parsed.get("project")
    if isinstance(project, dict):
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for key in opt_deps:
                if (
                    isinstance(key, str)
                    and len(key) <= MAX_PYTHON_EXTRA_CHARS
                    and PYTHON_EXTRA_RE.fullmatch(key)
                    and key not in seen
                ):
                    seen.add(key)
                    found.append(key)
    tool = parsed.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            poetry_extras = poetry.get("extras")
            if isinstance(poetry_extras, dict):
                for key in poetry_extras:
                    if (
                        isinstance(key, str)
                        and len(key) <= MAX_PYTHON_EXTRA_CHARS
                        and PYTHON_EXTRA_RE.fullmatch(key)
                        and key not in seen
                    ):
                        seen.add(key)
                        found.append(key)
    return tuple(found)


def declared_pyproject_scripts_from_archive(
    source_archive: bytes,
    *,
    subfolder: str | None = None,
) -> tuple[str, ...]:
    """Read ``[project.scripts]`` entry names declared in ``pyproject.toml``."""
    if not source_archive:
        return ()
    pyproject_bytes: bytes | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(source_archive), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or member.size > _MAX_PYPROJECT_BYTES:
                    continue
                rel = _normalize_tar_path(member.name, subfolder)
                if rel == "pyproject.toml":
                    handle = tar.extractfile(member)
                    if handle is not None:
                        pyproject_bytes = handle.read(_MAX_PYPROJECT_BYTES + 1)
                    break
    except (tarfile.TarError, OSError, EOFError):
        return ()

    if not pyproject_bytes or len(pyproject_bytes) > _MAX_PYPROJECT_BYTES:
        return ()
    try:
        parsed = tomllib.loads(pyproject_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()

    scripts: list[str] = []
    project = parsed.get("project")
    if isinstance(project, dict):
        proj_scripts = project.get("scripts")
        if isinstance(proj_scripts, dict):
            for key in proj_scripts:
                if isinstance(key, str) and key.strip() and len(key) <= 200:
                    scripts.append(key)
    return tuple(scripts)
