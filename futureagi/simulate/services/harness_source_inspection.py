"""Pure, zero-network static source inspection for hosted harness preflight and scans.

Runs on an acquired or cached gzipped source tarball under a strict time budget
(<1.5 s), honoring the gateway's archive limits and skip directories. Blockers are
limited to platform-owned checks and contract-pinned checks (D7, D8):

- ``source.subfolder`` -> ``source_folder_unusable`` (``user_actionable``)
- ``source.language`` -> ``language_unsupported`` (``outside_scope``), pinned to ALK
- ``source.secret_in_repo`` -> ``secret_in_repo`` (``user_actionable``), D7 patterns
  copied byte-for-byte from ALK ``public_material.py``; evidence is ``path:line`` only
  and secret bytes are NEVER stored, returned, or logged.
- ``source.env_reads`` -> warn (generalizes env-var reads across Python, Node, Deno)
- ``source.entrypoints`` -> warn when more than one candidate is found
"""

from __future__ import annotations

import io
import json
import re
import tarfile
import time
import tomllib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import yaml

from simulate.credential_validation import is_never_requested_environment_name
from simulate.services.hosted_harness_gateway import (
    _SCRIPT_SUFFIXES,
    _code_only,
    _is_agent_key_source,
    _is_test_file_name,
    _relative_source_path,
    _source_texts,
)
from simulate.services.prebuild_gate import holds_set_aside_source

if TYPE_CHECKING:
    from simulate.services.hosted_harness import HostedHarnessError

# Copied byte-for-byte from ALK src/fi/alk/harness/public_material.py:23-31 (D7).
# A complete ellipsis-only example contains no key; malformed key bodies still fail closed.
SECRET_CONTENT_PATTERNS: tuple[re.Pattern[bytes], ...] = (
    re.compile(
        rb"-----BEGIN (?P<kind>(?:RSA |EC |OPENSSH )?PRIVATE KEY)-----"
        rb"(?!(?:[ \t\r\n]|\\n)*\.\.\.(?:[ \t\r\n]|\\n)*-----END (?P=kind)-----)"
    ),
    re.compile(rb"\b(?:ghp|github_pat)_[A-Za-z0-9_]{20,}\b"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b"),
)

# Mathematically guaranteed literal substrings present in every match of
# SECRET_CONTENT_PATTERNS; used as a fast C-level pre-check before regex matching.
SECRET_CONTENT_STR_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern.pattern.decode("ascii")) for pattern in SECRET_CONTENT_PATTERNS
)
_SECRET_FAST_MARKERS: tuple[bytes, ...] = (
    b"PRIVATE KEY-----",
    b"ghp_",
    b"github_pat_",
    b"AKIA",
    b"sk-",
)

# Pinned to ALK src/fi/alk/harness/bundle_author_v2.py:1841,5918-5925 (D8).
ALK_SUPPORTED_LANGUAGES: frozenset[str] = frozenset({"python", "py", "node", "nodejs"})

# Pinned to ALK src/fi/alk/harness/generated_runtime.py:59-68,1894-1903 (D7/D8).
# ALK omits these sensitive files from packaging rather than refusing the repo,
# so static preflight skips them instead of blocking repos ALK can build.
ALK_SENSITIVE_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
    }
)
ALK_SENSITIVE_SUFFIXES: frozenset[str] = frozenset({".key", ".p12", ".pem", ".pfx"})

# Env-var identifier format matching C3 (^[A-Z][A-Z0-9_]{1,63}$).
_ENV_VAR_NAME = r"([A-Z][A-Z0-9_]{1,63})"
_DOTENV_KEY_LINE = re.compile(r"^[ \t]*(?:export[ \t]+)?" + _ENV_VAR_NAME + r"[ \t]*=")
_DOTENV_EXCLUDED_SUFFIXES: tuple[str, ...] = (
    ".enc",
    ".gpg",
    ".asc",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".zip",
    ".tar",
    ".gz",
    ".tgz",
    ".bin",
)

# General env-var read patterns across Python, Node/JS/TS, and Deno.
PYTHON_ENV_READ_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"""\b(?:os\.)?environ\s*\[\s*["']""" + _ENV_VAR_NAME + r"""["']\s*\]"""
    ),
    re.compile(r"""\b(?:os\.)?getenv\s*\(\s*["']""" + _ENV_VAR_NAME + r"""["']"""),
    re.compile(
        r"""\b(?:os\.)?environ\.get\s*\(\s*["']""" + _ENV_VAR_NAME + r"""["']"""
    ),
)

SCRIPT_ENV_READ_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""\bprocess\.env\.""" + _ENV_VAR_NAME + r"\b"),
    re.compile(r"""\bprocess\.env\s*\[\s*["'`]""" + _ENV_VAR_NAME + r"""["'`]\s*\]"""),
    re.compile(
        r"""\bDeno\.env\.get\s*\(\s*["'`]""" + _ENV_VAR_NAME + r"""["'`]\s*\)"""
    ),
)

ENV_READ_PATTERNS: tuple[re.Pattern[str], ...] = (
    *PYTHON_ENV_READ_PATTERNS,
    *SCRIPT_ENV_READ_PATTERNS,
)

# Standard runtime/OS env vars that should not trigger noisy warnings in preflight.
_IGNORED_WARNING_ENV_VARS: frozenset[str] = frozenset(
    {
        "CI",
        "DEBUG",
        "ENV",
        "ENVIRONMENT",
        "HOME",
        "HOST",
        "LANG",
        "LOG_LEVEL",
        "NODE_ENV",
        "PATH",
        "PORT",
        "PWD",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "SHELL",
        "TERM",
        "TZ",
        "USER",
    }
)

# Extra non-sensitive text file types inspected for committed secrets (in addition
# to _SOURCE_SCAN_*). Sensitive filenames/suffixes omitted by ALK's _sensitive_file
# (.env, .env.*, .pem, .key, etc.) are deliberately excluded (D7/D8).
_INSPECTION_EXTRA_SUFFIXES: tuple[str, ...] = (
    ".sh",
    ".bash",
    ".zsh",
    ".ini",
    ".conf",
    ".properties",
    ".md",
)
_INSPECTION_EXTRA_NAMES: frozenset[str] = frozenset()

# Supplied by the harness to the agent's world; mirrors ALK credentials.py
# ``_HARNESS_PROVIDED``.
_HARNESS_PROVIDED_ENV_VARS: frozenset[str] = frozenset(
    {
        "DATABASE_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "REDIS_URL",
        "TOOLS_API_URL",
        "MCP_URL",
    }
)

# Lockfiles are auto-generated dependency graphs; skipping them for secret scanning
# preserves the <1.5 s budget and avoids noise on integrity hashes.
_LOCKFILE_NAMES: frozenset[str] = frozenset(
    {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock"}
)

_PYTHON_MANIFESTS: frozenset[str] = frozenset(
    {"pyproject.toml", "setup.py", "setup.cfg", "pipfile", "poetry.lock", "uv.lock"}
)
_NODE_LOCKFILES: frozenset[str] = frozenset(
    {"package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
)
_NODE_MANIFESTS: frozenset[str] = frozenset({"package.json", *_NODE_LOCKFILES})
_BUN_MANIFESTS: frozenset[str] = frozenset({"bun.lock", "bun.lockb", "bunfig.toml"})
_COMPOSE_MANIFESTS: frozenset[str] = frozenset(
    {
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
_CONTAINER_MANIFESTS: frozenset[str] = frozenset({"dockerfile", *_COMPOSE_MANIFESTS})

# Unsupported language manifests / extensions -> (canonical_key, display_name).
_UNSUPPORTED_MANIFESTS: dict[str, tuple[str, str]] = {
    "go.mod": ("go", "Go"),
    "go.sum": ("go", "Go"),
    "cargo.toml": ("rust", "Rust"),
    "pom.xml": ("java", "Java"),
    "build.gradle": ("java", "Java"),
    "build.gradle.kts": ("kotlin", "Kotlin"),
    "gemfile": ("ruby", "Ruby"),
    "composer.json": ("php", "PHP"),
    "package.swift": ("swift", "Swift"),
    "mix.exs": ("elixir", "Elixir"),
    "pubspec.yaml": ("dart", "Dart"),
    "build.sbt": ("scala", "Scala"),
    "build.zig": ("zig", "Zig"),
    "cmakelists.txt": ("cpp", "C/C++"),
    "bun.lock": ("bun", "Bun"),
    "bun.lockb": ("bun", "Bun"),
    "bunfig.toml": ("bun", "Bun"),
}
_UNSUPPORTED_DOCKER_IMAGES: tuple[tuple[str, str, str], ...] = (
    ("golang", "go", "Go"),
    ("openjdk", "java", "Java"),
    ("eclipse-temurin", "java", "Java"),
    ("temurin", "java", "Java"),
    ("amazoncorretto", "java", "Java"),
    ("maven", "java", "Java"),
    ("gradle", "java", "Java"),
    ("zulu-openjdk", "java", "Java"),
    ("sapmachine", "java", "Java"),
    ("rust", "rust", "Rust"),
    ("ruby", "ruby", "Ruby"),
    ("php", "php", "PHP"),
    ("composer", "php", "PHP"),
    ("dotnet", "csharp", "C#"),
    ("aspnet", "csharp", "C#"),
    ("swift", "swift", "Swift"),
    ("elixir", "elixir", "Elixir"),
    ("dart", "dart", "Dart"),
)
_SUPPORTED_COMPOSE_LAUNCHERS: dict[str, str] = {
    "python": "python",
    "python3": "python",
    "uv": "python",
    "poetry": "python",
    "pipenv": "python",
    "uvicorn": "python",
    "gunicorn": "python",
    "fastapi": "python",
    "flask": "python",
    "celery": "python",
    "node": "node",
    "npm": "node",
    "pnpm": "node",
    "yarn": "node",
    "npx": "node",
    "tsx": "node",
    "ts-node": "node",
    "deno": "node",
    "bun": "node",
    "bunx": "node",
}
_UNSUPPORTED_COMPOSE_LAUNCHERS: dict[str, tuple[str, str]] = {
    "java": ("java", "Java"),
    "javac": ("java", "Java"),
    "mvn": ("java", "Java"),
    "mvnw": ("java", "Java"),
    "gradle": ("java", "Java"),
    "gradlew": ("java", "Java"),
    "go": ("go", "Go"),
    "cargo": ("rust", "Rust"),
    "rustc": ("rust", "Rust"),
    "ruby": ("ruby", "Ruby"),
    "bundle": ("ruby", "Ruby"),
    "rails": ("ruby", "Ruby"),
    "php": ("php", "PHP"),
    "composer": ("php", "PHP"),
    "dotnet": ("csharp", "C#"),
    "swift": ("swift", "Swift"),
    "kotlinc": ("kotlin", "Kotlin"),
    "elixir": ("elixir", "Elixir"),
    "mix": ("elixir", "Elixir"),
    "scala": ("scala", "Scala"),
    "sbt": ("scala", "Scala"),
    "dart": ("dart", "Dart"),
    "zig": ("zig", "Zig"),
}
_DOCKER_FROM_LINE = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?([^\s]+)", re.I)
_DOCKER_HEREDOC_START = re.compile(
    r"(?<![<\w])<<-?(?!<)\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?(?=\s|$)"
)
_UNSUPPORTED_SUFFIXES: dict[str, tuple[str, str]] = {
    ".go": ("go", "Go"),
    ".rs": ("rust", "Rust"),
    ".java": ("java", "Java"),
    ".kt": ("kotlin", "Kotlin"),
    ".rb": ("ruby", "Ruby"),
    ".php": ("php", "PHP"),
    ".cs": ("csharp", "C#"),
    ".csproj": ("csharp", "C#"),
    ".sln": ("csharp", "C#"),
    ".swift": ("swift", "Swift"),
    ".ex": ("elixir", "Elixir"),
    ".exs": ("elixir", "Elixir"),
    ".dart": ("dart", "Dart"),
    ".cpp": ("cpp", "C/C++"),
    ".cc": ("cpp", "C/C++"),
}

_SUBFOLDER_CANDIDATE_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "vendor",
        "dist",
        "build",
        "target",
        "__pycache__",
        "venv",
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "docs",
        "doc",
    }
)
_SUBFOLDER_CANDIDATE_MAX_DEPTH = 3

_ENTRYPOINT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "docs",
        "doc",
        "examples",
        "example",
    }
)
_PYTHON_ENTRYPOINT_NAME = re.compile(
    r"^(?:main|main_[a-z0-9_]+|[a-z0-9_]+_main|app|server|agent|run|cli|bot|worker|index|entrypoint)\.py$",
    re.IGNORECASE,
)
_SCRIPT_ENTRYPOINT_NAME = re.compile(
    r"^(?:index|main|main_[a-z0-9_]+|server|app|agent)\.(?:js|mjs|cjs|ts)$",
    re.IGNORECASE,
)
_PYTHON_MAIN_GUARD = re.compile(r"""if\s+__name__\s*==\s*["']__main__["']\s*:""")

MAX_EVIDENCE_ITEMS = 8
MAX_CANDIDATES = 12
DEFAULT_TIME_BUDGET_SECONDS = 1.2


@dataclass(frozen=True)
class SourceFinding:
    id: str
    status: Literal["pass", "warn", "block"]
    reason_code: str | None
    attribution: str | None
    evidence: tuple[tuple[str, int], ...] = ()
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceInspection:
    findings: tuple[SourceFinding, ...]
    languages: frozenset[str]
    env_reads: dict[str, tuple[tuple[str, int], ...]]
    entrypoint_candidates: tuple[str, ...]
    python_extras: tuple[str, ...]
    elapsed_ms: int
    subfolder_candidates: tuple[str, ...] = ()
    files_read: int = 0

    @property
    def has_blocker(self) -> bool:
        return any(f.status == "block" for f in self.findings)

    @property
    def first_blocker(self) -> SourceFinding | None:
        return next((f for f in self.findings if f.status == "block"), None)


def _normalize_subfolder(subfolder: str | None) -> tuple[str | None, bool]:
    """Return ``(normalized_folder, valid)``. ``normalized_folder`` is ``None`` for root."""
    if subfolder is None:
        return None, True
    raw = str(subfolder).strip()
    if not raw or raw == ".":
        return None, True
    if raw.startswith("/") or "\\" in raw:
        return raw, False
    cleaned = raw.removeprefix("./").strip("/")
    if not cleaned or cleaned == ".":
        return None, True
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return cleaned, False
    return cleaned, True


def _safe_evidence_path(path: str) -> str:
    raw = path.replace("\\", "/")
    if raw.startswith("/work/"):
        raw = raw[len("/work/") :]
    elif raw.startswith("/run/futureagi/"):
        raw = raw[len("/run/futureagi/") :]
    cleaned = raw.lstrip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [part for part in cleaned.split("/") if part and part not in (".", "..")]
    return "/".join(parts)[:200]


def _is_alk_sensitive_file(basename_lower: str) -> bool:
    """Files ALK's ``_sensitive_file`` skips during packaging (never refused)."""
    return (
        basename_lower in ALK_SENSITIVE_FILENAMES
        or basename_lower.startswith(".env.")
        or any(basename_lower.endswith(suffix) for suffix in ALK_SENSITIVE_SUFFIXES)
    )


def _in_folder(rel_path: str, folder: str | None) -> bool:
    if not folder:
        return True
    return rel_path.startswith(f"{folder}/")


def _is_lockfile(basename_lower: str) -> bool:
    return basename_lower in _LOCKFILE_NAMES or basename_lower.endswith(".lock")


def _is_supported_manifest(basename_lower: str) -> bool:
    return (
        basename_lower in _PYTHON_MANIFESTS
        or (
            basename_lower.startswith("requirements")
            and basename_lower.endswith(".txt")
        )
        or basename_lower in _NODE_MANIFESTS
    )


def _classify_docker_image(
    raw_image: str,
) -> tuple[str | None, tuple[str, str] | None]:
    """Return ``(supported_lang, unsupported_pair)`` for a Docker image reference."""
    cleaned = raw_image.strip().strip("\"'")
    if not cleaned or cleaned.startswith("$"):
        return None, None
    no_digest = cleaned.split("@", 1)[0]
    no_tag = no_digest.split(":", 1)[0].lower()
    repo_name = no_tag.rsplit("/", 1)[-1]
    if repo_name.startswith("python") or repo_name == "uv":
        return "python", None
    if repo_name in {"node", "deno", "bun"}:
        return "node", None
    for prefix, lang_key, lang_label in _UNSUPPORTED_DOCKER_IMAGES:
        if (
            repo_name == prefix
            or repo_name.startswith(f"{prefix}-")
            or f"/{prefix}/" in no_tag
        ):
            return None, (lang_key, lang_label)
    return None, None


def _inspect_dockerfile_language(
    text: str,
) -> tuple[str | None, tuple[str, str] | None, int]:
    """Classify Dockerfile ``FROM`` stages (preferring supported runtime stages)."""
    stages: list[tuple[str | None, tuple[str, str] | None, int]] = []
    heredoc_end: str | None = None
    for line_no, line in enumerate(text.splitlines(), start=1):
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        if line.lstrip().startswith("#"):
            continue
        match = _DOCKER_FROM_LINE.match(line)
        if match:
            sup, unsup = _classify_docker_image(match.group(1))
            stages.append((sup, unsup, line_no))
            continue
        hd_match = _DOCKER_HEREDOC_START.search(line)
        if hd_match:
            heredoc_end = hd_match.group(1)
    if not stages:
        return None, None, 0
    final_sup, final_unsup, final_line = stages[-1]
    if final_sup is not None:
        return final_sup, None, final_line
    last_sup: tuple[str, int] | None = None
    last_unsup: tuple[tuple[str, str], int] | None = None
    for sup, unsup, line_no in stages:
        if sup is not None:
            last_sup = (sup, line_no)
        if unsup is not None:
            last_unsup = (unsup, line_no)
    if final_unsup is None and last_sup is not None:
        return last_sup[0], None, last_sup[1]
    if final_unsup is not None:
        return None, final_unsup, final_line
    if last_unsup is not None:
        return None, last_unsup[0], last_unsup[1]
    return None, None, final_line


def _command_executable(command: Any) -> str:
    tokens: list[str] = []
    if isinstance(command, str):
        tokens = command.strip().split()
    elif isinstance(command, list):
        tokens = [str(t) for t in command if isinstance(t, (str, int, float))]
    if not tokens:
        return ""
    idx = 0
    first = tokens[0].rsplit("/", 1)[-1].lower()
    if first == "env":
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok.startswith("-") or "=" in tok:
                idx += 1
                continue
            return tok.rsplit("/", 1)[-1].lower()
        return ""
    return first


def _inspect_compose_languages(
    text: str,
) -> tuple[set[str], dict[str, str], bool]:
    """Inspect Compose services per-service for supported/unsupported signals."""
    supported: set[str] = set()
    unsupported: dict[str, str] = {}
    has_unclassified_build = False
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return supported, unsupported, has_unclassified_build
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return supported, unsupported, has_unclassified_build
    for cfg in services.values():
        if not isinstance(cfg, dict):
            continue
        svc_supported: set[str] = set()
        svc_unsupported: dict[str, str] = {}
        image = cfg.get("image")
        if isinstance(image, str):
            sup, unsup = _classify_docker_image(image)
            if sup:
                svc_supported.add(sup)
            elif unsup:
                svc_unsupported.setdefault(unsup[0], unsup[1])
        for cmd_key in ("entrypoint", "command"):
            exe = _command_executable(cfg.get(cmd_key))
            if not exe:
                continue
            if exe in _SUPPORTED_COMPOSE_LAUNCHERS or exe.startswith("python3."):
                svc_supported.add(_SUPPORTED_COMPOSE_LAUNCHERS.get(exe, "python"))
            elif exe in _UNSUPPORTED_COMPOSE_LAUNCHERS:
                lang_key, lang_label = _UNSUPPORTED_COMPOSE_LAUNCHERS[exe]
                svc_unsupported.setdefault(lang_key, lang_label)
        if svc_supported:
            supported.update(svc_supported)
        elif svc_unsupported:
            for k, v in svc_unsupported.items():
                unsupported.setdefault(k, v)
        elif cfg.get("build") is not None:
            has_unclassified_build = True
    return supported, unsupported, has_unclassified_build


def _subfolder_candidate_dir(
    rel_path: str, basename_lower: str, *, base_folder: str | None = None
) -> str | None:
    """Return the repo-relative subdirectory path when ``rel_path`` (relative to
    ``base_folder`` or the repository root) is a supported manifest at depth
    ``1.._SUBFOLDER_CANDIDATE_MAX_DEPTH`` inside a non-vendor, non-dot
    subdirectory; else ``None``."""
    if not _is_supported_manifest(basename_lower) or "/" not in rel_path:
        return None
    dir_path = rel_path.rsplit("/", 1)[0]
    parts = dir_path.split("/")
    if not (1 <= len(parts) <= _SUBFOLDER_CANDIDATE_MAX_DEPTH):
        return None
    for part in parts:
        lower = part.lower()
        if not part or part.startswith(".") or lower in _SUBFOLDER_CANDIDATE_SKIP_DIRS:
            return None
    full_path = f"{base_folder}/{dir_path}" if base_folder else dir_path
    return _safe_evidence_path(full_path)


def _prune_nested_candidates(
    dirs: set[str], *, limit: int = MAX_CANDIDATES
) -> list[str]:
    """Return up to ``limit`` sorted candidate folders, dropping any nested under another candidate."""
    kept: list[str] = []
    for candidate in sorted(dirs):
        if any(candidate.startswith(f"{parent}/") for parent in kept):
            continue
        kept.append(candidate)
        if len(kept) >= limit:
            break
    return kept


_NODE_NON_SOURCE_DIRS: frozenset[str] = frozenset({"static", "public", "assets"})


def _is_root_node_source(scoped_path: str, basename_lower: str) -> bool:
    """Whether a depth<=1 script file in scope looks like agent Node/TS source."""
    if not basename_lower.endswith(_SCRIPT_SUFFIXES):
        return False
    if scoped_path.count("/") > 1 or _is_test_or_doc_path(scoped_path):
        return False
    if basename_lower.startswith(".") or ".config." in basename_lower:
        return False
    parent_parts = scoped_path.split("/")[:-1]
    return not any(part.lower() in _NODE_NON_SOURCE_DIRS for part in parent_parts)


def _is_test_or_doc_path(rel_path: str) -> bool:
    parts = rel_path.lower().split("/")
    if any(part in _ENTRYPOINT_SKIP_DIRS for part in parts[:-1]):
        return True
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith(
            ("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts", ".d.ts")
        )
        or name in {"conftest.py", "setup.py", "__init__.py"}
    )


def _line_number_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _scan_secrets_in_text(rel_path: str, text: str) -> list[tuple[str, int]]:
    """Return ``(rel_path, line)`` locations for D7 matches. Never returns secret text."""
    if "\x00" in text[:1024]:
        return []
    raw_bytes = text.encode("utf-8", "ignore")
    if not any(marker in raw_bytes for marker in _SECRET_FAST_MARKERS):
        return []
    hits: list[tuple[str, int]] = []
    seen_lines: set[int] = set()
    safe_path = _safe_evidence_path(rel_path)
    for pattern in SECRET_CONTENT_PATTERNS:
        for match in pattern.finditer(raw_bytes):
            line_no = raw_bytes.count(b"\n", 0, match.start()) + 1
            if line_no not in seen_lines:
                seen_lines.add(line_no)
                hits.append((safe_path, line_no))
                if len(hits) >= MAX_EVIDENCE_ITEMS:
                    return hits
    return hits


def _is_dotenv_filename(basename_lower: str) -> bool:
    """Whether ``basename_lower`` is a ``.env`` or ``.env.*`` text config file."""
    if basename_lower == ".env":
        return True
    if not basename_lower.startswith(".env."):
        return False
    return not basename_lower.endswith(_DOTENV_EXCLUDED_SUFFIXES)


def _scan_dotenv_key_names(rel_path: str, text: str) -> list[tuple[str, str, int]]:
    """Extract only variable names (never values) from a ``.env`` / ``.env.*`` file."""
    if "\x00" in text:
        return []
    safe_path = _safe_evidence_path(rel_path)
    results: list[tuple[str, str, int]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        match = _DOTENV_KEY_LINE.match(line)
        if match is not None:
            results.append((match.group(1), safe_path, line_no))
    return results


def _scan_env_reads_in_text(
    rel_path: str, basename_lower: str, text: str
) -> list[tuple[str, str, int]]:
    """Return ``(var_name, rel_path, line)`` tuples for code env reads and ``.env*`` keys."""
    if _is_dotenv_filename(basename_lower):
        return _scan_dotenv_key_names(rel_path, text)
    if basename_lower.endswith(".py"):
        if "environ" not in text and "getenv" not in text:
            return []
        code = _code_only(basename_lower, text)
        patterns = PYTHON_ENV_READ_PATTERNS
    elif basename_lower.endswith(_SCRIPT_SUFFIXES):
        if "process.env" not in text and "Deno.env" not in text:
            return []
        code = _code_only(basename_lower, text)
        patterns = SCRIPT_ENV_READ_PATTERNS
    else:
        return []

    safe_path = _safe_evidence_path(rel_path)
    results: list[tuple[str, str, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(code):
            name = match.group(1)
            line_no = _line_number_at(code, match.start())
            results.append((name, safe_path, line_no))
    return results


def _parse_pyproject(
    rel_path: str, text: str
) -> tuple[list[str], list[tuple[str, str]]]:
    """Extract ``(extras, script_entries)`` from ``pyproject.toml``."""
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return [], []
    project = data.get("project")
    extras: set[str] = set()
    scripts: list[tuple[str, str]] = []
    if isinstance(project, dict):
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            extras.update(str(k) for k in opt_deps if isinstance(k, str) and k.strip())
        proj_scripts = project.get("scripts")
        if isinstance(proj_scripts, dict):
            for name in sorted(proj_scripts):
                if isinstance(name, str) and name.strip():
                    scripts.append((name.strip(), rel_path))
    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            poetry_extras = poetry.get("extras")
            if isinstance(poetry_extras, dict):
                extras.update(
                    str(k) for k in poetry_extras if isinstance(k, str) and k.strip()
                )
    return sorted(extras), scripts


def _parse_package_json_entrypoints(rel_path: str, text: str) -> list[str]:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    parent = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
    found: list[str] = []

    def _resolve(entry: Any) -> None:
        if not isinstance(entry, str):
            return
        cleaned = entry.strip().removeprefix("./").lstrip("/")
        if not cleaned or ".." in cleaned.split("/"):
            return
        joined = f"{parent}/{cleaned}" if parent else cleaned
        found.append(_safe_evidence_path(joined))

    _resolve(data.get("main"))
    bin_val = data.get("bin")
    if isinstance(bin_val, str):
        _resolve(bin_val)
    elif isinstance(bin_val, dict):
        for val in bin_val.values():
            _resolve(val)
    return found


ENTRY_CHECK_ID = "source.entrypoints"
_ENTRY_CODE_SUFFIXES = (".py", ".sh", *_SCRIPT_SUFFIXES)


def _archive_paths(
    archive: bytes,
    *,
    max_members: int | None = None,
    deadline: float | None = None,
) -> tuple[set[str], set[str]] | None:
    """Every file and folder in the archive, relative to its root, or None when it
    can't be read."""
    files: set[str] = set()
    folders: set[str] = set()
    seen = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            for member in tar:
                seen += 1
                if max_members is not None and seen > max_members:
                    return None
                if (
                    deadline is not None
                    and seen % 256 == 0
                    and time.monotonic() > deadline
                ):
                    return None
                rel_path = _relative_source_path(member.name)
                if not rel_path:
                    continue
                parts = rel_path.split("/")
                folders.update("/".join(parts[:end]) for end in range(1, len(parts)))
                if member.isfile():
                    files.add(rel_path)
                elif member.isdir():
                    folders.add(rel_path)
    except (tarfile.TarError, OSError, EOFError):
        return None
    return files, folders


def _entry(
    status: Literal["pass", "warn", "block"], code: str | None, **fields: Any
) -> SourceFinding:
    return SourceFinding(
        id=ENTRY_CHECK_ID,
        status=status,
        reason_code=code,
        attribution="user_actionable" if status != "pass" else None,
        evidence=((fields["entry"], 1),) if status == "pass" else (),
        fields=fields,
    )


def entry_finding(
    archive: bytes, entry: object, subfolder: str | None = None
) -> SourceFinding | None:
    """Whether the entry file someone picked is a code file in the source, inside the
    agent's folder; None when no entry was picked."""
    from simulate.serializers.harness_job import source_entry

    raw = entry.strip() if isinstance(entry, str) else ""
    if not raw:
        return None
    path = source_entry(raw)
    if not path:
        return _entry("block", "entry_path_invalid", entry=raw[:200])
    folder, folder_valid = _normalize_subfolder(subfolder)
    if folder_valid and folder and not path.startswith(f"{folder}/"):
        return _entry("block", "entry_outside_folder", entry=path, folder=folder)
    paths = _archive_paths(archive)
    if paths is None:
        return _entry("warn", "entry_unverified", entry=path)
    files, folders = paths
    if path in files:
        if not path.lower().endswith(_ENTRY_CODE_SUFFIXES):
            return _entry("warn", "entry_not_code", entry=path)
        return _entry("pass", None, entry=path, options=[path])
    if path in folders:
        return _entry("block", "entry_is_folder", entry=path)
    same_letters = sorted(name for name in files if name.lower() == path.lower())
    return _entry(
        "block",
        "entry_not_found",
        entry=path,
        suggestion=same_letters[0] if same_letters else None,
    )


MANIFEST_CHECK_ID = "source.lifecycle_manifest"
_MANIFEST_MAX_BYTES = 64 * 1024
_PROVIDER_NAMES = {"vapi": "Vapi", "retell": "Retell"}


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases, which a lifecycle manifest never needs, so a
    small file cannot expand into a huge structure."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.composer.ComposerError(
                None, None, "aliases are not allowed", self.peek_event().start_mark
            )
        return super().compose_node(parent, index)


def _manifest_text(archive: bytes, path: str) -> str | None:
    """The repo-root-relative file at ``path``, or None when absent, too big or
    unreadable."""
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            for member in tar:
                if not member.isfile() or _relative_source_path(member.name) != path:
                    continue
                if member.size > _MANIFEST_MAX_BYTES:
                    return None
                handle = tar.extractfile(member)
                return handle.read().decode("utf-8", "ignore") if handle else None
    except (tarfile.TarError, OSError, EOFError):
        return None
    return None


def manifest_finding(
    archive: bytes, manifest: object, connector: str
) -> SourceFinding | None:
    """Whether the lifecycle manifest declares the provider this build is for; None
    when it can't be read or declares no provider."""
    raw = str(manifest or "alk.yaml").strip()
    parts = [part for part in raw.split("/") if part and part != "."]
    built = "retell" if connector == "retell_chat" else connector.lower()
    if (
        raw.startswith("/")
        or ".." in parts
        or not parts
        or built not in _PROVIDER_NAMES
    ):
        return None
    path = "/".join(parts)
    text = _manifest_text(archive, path)
    try:
        data = yaml.load(text, Loader=_NoAliasLoader) if text is not None else None
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return None
    provider = data.get("provider") if isinstance(data, dict) else None
    kind = provider.get("type") if isinstance(provider, dict) else None
    declared = kind.strip().lower() if isinstance(kind, str) else ""
    if not declared:
        return None
    matches = declared == built
    return SourceFinding(
        id=MANIFEST_CHECK_ID,
        status="pass" if matches else "block",
        reason_code=None if matches else "lifecycle_connector_mismatch",
        attribution=None if matches else "user_actionable",
        evidence=((path, 1),),
        fields={"path": path, "declared": declared, "connector": built},
    )


def _manifest_detail(finding: SourceFinding) -> str:
    path = str(finding.fields.get("path") or "alk.yaml")
    declared = str(finding.fields.get("declared") or "")
    built = str(finding.fields.get("connector") or "")
    declared_name = _PROVIDER_NAMES.get(declared, declared)
    built_name = _PROVIDER_NAMES.get(built, built)
    if finding.status == "pass":
        return f"{path} declares a {built_name} agent."
    return (
        f"{path} declares a {declared_name} agent, but this build is for {built_name}."
    )


def inspect_source(
    archive: bytes, *, subfolder: str | None = None, entry: object = None
) -> SourceInspection:
    """Inspect a gzipped source archive statically with zero network calls."""
    started = time.monotonic()

    folder, folder_valid = _normalize_subfolder(subfolder)
    if not folder_valid:
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        return SourceInspection(
            findings=(
                SourceFinding(
                    id="source.subfolder",
                    status="block",
                    reason_code="source_folder_unusable",
                    attribution="user_actionable",
                    evidence=(),
                    fields={"path": str(subfolder or "")[:200]},
                ),
            ),
            languages=frozenset(),
            env_reads={},
            entrypoint_candidates=(),
            python_extras=(),
            elapsed_ms=elapsed_ms,
        )

    total_files = 0
    folder_files = 0
    detected_languages: set[str] = set()
    ancestor_supported_languages: set[str] = set()
    root_supported_manifests: set[str] = set()
    root_unsupported_manifests: dict[str, str] = {}
    root_unsupported_evidence: list[tuple[str, int]] = []
    dockerfile_supported_lang: str | None = None
    dockerfile_unsupported: tuple[str, str, str, int] | None = None
    has_root_node_source = False
    compose_supported_langs: set[str] = set()
    compose_unsupported_labels: dict[str, str] = {}
    compose_unsupported_evidence: list[tuple[str, int]] = []
    has_unclassified_compose_build = False
    unsupported_labels: dict[str, str] = {}
    unsupported_evidence: list[tuple[str, int]] = []
    has_container_manifest = False
    has_compose_manifest = False
    has_bun_manifest = False
    has_node_lockfile = False
    has_scope_manifest = False
    subdir_manifest_dirs: set[str] = set()
    truncated_flags: list[bool] = []

    secret_evidence: list[tuple[str, int]] = []
    env_reads_map: dict[str, list[tuple[str, int]]] = {}
    file_entrypoints: set[str] = set()
    script_entrypoints: dict[str, str] = {}
    package_json_entrypoints: set[str] = set()
    archive_files_in_scope: set[str] = set()

    folder_extras: set[str] = set()
    ancestor_extras: set[str] = set()
    archive_corrupt = False
    files_read = 0
    entry_path = _relative_source_path(entry if isinstance(entry, str) else "")

    def observe_member(rel_path: str, _size: int) -> None:
        nonlocal has_root_node_source
        nonlocal \
            total_files, \
            folder_files, \
            has_container_manifest, \
            has_compose_manifest, \
            has_bun_manifest, \
            has_node_lockfile
        nonlocal has_scope_manifest
        total_files += 1
        basename_lower = rel_path.rsplit("/", 1)[-1].lower()
        if not _in_folder(rel_path, folder):
            rel_parent = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
            is_ancestor = (
                not rel_parent
                or folder == rel_parent
                or (folder is not None and folder.startswith(f"{rel_parent}/"))
            )
            # Track root/ancestor manifests for monorepo subfolders that rely on
            # parent manifests/lockfiles (never sibling folders).
            if is_ancestor:
                if basename_lower in _PYTHON_MANIFESTS or (
                    basename_lower.startswith("requirements")
                    and basename_lower.endswith(".txt")
                ):
                    ancestor_supported_languages.add("python")
                elif basename_lower in _BUN_MANIFESTS:
                    has_bun_manifest = True
                    unsupported_labels.setdefault("bun", "Bun")
                    if len(unsupported_evidence) < MAX_EVIDENCE_ITEMS:
                        unsupported_evidence.append((rel_path, 0))
                elif basename_lower in _NODE_MANIFESTS:
                    if basename_lower in _NODE_LOCKFILES:
                        has_node_lockfile = True
                    ancestor_supported_languages.add("node")
            return
        scoped_path = rel_path[len(folder) + 1 :] if folder else rel_path
        if "/" not in scoped_path and _is_supported_manifest(basename_lower):
            has_scope_manifest = True
        elif not has_scope_manifest:
            candidate_dir = _subfolder_candidate_dir(
                scoped_path, basename_lower, base_folder=folder
            )
            if candidate_dir:
                subdir_manifest_dirs.add(candidate_dir)
        folder_files += 1
        archive_files_in_scope.add(rel_path)

        if basename_lower in _CONTAINER_MANIFESTS:
            has_container_manifest = True
        if basename_lower in _COMPOSE_MANIFESTS:
            has_compose_manifest = True

        # Supported language detection (pinned to ALK_SUPPORTED_LANGUAGES).
        at_scope_root = "/" not in scoped_path
        if (
            basename_lower in _PYTHON_MANIFESTS
            or (
                basename_lower.startswith("requirements")
                and basename_lower.endswith(".txt")
            )
            or basename_lower.endswith(".py")
        ):
            detected_languages.add("python")
            if at_scope_root and (
                basename_lower in _PYTHON_MANIFESTS
                or (
                    basename_lower.startswith("requirements")
                    and basename_lower.endswith(".txt")
                )
            ):
                root_supported_manifests.add("python")
        elif basename_lower in _BUN_MANIFESTS:
            has_bun_manifest = True
            detected_languages.add("bun")
            unsupported_labels["bun"] = "Bun"
            if len(unsupported_evidence) < MAX_EVIDENCE_ITEMS:
                unsupported_evidence.append((rel_path, 0))
        elif basename_lower in _NODE_MANIFESTS or basename_lower.endswith(
            _SCRIPT_SUFFIXES
        ):
            if basename_lower in _NODE_LOCKFILES:
                has_node_lockfile = True
            detected_languages.add("node")
            if at_scope_root and basename_lower in _NODE_MANIFESTS:
                root_supported_manifests.add("node")
            if _is_root_node_source(scoped_path, basename_lower):
                has_root_node_source = True
        elif at_scope_root and basename_lower == "tsconfig.json":
            detected_languages.add("node")
            has_root_node_source = True
        else:
            unsupported = _UNSUPPORTED_MANIFESTS.get(basename_lower)
            is_unsupported_manifest = unsupported is not None
            if unsupported is None:
                for suffix, info in _UNSUPPORTED_SUFFIXES.items():
                    if basename_lower.endswith(suffix):
                        unsupported = info
                        if suffix in (".csproj", ".sln"):
                            is_unsupported_manifest = True
                        break
            if unsupported is not None:
                lang_key, lang_label = unsupported
                detected_languages.add(lang_key)
                unsupported_labels.setdefault(lang_key, lang_label)
                ev_item = (_safe_evidence_path(rel_path), 1)
                if len(unsupported_evidence) < MAX_EVIDENCE_ITEMS:
                    unsupported_evidence.append(ev_item)
                if at_scope_root and is_unsupported_manifest:
                    root_unsupported_manifests.setdefault(lang_key, lang_label)
                    if len(root_unsupported_evidence) < MAX_EVIDENCE_ITEMS:
                        root_unsupported_evidence.append(ev_item)

        # Entrypoint filename candidates inside the agent folder.
        if not _is_test_or_doc_path(rel_path):
            if _PYTHON_ENTRYPOINT_NAME.match(basename_lower):
                file_entrypoints.add(_safe_evidence_path(rel_path))
            elif _SCRIPT_ENTRYPOINT_NAME.match(basename_lower):
                depth = rel_path.count("/") - (folder.count("/") + 1 if folder else 0)
                if depth <= 1:
                    file_entrypoints.add(_safe_evidence_path(rel_path))

    try:
        for rel_path, text in _source_texts(
            archive,
            folder,
            relative=True,
            extra_suffixes=_INSPECTION_EXTRA_SUFFIXES,
            extra_names=_INSPECTION_EXTRA_NAMES,
            include_name=_is_dotenv_filename,
            member_observer=observe_member,
            max_elapsed_seconds=DEFAULT_TIME_BUDGET_SECONDS,
            truncated_out=truncated_flags,
        ):
            files_read += 1
            basename_lower = rel_path.rsplit("/", 1)[-1].lower()
            in_target_folder = _in_folder(rel_path, folder)

            # 1. Committed secrets scan (D7) — scan files in reach, skipping
            # lockfiles and files omitted by ALK's _sensitive_file.
            if (
                len(secret_evidence) < MAX_EVIDENCE_ITEMS
                and not _is_lockfile(basename_lower)
                and not _is_alk_sensitive_file(basename_lower)
            ):
                for hit in _scan_secrets_in_text(rel_path, text):
                    if hit not in secret_evidence:
                        secret_evidence.append(hit)
                        if len(secret_evidence) >= MAX_EVIDENCE_ITEMS:
                            break

            # 2. General env-var reads scan (skipping sample/doc/test paths so
            # preflight warnings stay aligned with agent credential detection).
            if not _is_test_file_name(basename_lower) and _is_agent_key_source(
                rel_path, folder, entry_path
            ):
                for var_name, ev_path, line_no in _scan_env_reads_in_text(
                    rel_path, basename_lower, text
                ):
                    locations = env_reads_map.setdefault(var_name, [])
                    loc = (ev_path, line_no)
                    if loc not in locations and len(locations) < MAX_EVIDENCE_ITEMS:
                        locations.append(loc)

            # 3. pyproject.toml extras & [project.scripts].
            if basename_lower == "pyproject.toml":
                extras, scripts = _parse_pyproject(rel_path, text)
                if in_target_folder:
                    folder_extras.update(extras)
                    for script_name, src_path in scripts:
                        script_entrypoints.setdefault(
                            script_name, _safe_evidence_path(src_path)
                        )
                else:
                    ancestor_extras.update(extras)

            # 4. package.json entrypoints.
            if basename_lower == "package.json" and in_target_folder:
                for ep in _parse_package_json_entrypoints(rel_path, text):
                    package_json_entrypoints.add(ep)

            # 5. Python __main__ guard entrypoint detection.
            if (
                in_target_folder
                and basename_lower.endswith(".py")
                and not _is_test_or_doc_path(rel_path)
                and "__main__" in text
                and _PYTHON_MAIN_GUARD.search(text)
            ):
                file_entrypoints.add(_safe_evidence_path(rel_path))

            # 6. Root Dockerfile and Compose language signals.
            if in_target_folder:
                scoped_rel = rel_path[len(folder) + 1 :] if folder else rel_path
                if "/" not in scoped_rel and basename_lower == "dockerfile":
                    df_sup, df_unsup, df_line = _inspect_dockerfile_language(text)
                    if df_sup is not None:
                        dockerfile_supported_lang = df_sup
                    elif df_unsup is not None:
                        dockerfile_unsupported = (
                            df_unsup[0],
                            df_unsup[1],
                            _safe_evidence_path(rel_path),
                            df_line,
                        )
                elif "/" not in scoped_rel and basename_lower in _COMPOSE_MANIFESTS:
                    c_sup, c_unsup, c_unclassified = _inspect_compose_languages(text)
                    compose_supported_langs.update(c_sup)
                    if c_unclassified:
                        has_unclassified_compose_build = True
                    for c_key, c_label in c_unsup.items():
                        compose_unsupported_labels.setdefault(c_key, c_label)
                        ev_item = (_safe_evidence_path(rel_path), 1)
                        if (
                            ev_item not in compose_unsupported_evidence
                            and len(compose_unsupported_evidence) < MAX_EVIDENCE_ITEMS
                        ):
                            compose_unsupported_evidence.append(ev_item)
    except (tarfile.TarError, OSError, EOFError):
        archive_corrupt = True

    truncated = bool(truncated_flags)
    if not archive_corrupt and not truncated and not detected_languages:
        # Code the scan only set aside is not missing: the sandbox reads it.
        truncated = holds_set_aside_source(archive, folder)
    findings: list[SourceFinding] = []

    # Check 1: source.subfolder — never emit an absence blocker if the scan was truncated.
    if archive_corrupt or (
        not truncated and (total_files == 0 or (folder and folder_files == 0))
    ):
        findings.append(
            SourceFinding(
                id="source.subfolder",
                status="block",
                reason_code="source_folder_unusable",
                attribution="user_actionable",
                evidence=(),
                fields={"path": folder or ""},
            )
        )
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        return SourceInspection(
            findings=tuple(findings),
            languages=frozenset(detected_languages),
            env_reads={k: tuple(v) for k, v in sorted(env_reads_map.items())},
            entrypoint_candidates=(),
            python_extras=tuple(sorted(folder_extras or ancestor_extras)),
            elapsed_ms=elapsed_ms,
        )

    findings.append(
        SourceFinding(
            id="source.subfolder",
            status="pass",
            reason_code=None,
            attribution=None,
            evidence=(),
            fields={"path": folder or ""},
        )
    )

    # Check 2: source.language (pinned to ALK_SUPPORTED_LANGUAGES).
    # Never emit an absence blocker on a truncated scan or on a subfolder backed
    # by an ancestor manifest. Primary root manifests, Dockerfile final FROM,
    # Compose service images/commands, and an explicit picked entry determine
    # the language so stray helper scripts or Compose files without a supported
    # runtime do not mask an unsupported Java/Go/Rust/etc. repository.
    existing_pkg_entries = {
        ep for ep in package_json_entrypoints if ep in archive_files_in_scope
    }
    if (
        not truncated
        and package_json_entrypoints
        and len(existing_pkg_entries) < len(package_json_entrypoints)
    ):
        fallback_deadline = max(
            started + DEFAULT_TIME_BUDGET_SECONDS,
            time.monotonic() + 0.25,
        )
        archive_index = _archive_paths(
            archive,
            max_members=10_000,
            deadline=fallback_deadline,
        )
        if archive_index is not None:
            raw_files, _raw_folders = archive_index
            existing_pkg_entries.update(
                ep
                for ep in package_json_entrypoints
                if ep in raw_files and _in_folder(ep, folder)
            )
    supported_found = set(detected_languages & ALK_SUPPORTED_LANGUAGES)
    if (
        has_bun_manifest
        and not has_node_lockfile
        and "python" not in detected_languages
    ):
        supported_found.discard("node")
        root_supported_manifests.discard("node")

    entry_supported_lang: str | None = None
    if entry_path:
        entry_lower = entry_path.lower()
        if entry_lower.endswith(".py"):
            entry_supported_lang = "python"
        elif entry_lower.endswith(_SCRIPT_SUFFIXES):
            entry_supported_lang = "node"

    explicit_supported: set[str] = set()
    if entry_supported_lang:
        explicit_supported.add(entry_supported_lang)
    explicit_supported.update(compose_supported_langs)
    if dockerfile_supported_lang:
        explicit_supported.add(dockerfile_supported_lang)
    if "python" in root_supported_manifests:
        explicit_supported.add("python")
    if "node" in root_supported_manifests and (
        has_node_lockfile
        or (
            dockerfile_unsupported is None
            and (
                not root_unsupported_manifests
                or bool(existing_pkg_entries)
                or has_root_node_source
            )
        )
    ):
        explicit_supported.add("node")
    if (
        folder
        and ancestor_supported_languages
        and dockerfile_unsupported is None
        and not root_unsupported_manifests
    ):
        ancestor_allowed = ancestor_supported_languages & ALK_SUPPORTED_LANGUAGES
        if unsupported_labels:
            ancestor_allowed &= detected_languages
        explicit_supported.update(ancestor_allowed)

    primary_unsupported_labels: dict[str, str] = {}
    primary_unsupported_evidence: list[tuple[str, int]] = []
    if dockerfile_unsupported is not None:
        df_key, df_label, df_path, df_line = dockerfile_unsupported
        primary_unsupported_labels[df_key] = df_label
        primary_unsupported_evidence.append((df_path, df_line))
        detected_languages.add(df_key)
    elif root_unsupported_manifests:
        primary_unsupported_labels = dict(root_unsupported_manifests)
        primary_unsupported_evidence = list(root_unsupported_evidence)
    elif compose_unsupported_labels and not (
        has_unclassified_compose_build and (supported_found or subdir_manifest_dirs)
    ):
        primary_unsupported_labels = dict(compose_unsupported_labels)
        primary_unsupported_evidence = list(compose_unsupported_evidence)
        detected_languages.update(compose_unsupported_labels)

    if truncated:
        findings.append(
            SourceFinding(
                id="source.language",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"languages": sorted(supported_found)},
            )
        )
    elif explicit_supported:
        findings.append(
            SourceFinding(
                id="source.language",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"languages": sorted(explicit_supported | supported_found)},
            )
        )
    elif primary_unsupported_labels and not has_scope_manifest and subdir_manifest_dirs:
        findings.append(
            SourceFinding(
                id="source.subfolder",
                status="block",
                reason_code="source_folder_unusable",
                attribution="user_actionable",
                evidence=(),
                fields={"path": folder or ""},
            )
        )
        findings = [findings[-1]]
    elif primary_unsupported_labels:
        primary_key = sorted(primary_unsupported_labels)[0]
        primary_label = primary_unsupported_labels[primary_key]
        findings.append(
            SourceFinding(
                id="source.language",
                status="block",
                reason_code="language_unsupported",
                attribution="outside_scope",
                evidence=tuple(primary_unsupported_evidence[:MAX_EVIDENCE_ITEMS]),
                fields={
                    "language": primary_label,
                    "languages": sorted(detected_languages),
                },
            )
        )
    elif supported_found:
        findings.append(
            SourceFinding(
                id="source.language",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"languages": sorted(supported_found)},
            )
        )
    elif has_compose_manifest and not primary_unsupported_labels:
        findings.append(
            SourceFinding(
                id="source.language",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"languages": sorted(supported_found)},
            )
        )
    elif unsupported_labels:
        primary_key = sorted(unsupported_labels)[0]
        primary_label = unsupported_labels[primary_key]
        findings.append(
            SourceFinding(
                id="source.language",
                status="block",
                reason_code="language_unsupported",
                attribution="outside_scope",
                evidence=tuple(unsupported_evidence[:MAX_EVIDENCE_ITEMS]),
                fields={
                    "language": primary_label,
                    "languages": sorted(detected_languages),
                },
            )
        )
    elif has_container_manifest or (folder and ancestor_supported_languages):
        findings.append(
            SourceFinding(
                id="source.language",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"languages": sorted(ancestor_supported_languages)},
            )
        )
    else:
        findings.append(
            SourceFinding(
                id="source.subfolder",
                status="block",
                reason_code="source_folder_unusable",
                attribution="user_actionable",
                evidence=(),
                fields={"path": folder or ""},
            )
        )
        # Replace the earlier passing subfolder finding with the blocking one.
        findings = [findings[-1]]

    # Check 3: source.secret_in_repo (D7)
    if secret_evidence:
        first_path, first_line = secret_evidence[0]
        findings.append(
            SourceFinding(
                id="source.secret_in_repo",
                status="block",
                reason_code="secret_in_repo",
                attribution="user_actionable",
                evidence=tuple(secret_evidence[:MAX_EVIDENCE_ITEMS]),
                fields={"path": first_path, "line": first_line},
            )
        )
    else:
        findings.append(
            SourceFinding(
                id="source.secret_in_repo",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={},
            )
        )

    # Check 4: source.env_reads (warn)
    non_ignored_env = {
        name: locs
        for name, locs in sorted(env_reads_map.items())
        if name not in _IGNORED_WARNING_ENV_VARS
        and name not in _HARNESS_PROVIDED_ENV_VARS
        and not is_never_requested_environment_name(name)
    }
    if non_ignored_env:
        env_evidence: list[tuple[str, int]] = []
        for locs in non_ignored_env.values():
            for loc in locs:
                if loc not in env_evidence:
                    env_evidence.append(loc)
                    if len(env_evidence) >= MAX_EVIDENCE_ITEMS:
                        break
            if len(env_evidence) >= MAX_EVIDENCE_ITEMS:
                break
        findings.append(
            SourceFinding(
                id="source.env_reads",
                status="warn",
                reason_code="env_vars_detected",
                attribution=None,
                evidence=tuple(env_evidence),
                fields={"names": sorted(non_ignored_env)},
            )
        )
    else:
        findings.append(
            SourceFinding(
                id="source.env_reads",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={},
            )
        )

    # Check 5: source.entrypoints (warn when >1 candidate)
    pkg_entrypoint_candidates = {
        ep
        for ep in existing_pkg_entries
        if not any(
            part.lower() in _SUBFOLDER_CANDIDATE_SKIP_DIRS
            for part in (
                ep[len(folder) + 1 :] if folder and ep.startswith(f"{folder}/") else ep
            ).split("/")[:-1]
        )
    }
    all_candidates = sorted(
        file_entrypoints | pkg_entrypoint_candidates | set(script_entrypoints)
    )[:MAX_CANDIDATES]
    picked = entry_finding(archive, entry, subfolder)
    if picked is not None:
        findings.append(picked)
    elif len(all_candidates) > 1:
        ep_evidence: list[tuple[str, int]] = []
        for candidate in all_candidates:
            ev_path = script_entrypoints.get(candidate, candidate)
            loc = (ev_path, 1)
            if loc not in ep_evidence:
                ep_evidence.append(loc)
                if len(ep_evidence) >= MAX_EVIDENCE_ITEMS:
                    break
        findings.append(
            SourceFinding(
                id="source.entrypoints",
                status="warn",
                reason_code="entrypoint_ambiguous",
                attribution="user_actionable",
                evidence=tuple(ep_evidence),
                fields={"options": all_candidates},
            )
        )
    else:
        findings.append(
            SourceFinding(
                id="source.entrypoints",
                status="pass",
                reason_code=None,
                attribution=None,
                evidence=(),
                fields={"options": all_candidates},
            )
        )

    python_extras = tuple(sorted(folder_extras or ancestor_extras))
    subfolder_candidates = (
        tuple(_prune_nested_candidates(subdir_manifest_dirs, limit=MAX_CANDIDATES))
        if not has_scope_manifest and subdir_manifest_dirs
        else ()
    )
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    return SourceInspection(
        findings=tuple(findings),
        languages=frozenset(detected_languages),
        env_reads={k: tuple(v) for k, v in sorted(env_reads_map.items())},
        entrypoint_candidates=tuple(all_candidates),
        python_extras=python_extras,
        elapsed_ms=elapsed_ms,
        subfolder_candidates=subfolder_candidates,
        files_read=files_read,
    )


def blocker_error_message(finding: SourceFinding) -> str:
    """Platform-owned copy (C4) for a blocking ``SourceFinding``."""
    code = finding.reason_code or ""
    if code == "language_unsupported":
        language = str(finding.fields.get("language") or "unsupported")
        return (
            f"We can build Python and Node.js agents; this repo is {language}. "
            "Changing the repo won't fix this today."
        )
    if code == "secret_in_repo":
        path = str(finding.fields.get("path") or "your repository")
        line = finding.fields.get("line")
        loc = f"{path}:{line}" if line else path
        return (
            f"A secret-looking value is committed at {loc}. "
            "Remove it and rotate the key."
        )
    if code == "source_folder_unusable":
        return "The folder you picked doesn't contain an agent we can build."
    if code.startswith("entry_"):
        return _entry_detail(finding)
    return "Your repository couldn't be prepared for building."


def blocker_error(finding: SourceFinding) -> HostedHarnessError:
    """Turn a blocking ``SourceFinding`` into the 422 ``HostedHarnessError`` raised by
    scan and submit gates."""
    from simulate.services.hosted_harness import HostedHarnessError

    return HostedHarnessError(
        finding.reason_code or "source_folder_unusable",
        blocker_error_message(finding),
        status_code=422,
        details={
            "attribution": finding.attribution,
            "reason_code": finding.reason_code,
            "evidence": [
                {"path": path, "line": line} for path, line in finding.evidence
            ],
        },
    )


def _entry_detail(finding: SourceFinding) -> str:
    """What a picked entry file's check found, in the person's words."""
    code = finding.reason_code or ""
    entry = str(finding.fields.get("entry") or "")
    if code == "entry_path_invalid":
        return (
            f"The entry file path {entry} can't be used. Give it relative to the top "
            "of the folder, like src/server.ts, with no leading / or .. folder, using "
            "only letters, numbers, dots, dashes and underscores."
        )
    if code == "entry_outside_folder":
        folder = str(finding.fields.get("folder") or "")
        return f"{entry} is outside the agent's folder, {folder}/."
    if code == "entry_is_folder":
        return f"{entry} is a folder, not a file."
    if code == "entry_not_found":
        suggestion = finding.fields.get("suggestion")
        found = f" Did you mean {suggestion}?" if suggestion else ""
        return f"We can't find {entry} in the source.{found}"
    if code == "entry_not_code":
        return (
            f"{entry} isn't a Python, JavaScript, TypeScript or shell file, "
            "so it may not start the agent."
        )
    if code == "entry_unverified":
        return f"We couldn't read the source to check {entry}."
    return f"The agent starts from {entry}."


_ENTRY_FIXES = {
    "entry_path_invalid": "Pick the entry file from the list.",
    "entry_outside_folder": "Pick a file inside the agent's folder.",
    "entry_is_folder": "Pick the file inside it that starts the agent.",
    "entry_not_found": "Pick the entry file from the list, or upload a version that has it.",
    "entry_not_code": "Check this is the file that starts the agent.",
}


def finding_to_preflight_check(finding: SourceFinding) -> dict[str, Any]:
    """Convert a ``SourceFinding`` into a preflight ``checks[]`` entry."""
    labels = {
        "source.subfolder": "Source folder",
        "source.language": "Supported language",
        "source.secret_in_repo": "No committed secrets",
        "source.env_reads": "Environment variables read by code",
        "source.entrypoints": "Agent entrypoint",
        MANIFEST_CHECK_ID: "Lifecycle manifest",
    }
    label = labels.get(finding.id, finding.id)
    fix: str | None = None
    if finding.id == ENTRY_CHECK_ID and "entry" in finding.fields:
        detail = _entry_detail(finding)
        fix = _ENTRY_FIXES.get(finding.reason_code or "")
    elif finding.id == MANIFEST_CHECK_ID:
        detail = _manifest_detail(finding)
        if finding.status == "block":
            fix = (
                "Build for the platform the manifest declares, or change its "
                "provider.type."
            )
    elif finding.status == "block":
        detail = blocker_error_message(finding)
        if finding.reason_code == "secret_in_repo":
            fix = "Remove the committed secret from the repository and rotate the key."
        elif finding.reason_code == "source_folder_unusable":
            fix = "Choose a folder containing a Python or Node.js agent, or use the repository root."
    elif finding.status == "warn":
        if finding.id == "source.env_reads":
            names = [str(n) for n in (finding.fields.get("names") or [])]
            shown = ", ".join(names[:8])
            suffix = f" (+{len(names) - 8} more)" if len(names) > 8 else ""
            detail = f"Code reads environment variables: {shown}{suffix}"
        elif finding.id == "source.entrypoints":
            options = [str(o) for o in (finding.fields.get("options") or [])]
            detail = (
                "We found more than one way to start your agent: "
                + ", ".join(options)
                + "."
            )
            fix = "Choose an entrypoint before starting the build."
        else:
            detail = "Static source warning"
    else:
        if finding.id == "source.language":
            langs = [str(lang) for lang in (finding.fields.get("languages") or [])]
            detail = (
                f"Detected {', '.join(langs)}"
                if langs
                else "Supported language check passed"
            )
        elif finding.id == "source.secret_in_repo":
            detail = "No committed secrets detected"
        elif finding.id == "source.env_reads":
            detail = "No extra environment variables detected"
        elif finding.id == "source.entrypoints":
            detail = "Entrypoint check passed"
        else:
            detail = "Source folder is usable"

    item: dict[str, Any] = {
        "id": finding.id,
        "label": label,
        "status": finding.status,
        "detail": detail,
        "missing": [],
        "fix": fix,
    }
    if finding.reason_code:
        item["reason_code"] = finding.reason_code
    if finding.attribution is not None:
        item["attribution"] = finding.attribution
    if finding.evidence:
        item["evidence"] = [
            {"path": path, "line": line} for path, line in finding.evidence
        ]
    return item


__all__ = [
    "ALK_SENSITIVE_FILENAMES",
    "ALK_SENSITIVE_SUFFIXES",
    "ALK_SUPPORTED_LANGUAGES",
    "ENV_READ_PATTERNS",
    "PYTHON_ENV_READ_PATTERNS",
    "SCRIPT_ENV_READ_PATTERNS",
    "SECRET_CONTENT_PATTERNS",
    "SECRET_CONTENT_STR_PATTERNS",
    "SourceFinding",
    "SourceInspection",
    "blocker_error",
    "blocker_error_message",
    "entry_finding",
    "manifest_finding",
    "finding_to_preflight_check",
    "inspect_source",
]
