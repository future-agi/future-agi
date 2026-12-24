from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import posixpath
import re
import selectors
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as CompressionError

import structlog

tomllib: Any
try:
    import tomllib as _tomllib

    tomllib = _tomllib
except ModuleNotFoundError:
    try:
        import tomli as _tomli

        tomllib = _tomli
    except ModuleNotFoundError:
        tomllib = None

yaml: Any
try:
    import yaml as _yaml

    yaml = _yaml
except ModuleNotFoundError:
    yaml = None

logger = structlog.get_logger(__name__)


class PrebuildGateIssue(TypedDict):
    code: str
    message: str
    fix_suggestion: str
    evidence: list[Any]


class PrebuildSourceStats(TypedDict):
    total_files: int
    total_bytes: int
    code_or_config_files: int
    skipped_oversized_files: int
    subfolder: str


class PrebuildMissingEnvPrompt(TypedDict):
    required: list[str]
    either_or_groups: list[list[str]]
    optional: list[str]
    all_required: list[str]
    all_optional: list[str]
    missing_required: list[str]
    unsatisfied_groups: list[list[str]]


class PrebuildComputeSaved(TypedDict):
    sandbox_skipped: bool
    sandbox_seconds: float
    estimated_credits: float


class PrebuildGateResult(TypedDict, total=False):
    verdict: str
    should_start_sandbox: bool
    archive_inspected: bool
    agent_found: bool
    picked_entry_exists: bool
    agent_confidence: str
    has_llm_or_agent_signals: bool
    structural_negative_reason: str
    borderline_agent: bool
    entrypoints: list[str]
    framework: str
    framework_version: str | None
    secondary_frameworks: list[str]
    tools: list[dict[str, Any]]
    tool_names: list[str]
    prompt: dict[str, Any]
    env_vars: dict[str, Any]
    run_mode: str
    install_command: str
    install_family: str
    start_command: str
    run_mode_details: dict[str, Any]
    warnings: list[PrebuildGateIssue]
    blocks: list[PrebuildGateIssue]
    info_notes: list[PrebuildGateIssue]
    missing_env_prompt: PrebuildMissingEnvPrompt
    confidence: dict[str, Any]
    evidence: list[Any]
    agents: list[Any]
    suggested_subfolders: list[str]
    truncated: bool
    source_stats: PrebuildSourceStats
    estimated_compute_saved: PrebuildComputeSaved
    elapsed_ms: float
    llm_fallback: Any
    llm_usage: Any


_ANALYZER_FAULT_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    AttributeError,
    LookupError,
    ArithmeticError,
    RecursionError,
    SyntaxError,
    UnicodeError,
)
_ALK_SUBPROCESS_TIMEOUT_SECONDS = 30.0
_ALK_SUBPROCESS_MAX_STDOUT_BYTES = 4 * 1024 * 1024
_ALK_SUBPROCESS_MAX_STDERR_BYTES = 4096
_ALK_SUBPROCESS_GUARD_ENV = "_FA_PREBUILD_SUBPROCESS"
_ALK_RUNNER_CANDIDATE_PATHS = ("/opt/alk-venv/bin/python",)
_ARCHIVE_READ_CHUNK_BYTES = 64 * 1024
_CANDIDATE_SUBFOLDER_MARKERS = frozenset(
    {"pyproject.toml", "requirements.txt", "package.json", "langgraph.json"}
)
_ALK_SUBPROCESS_SCRIPT = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from fi.alk.harness.static_analyzer import analyze_target\n"
    "req = json.loads(sys.stdin.read())\n"
    "res = analyze_target(\n"
    "    Path(req['target_dir']),\n"
    "    repo_root=Path(req['repo_root']),\n"
    "    subfolder=str(req.get('subfolder') or ''),\n"
    "    use_llm_fallback=bool(req.get('use_llm_fallback')),\n"
    "    llm_model=req.get('llm_model'),\n"
    ")\n"
    "sys.stdout.write(json.dumps(res if isinstance(res, dict) else {}))\n"
)

PREBUILD_MAX_FILES = 20_000
PREBUILD_MAX_BYTES = 256 * 1024 * 1024
PREBUILD_MAX_FILE_BYTES = 2 * 1024 * 1024
PREBUILD_ESTIMATED_SANDBOX_SECONDS = 45.0
PREBUILD_ESTIMATED_CREDITS_SAVED = 0.05

PREBUILD_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        ".nuxt",
        "dist",
        "build",
        "target",
        ".tox",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "__MACOSX",
        "site-packages",
    }
)
# Skipped names that can still hold an agent's own source: on their own they never
# make a source empty, and the sandbox decides instead.
_SOURCE_LIKE_SKIP_DIRS = frozenset({"target", "site-packages"})

_ENV_TEMPLATE_NAMES = frozenset(
    {".env.example", ".env.sample", ".env.template", ".env.dist"}
)

_CODE_AND_CONFIG_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".mts",
        ".cts",
        ".json",
        ".jsonc",
        ".toml",
        ".yaml",
        ".yml",
        ".cfg",
        ".ini",
        ".sh",
        ".bash",
        ".zsh",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".rb",
        ".php",
        ".cs",
        ".swift",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".tf",
        ".hcl",
        ".sql",
        ".ipynb",
        ".txt",
        ".j2",
    }
)

_CODE_AND_CONFIG_NAMES = frozenset(
    {
        "dockerfile",
        "makefile",
        "justfile",
        "procfile",
        "pipfile",
        "gemfile",
        "rakefile",
        "cmakelists.txt",
        "cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "composer.json",
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
    }
)

_PY_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "pipfile",
        "setup.py",
        "setup.cfg",
        "environment.yml",
        "environment.yaml",
    }
)
_JS_MANIFEST_NAMES = frozenset({"package.json"})
_PY_LOCKFILES = frozenset({"uv.lock", "poetry.lock", "pipfile.lock"})
_JS_LOCKFILES = frozenset(
    {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"}
)
_ALL_LOCKFILES = _PY_LOCKFILES | _JS_LOCKFILES

_COMPOSE_EXTERNAL_IMAGE_RE = re.compile(
    r"(?:postgres|pgvector|postgis|redis|valkey|mongo|mongodb|mysql|mariadb|"
    r"qdrant|milvus|weaviate|neo4j|falkordb|chroma|chromadb|elasticsearch|"
    r"opensearch|rabbitmq|kafka|redpanda|temporal|minio|clickhouse|supabase|"
    r"ollama|vllm|localstack|milvusdb|etcd)",
    re.IGNORECASE,
)

_COMPOSE_PROXY_RE = re.compile(
    r"(?:^|[\s/:_-])(?:caddy|nginx|traefik|haproxy|envoy|alloy|prometheus|grafana)(?:$|[\s/:_-])",
    re.IGNORECASE,
)

_DOCKERFILE_HEAVY_APT_RE = re.compile(
    r"apt-get\s+install[^\n]*(?:chromium|playwright|xvfb|x11vnc|xdotool|"
    r"tesseract|libreoffice|cuda|nvidia)",
    re.IGNORECASE,
)

_DOCKERFILE_BROWSER_RE = re.compile(
    r"(?:playwright|puppeteer|chromium|browser-use|patchright|xvfb|xdotool|x11vnc)",
    re.IGNORECASE,
)

_EXTERNAL_DB_PACKAGES = frozenset(
    {
        "psycopg",
        "psycopg2",
        "psycopg2-binary",
        "asyncpg",
        "pg",
        "@mastra/pg",
        "@prisma/client",
        "prisma",
        "pymongo",
        "motor",
        "mongoose",
        "mongodb",
        "neo4j",
        "qdrant-client",
        "@qdrant/js-client-rest",
        "pymilvus",
        "weaviate-client",
        "weaviate-ts-client",
        "falkordb",
        "temporalio",
        "pgvector",
        "celery",
        "arq",
        "mysqlclient",
        "pymysql",
        "aiomysql",
        "elasticsearch",
        "@elastic/elasticsearch",
        "pinecone",
        "pinecone-client",
        "@pinecone-database/pinecone",
    }
)

_EXTERNAL_DB_REQUIRED_ENVS = frozenset(
    {
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_URI",
        "POSTGRES_HOST",
        "MONGODB_URI",
        "MONGO_URL",
        "QDRANT_URL",
        "NEO4J_URI",
        "FALKORDB_HOST",
        "ELASTICSEARCH_URL",
        "PINECONE_API_KEY",
        "TEMPORAL_ADDRESS",
    }
)

_BROWSER_DESKTOP_PACKAGES = frozenset(
    {
        "playwright",
        "playwright-core",
        "puppeteer",
        "puppeteer-core",
        "selenium",
        "browser-use",
        "patchright",
        "electron",
        "pyautogui",
        "pynput",
        "computer-use",
        "stagehand",
        "@browserbasehq/stagehand",
        "browserbase",
        "@browserbasehq/sdk",
    }
)

_HEAVY_GPU_PACKAGES = frozenset(
    {
        "torch",
        "torchvision",
        "torchaudio",
        "tensorflow",
        "vllm",
        "llama-cpp-python",
        "flash-attn",
        "bitsandbytes",
        "deepspeed",
        "triton",
        "onnxruntime-gpu",
        "faiss-gpu",
        "xformers",
        "sglang",
        "mlx",
        "mlx-lm",
    }
)

_SERVERLESS_EDGE_PACKAGES = frozenset({"modal"})
_ELECTRON_DEV_PACKAGES = frozenset(
    {"electron", "electron-builder", "electron-forge", "@electron-forge/cli"}
)
_SQLITE_PACKAGES = frozenset(
    {"better-sqlite3", "sqlite3", "libsql", "@libsql/client", "aiosqlite"}
)
_OAUTH_FILE_PACKAGES = frozenset({"google-auth-oauthlib"})

_LLM_AGENT_SDK_PACKAGES = frozenset(
    {
        "openai",
        "anthropic",
        "google-genai",
        "google-generativeai",
        "@google/genai",
        "@google/generative-ai",
        "@anthropic-ai/sdk",
        "@anthropic-ai/claude-agent-sdk",
        "@anthropic-ai/claude-code",
        "claude-agent-sdk",
        "claude-code-sdk",
        "litellm",
        "langchain",
        "langchain-core",
        "langchain-openai",
        "langchain-anthropic",
        "langgraph",
        "@langchain/core",
        "@langchain/langgraph",
        "@langchain/openai",
        "@langchain/anthropic",
        "llama-index",
        "llama-index-core",
        "llamaindex",
        "autogen",
        "pyautogen",
        "ag2",
        "autogen-agentchat",
        "crewai",
        "mastra",
        "@mastra/core",
        "ai",
        "@ai-sdk/openai",
        "@ai-sdk/anthropic",
        "@ai-sdk/google",
        "vapi-server-sdk",
        "@vapi-ai/web",
        "@vapi-ai/server-sdk",
        "retell-sdk",
        "livekit-agents",
        "@livekit/agents",
        "pipecat-ai",
        "pydantic-ai",
        "smolagents",
        "agno",
        "phidata",
        "strands-agents",
        "openai-agents",
        "@openai/agents",
        "groq",
        "groq-sdk",
        "cohere",
        "mistralai",
        "google-adk",
        "browser-use",
        "dspy",
        "dspy-ai",
        "semantic-kernel",
        "haystack-ai",
        "mem0ai",
        "vllm",
        "transformers",
        "trl",
        "ray",
        "ollama",
        "together",
        "fireworks-ai",
        "langchain-aws",
        "langchain-ollama",
        "langchain-groq",
        "langchain-mistralai",
        "langchain-cohere",
        "langchain-together",
        "langchain-fireworks",
        "@ai-sdk/bedrock",
        "@ai-sdk/mistral",
        "@ai-sdk/groq",
        "@ai-sdk/cohere",
        "@ai-sdk/togetherai",
        "@ai-sdk/fireworks",
    }
)

_CODE_LOCAL_SVC_RE = re.compile(
    r"(?:localhost|127\.0\.0\.1):(?:6333|7474|7687|27017|5432|9200)|"
    r"\bfalkordb\b|\bQdrantClient\b|bolt://",
    re.IGNORECASE,
)

_CODE_BROWSER_RE = re.compile(
    r"(?:from\s+playwright|import\s+playwright|from\s+browser_use|import\s+browser_use|"
    r"@browserbasehq/stagehand|new\s+Stagehand\b|--remote-debugging-port|"
    r"chromium\.launch|puppeteer\.launch|@playwright/mcp)",
    re.IGNORECASE,
)

_CODE_OAUTH_RE = re.compile(
    r"(?:InstalledAppFlow|google_auth_oauthlib)",
)

_CODE_MODAL_RE = re.compile(
    r"(?:^\s*(?:import\s+modal\b|from\s+modal\s+import)|modal\.App\()",
    re.MULTILINE,
)

_CODE_LLM_IMPORT_RE = re.compile(
    r"(?:^\s*(?:from|import)\s+(?:openai|anthropic|google\.genai|google\.generativeai|"
    r"litellm|langchain|langgraph|llama_index|autogen|crewai|pydantic_ai|smolagents|"
    r"agno|strands|pipecat|livekit|groq|mistralai|cohere|agents|claude_agent_sdk|"
    r"claude_code_sdk|browser_use|dspy|vllm|transformers|ray|ollama|together|fireworks)\b|"
    r"(?:from|require\()\s*['\"](?:openai|@anthropic-ai/|@openai/agents|@langchain/|"
    r"@mastra/|@google/genai|ai|@ai-sdk/|@livekit/|@vapi-ai/|retell-sdk|llamaindex|"
    r"groq-sdk|ollama|together-ai)[^'\"]*['\"]|"
    r"beta\.agents\.sessions|claude\s+(?:-p|--print|--output-format)|RealtimeClient|"
    r"bedrock-runtime|bedrock-agent|\[\"claude\"|spawn\(['\"]claude['\"])",
    re.MULTILINE,
)

_GIT_URL_DEP_RE = re.compile(r"(?:git\+https?://|git\+ssh://|@\s*git\+)", re.IGNORECASE)
_REQ_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_WORKSPACE_PARENT_DIRS = frozenset(
    {"apps", "packages", "services", "agents", "libs", "workers"}
)
_TEST_SKIP_NAMES = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "spec",
        "specs",
        "docs",
        "doc",
        "scripts",
        "assets",
        "e2e",
        "benchmarks",
        "evals",
        "fixtures",
        "samples",
    }
)

_STRUCTURAL_NEGATIVE_MESSAGES = {
    "published_library_sdk": (
        "Repository is a published library or SDK rather than a standalone runnable agent.",
        "Point to an agent application repository or a runnable example subfolder.",
    ),
    "library_sdk": (
        "Repository is a published library or SDK rather than a standalone runnable agent.",
        "Point to an agent application repository or a runnable example subfolder.",
    ),
    "pure_mcp_server": (
        "Repository is a standalone MCP tool server with no AI agent or LLM loop.",
        "Connect this MCP server to an agent instead of scanning it as an agent itself.",
    ),
    "docs_or_collection_root": (
        "Repository root is documentation or a multi-project collection without a single agent.",
        "Select a specific agent subfolder or point to a standalone agent repository.",
    ),
    "docs_or_collection": (
        "Repository root is documentation or a multi-project collection without a single agent.",
        "Select a specific agent subfolder or point to a standalone agent repository.",
    ),
    "tutorial_or_course": (
        "Repository is a tutorial or course collection rather than a single runnable agent.",
        "Select a specific runnable example subfolder or point to a standalone agent repository.",
    ),
    "web_app_no_agent": (
        "Repository is a web application or utility without a runnable AI agent.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
    "mock_or_test_only": (
        "Repository only contains test, benchmark, or mock scaffolding with no runnable agent.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
    "mock_or_test": (
        "Repository only contains test, benchmark, or mock scaffolding with no runnable agent.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
    "single_shot_llm_utility": (
        "Repository is a single-shot utility or frontend rather than an agentic application.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
    "single_shot_utility": (
        "Repository is a single-shot utility or frontend rather than an agentic application.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
    "non_ai": (
        "Repository contains no AI agent or LLM workflow.",
        "Point to a repository or subfolder containing a runnable AI agent.",
    ),
}

_EXPLICIT_LLM_NEGATIVE_REASONS = frozenset(_STRUCTURAL_NEGATIVE_MESSAGES.keys())

_INFRA_DIR_NAMES = frozenset(
    {"helm", "terraform", "k8s", "kubernetes", "pulumi", "infra"}
)
_FRONTEND_DIR_NAMES = frozenset({"frontend", "client", "web", "ui"})
_BACKEND_DIR_NAMES = frozenset({"backend", "server", "api"})
_MAX_INSPECT_FILE_BYTES = 512 * 1024
_DEFAULT_ESTIMATED_SAVED = {
    "sandbox_skipped": False,
    "sandbox_seconds": 0.0,
    "estimated_credits": 0.0,
}


def _normalize_subfolder(subfolder: str | None) -> tuple[str, bool]:
    raw = str(subfolder or "").strip().replace("\\", "/")
    if not raw or raw == ".":
        return "", True
    if raw.startswith("/") or "\x00" in raw or ":" in raw.split("/", 1)[0]:
        return "", False
    cleaned = raw.removeprefix("./").strip("/")
    if not cleaned:
        return "", True
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "", False
    return "/".join(parts), True


def _parts_below(
    parts: Sequence[str], sub_parts: Sequence[str]
) -> tuple[str, ...] | None:
    """The path below the chosen subfolder, or None when it lies outside it."""
    for root in ((), ("source",)):
        lead = (*root, *sub_parts)
        if tuple(parts[: len(lead)]) == lead:
            return tuple(parts[len(lead) :])
    return None


def _is_ignored_parts(parts: Sequence[str], sub_parts: Sequence[str] = ()) -> bool:
    """The chosen subfolder is source, whatever the folders on its path are called."""
    below = _parts_below(parts, sub_parts)
    return any(
        part in PREBUILD_SKIP_DIRS for part in (parts if below is None else below)
    )


def _is_raw_env_file(filename: str) -> bool:
    low = filename.lower()
    return (low == ".env" or low.startswith(".env.")) and low not in _ENV_TEMPLATE_NAMES


def _is_code_or_config(filename: str) -> bool:
    low = filename.lower()
    if low in _CODE_AND_CONFIG_NAMES or low.startswith(
        ("dockerfile.", "docker-compose", "compose.")
    ):
        return True
    if low.startswith("requirements") and low.endswith(".txt"):
        return True
    return PurePosixPath(low).suffix in _CODE_AND_CONFIG_SUFFIXES


def holds_set_aside_source(data: bytes, subfolder: str | None = None) -> bool:
    """Whether code was skipped only for a folder name that can hold an agent's source."""
    sub_parts = tuple(subfolder.split("/")) if subfolder else ()
    if _is_zip_bytes(data):
        with ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            names = [member.name for member in tf if member.isfile()]
    for name in names:
        parts, _valid = _safe_rel_parts(name)
        if (
            not parts
            or _is_raw_env_file(parts[-1])
            or not _is_code_or_config(parts[-1])
        ):
            continue
        skipped_for = PREBUILD_SKIP_DIRS.intersection(
            _parts_below(parts, sub_parts) or ()
        )
        if skipped_for and skipped_for <= _SOURCE_LIKE_SKIP_DIRS:
            return True
    return False


def _make_issue(
    code: str,
    message: str,
    fix_suggestion: str,
    evidence: Sequence[Any] | None = None,
) -> PrebuildGateIssue:
    return {
        "code": str(code),
        "message": str(message),
        "fix_suggestion": str(fix_suggestion),
        "evidence": list(evidence or []),
    }


def _compute_saved(blocked: bool) -> PrebuildComputeSaved:
    if not blocked:
        return {
            "sandbox_skipped": False,
            "sandbox_seconds": 0.0,
            "estimated_credits": 0.0,
        }
    return {
        "sandbox_skipped": True,
        "sandbox_seconds": PREBUILD_ESTIMATED_SANDBOX_SECONDS,
        "estimated_credits": PREBUILD_ESTIMATED_CREDITS_SAVED,
    }


def _coerce_source_stats(
    source_stats: Mapping[str, Any] | None, subfolder: str
) -> PrebuildSourceStats:
    raw = source_stats or {}
    return {
        "total_files": int(raw.get("total_files") or 0),
        "total_bytes": int(raw.get("total_bytes") or 0),
        "code_or_config_files": int(raw.get("code_or_config_files") or 0),
        "skipped_oversized_files": int(raw.get("skipped_oversized_files") or 0),
        "subfolder": str(raw.get("subfolder") if "subfolder" in raw else subfolder),
    }


def _blocked_result(
    code: str,
    message: str,
    fix_suggestion: str,
    *,
    t0: float,
    subfolder: str = "",
    archive_inspected: bool = True,
    evidence: Sequence[Any] | None = None,
    source_stats: Mapping[str, Any] | None = None,
    suggested_subfolders: Sequence[str] | None = None,
) -> PrebuildGateResult:
    block = _make_issue(code, message, fix_suggestion, evidence)
    return {
        "verdict": "block",
        "should_start_sandbox": False,
        "archive_inspected": archive_inspected,
        "agent_found": False,
        "entrypoints": [],
        "framework": "none",
        "framework_version": None,
        "secondary_frameworks": [],
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "text": "",
            "prompt_text": "",
            "files": [],
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "high",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "high",
        },
        "run_mode": "none",
        "install_command": "",
        "install_family": "none",
        "start_command": "",
        "run_mode_details": {
            "mode": "none",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "unknown",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": False,
            "runtime_warnings": [],
            "runtime_blocks": [block],
            "confidence": "high",
        },
        "warnings": [],
        "blocks": [block],
        "info_notes": [],
        "missing_env_prompt": {
            "required": [],
            "either_or_groups": [],
            "optional": [],
            "all_required": [],
            "all_optional": [],
            "missing_required": [],
            "unsatisfied_groups": [],
        },
        "confidence": {"overall": "high"},
        "evidence": list(evidence or []),
        "agents": [],
        "suggested_subfolders": list(suggested_subfolders or []),
        "truncated": False,
        "source_stats": _coerce_source_stats(source_stats, subfolder),
        "estimated_compute_saved": _compute_saved(True),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "llm_usage": None,
    }


def _unreadable_archive_result(
    *, t0: float, subfolder: str = "", warning: PrebuildGateIssue | None = None
) -> PrebuildGateResult:
    warning = warning or _make_issue(
        "archive_not_inspected",
        "Source archive format could not be unpacked for in-process pre-build inspection.",
        "Continue with sandbox scan or re-upload a standard tar.gz or zip archive.",
    )
    return {
        "verdict": "warn",
        "should_start_sandbox": True,
        "archive_inspected": False,
        "agent_found": False,
        "entrypoints": [],
        "framework": "unknown",
        "framework_version": None,
        "secondary_frameworks": [],
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "text": "",
            "prompt_text": "",
            "files": [],
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
        "run_mode": "",
        "install_command": "",
        "install_family": "none",
        "start_command": "",
        "run_mode_details": {
            "mode": "",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "unknown",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [warning],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "warnings": [warning],
        "blocks": [],
        "info_notes": [],
        "missing_env_prompt": {
            "required": [],
            "either_or_groups": [],
            "optional": [],
            "all_required": [],
            "all_optional": [],
            "missing_required": [],
            "unsatisfied_groups": [],
        },
        "confidence": {"overall": "low"},
        "evidence": [],
        "agents": [],
        "suggested_subfolders": [],
        "truncated": False,
        "source_stats": {
            "total_files": 0,
            "total_bytes": 0,
            "code_or_config_files": 0,
            "skipped_oversized_files": 0,
            "subfolder": subfolder,
        },
        "estimated_compute_saved": _compute_saved(False),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "llm_usage": None,
    }


def _is_zip_bytes(data: bytes) -> bool:
    return data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def _is_gzip_or_tar_bytes(data: bytes) -> bool:
    if data.startswith(b"\x1f\x8b"):
        return True
    return len(data) >= 265 and data[257:262] == b"ustar"


def _check_zip_eocd(data: bytes) -> tuple[bool, str]:
    trailer = struct.Struct("<4s4H2IH")
    tail_start = max(0, len(data) - 65535 - trailer.size - 20)
    tail = data[tail_start:]
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < trailer.size:
        return False, "Missing or invalid ZIP end-of-central-directory record."
    _, disk, start_disk, _, count, size, _, comment = trailer.unpack_from(tail, offset)
    zip64 = offset >= 20 and tail[offset - 20 : offset - 16] == b"PK\x06\x07"
    if zip64 or count == 0xFFFF or size == 0xFFFFFFFF:
        return False, "ZIP64 archives are not supported."
    if disk or start_disk or offset + trailer.size + comment != len(tail):
        return False, "Unsupported multi-disk or malformed ZIP archive."
    if count > PREBUILD_MAX_FILES * 4 or size > 32 * 1024 * 1024:
        return False, "ZIP directory exceeds allowed entry limits."
    return True, ""


def _safe_rel_parts(raw_name: str) -> tuple[tuple[str, ...] | None, bool]:
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        return None, False
    cleaned = raw_name.rstrip("/")
    if cleaned.startswith("/"):
        return None, False
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned == ".":
        return (), True
    parts = tuple(p for p in cleaned.split("/") if p != "")
    if not parts:
        return (), True
    if ":" in parts[0] or any(p in (".", "..") for p in parts):
        return None, False
    return parts, True


def _is_ancestor_manifest_or_lockfile(filename: str) -> bool:
    low = filename.lower()
    return (
        low in _PY_MANIFEST_NAMES
        or low in _JS_MANIFEST_NAMES
        or low in _ALL_LOCKFILES
        or (low.startswith("requirements") and low.endswith(".txt"))
    )


def _record_archive_candidate_subfolder(
    parts: tuple[str, ...],
    depth1: set[str],
    depth2: set[str],
) -> None:
    if (
        len(parts) == 2
        and parts[0] not in PREBUILD_SKIP_DIRS
        and not parts[0].startswith(".")
        and parts[1] in _CANDIDATE_SUBFOLDER_MARKERS
    ):
        depth1.add(parts[0])
    elif (
        len(parts) == 3
        and parts[0] not in PREBUILD_SKIP_DIRS
        and parts[1] not in PREBUILD_SKIP_DIRS
        and not parts[0].startswith(".")
        and not parts[1].startswith(".")
        and parts[2] in _CANDIDATE_SUBFOLDER_MARKERS
    ):
        depth2.add(f"{parts[0]}/{parts[1]}")


def _finalize_candidate_subfolders(
    depth1: set[str],
    depth2: set[str],
    limit: int = 5,
) -> list[str]:
    if depth1:
        return sorted(depth1, key=str.lower)[:limit]
    return sorted(depth2, key=str.lower)[:limit]


def _read_bounded_stream(
    stream: Any,
    *,
    max_file_bytes: int,
    remaining_total_bytes: int,
) -> tuple[bytes | None, int, bool, bool]:
    buf = bytearray()
    total_read = 0
    while True:
        chunk_limit = min(
            _ARCHIVE_READ_CHUNK_BYTES,
            max(1, min(max_file_bytes, remaining_total_bytes) - total_read + 1),
        )
        chunk = stream.read(chunk_limit)
        if not chunk:
            return bytes(buf), total_read, False, False
        total_read += len(chunk)
        if total_read > remaining_total_bytes:
            return None, total_read, False, True
        if total_read > max_file_bytes:
            return None, total_read, True, False
        buf.extend(chunk)


def _validate_tar_link(
    parts: tuple[str, ...],
    linkname: str,
    *,
    is_sym: bool,
    raw_name: str,
    stripped_source: bool,
) -> tuple[str, str, str] | None:
    cleaned_link = linkname.replace("\\", "/")
    if cleaned_link.startswith("/") or "\x00" in cleaned_link:
        return (
            "security_violation",
            f"Archive contains escaping symlink: {raw_name!r}.",
            "Remove symlinks pointing outside the repository root.",
        )
    if is_sym:
        eff_parts = (
            parts[1:]
            if stripped_source and parts and parts[0] == "source" and len(parts) > 1
            else parts
        )
        base_dir = "/".join(eff_parts[:-1])
        joined = (
            posixpath.normpath(posixpath.join(base_dir, cleaned_link))
            if base_dir
            else posixpath.normpath(cleaned_link)
        )
        if joined == ".." or joined.startswith("../"):
            return (
                "security_violation",
                f"Archive contains symlink escaping repository root: {raw_name!r}.",
                "Remove symlinks pointing outside the repository root.",
            )
        return None
    link_parts, valid = _safe_rel_parts(cleaned_link)
    if not valid or not link_parts:
        return (
            "security_violation",
            f"Archive contains escaping hardlink: {raw_name!r}.",
            "Remove links pointing outside the repository root.",
        )
    if stripped_source and not (link_parts[0] == "source" and len(link_parts) > 1):
        return (
            "security_violation",
            f"Archive contains hardlink escaping repository root: {raw_name!r}.",
            "Remove links pointing outside the repository root.",
        )
    return None


def _move_dir_contents(src_dir: Path, dest_dir: Path) -> None:
    if not src_dir.is_dir():
        return
    for child in src_dir.iterdir():
        shutil.move(str(child), str(dest_dir / child.name))


def _extract_zip_to_dir(
    data: bytes,
    dest_dir: Path,
    subfolder: str,
) -> tuple[PrebuildSourceStats | None, list[str], tuple[str, str, str] | None]:
    if len(data) > PREBUILD_MAX_BYTES:
        return (
            None,
            [],
            (
                "source_too_large",
                f"Archive exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB size limit.",
                "Remove large assets, dependencies, or build artifacts and retry.",
            ),
        )
    ok, err_msg = _check_zip_eocd(data)
    if not ok:
        code = "source_too_large" if "limits" in err_msg else "security_violation"
        return (
            None,
            [],
            (
                code,
                err_msg,
                "Re-pack the repository as a standard unencrypted ZIP or tar.gz archive.",
            ),
        )
    try:
        with ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            sub_parts = tuple(subfolder.split("/")) if subfolder else ()
            parsed: list[tuple[Any, tuple[str, ...]]] = []
            for info in infos:
                parts, valid = _safe_rel_parts(info.orig_filename)
                if not valid or parts is None:
                    return (
                        None,
                        [],
                        (
                            "security_violation",
                            f"Archive contains unsafe path: {info.orig_filename!r}.",
                            "Remove parent-directory or absolute paths from the archive.",
                        ),
                    )
                if not parts:
                    continue
                if info.is_dir():
                    continue
                if (
                    _is_ignored_parts(parts, sub_parts)
                    or _is_raw_env_file(parts[-1])
                    or parts[-1].lower() == ".ds_store"
                ):
                    continue
                if info.flag_bits & 1 or info.compress_type not in (
                    ZIP_STORED,
                    ZIP_DEFLATED,
                ):
                    return (
                        None,
                        [],
                        (
                            "security_violation",
                            "Archive contains encrypted or unsupported compressed entries.",
                            "Create a standard unencrypted ZIP archive.",
                        ),
                    )
                mode = stat.S_IFMT(info.external_attr >> 16)
                if mode not in (0, stat.S_IFREG):
                    return (
                        None,
                        [],
                        (
                            "security_violation",
                            f"Archive contains non-regular file or symlink: {info.orig_filename!r}.",
                            "Replace symlinks with regular files before uploading.",
                        ),
                    )
                parsed.append((info, parts))

            strip_source = bool(parsed) and all(
                parts[0] == "source" and len(parts) > 1 for _, parts in parsed
            )
            if strip_source:
                parsed = [(info, parts[1:]) for info, parts in parsed]

            accounted_files = 0
            accounted_bytes = 0
            total_files = 0
            total_bytes = 0
            code_files = 0
            skipped_oversized = 0
            extracted_root = dest_dir.resolve()
            cand_d1: set[str] = set()
            cand_d2: set[str] = set()

            for info, parts in parsed:
                _record_archive_candidate_subfolder(parts, cand_d1, cand_d2)
                in_scope = not sub_parts or parts[: len(sub_parts)] == sub_parts
                is_ancestor_file = (
                    bool(sub_parts)
                    and len(parts) <= len(sub_parts)
                    and parts[:-1] == sub_parts[: len(parts) - 1]
                    and _is_ancestor_manifest_or_lockfile(parts[-1])
                )
                if not (in_scope or is_ancestor_file):
                    continue
                accounted_files += 1
                if accounted_files > PREBUILD_MAX_FILES:
                    return (
                        None,
                        [],
                        (
                            "source_too_large",
                            f"Source contains more than {PREBUILD_MAX_FILES:,} non-ignored files.",
                            "Trim generated files or select a narrower subfolder.",
                        ),
                    )
                if in_scope:
                    total_files += 1
                declared_size = int(info.file_size or 0)
                if declared_size > PREBUILD_MAX_FILE_BYTES:
                    accounted_bytes += declared_size
                    if accounted_bytes > PREBUILD_MAX_BYTES:
                        return (
                            None,
                            [],
                            (
                                "source_too_large",
                                f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                "Remove large assets or binaries and retry.",
                            ),
                        )
                    if in_scope:
                        total_bytes += declared_size
                        skipped_oversized += 1
                        if _is_code_or_config(parts[-1]):
                            code_files += 1
                    continue
                target_path = (dest_dir / Path(*parts)).resolve()
                if not target_path.is_relative_to(extracted_root):
                    return (
                        None,
                        [],
                        (
                            "security_violation",
                            "Archive entry resolves outside the destination directory.",
                            "Remove escaping paths from the archive.",
                        ),
                    )
                with zf.open(info, "r") as src:
                    payload, read_bytes, hit_file_limit, hit_total_limit = (
                        _read_bounded_stream(
                            src,
                            max_file_bytes=PREBUILD_MAX_FILE_BYTES,
                            remaining_total_bytes=PREBUILD_MAX_BYTES - accounted_bytes,
                        )
                    )
                if hit_total_limit:
                    return (
                        None,
                        [],
                        (
                            "source_too_large",
                            f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                            "Remove large assets or binaries and retry.",
                        ),
                    )
                accounted_bytes += read_bytes
                if accounted_bytes > PREBUILD_MAX_BYTES:
                    return (
                        None,
                        [],
                        (
                            "source_too_large",
                            f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                            "Remove large assets or binaries and retry.",
                        ),
                    )
                if in_scope:
                    total_bytes += read_bytes
                if hit_file_limit or payload is None:
                    if in_scope:
                        skipped_oversized += 1
                        if _is_code_or_config(parts[-1]):
                            code_files += 1
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(payload)
                if in_scope and _is_code_or_config(parts[-1]):
                    code_files += 1
    except (
        BadZipFile,
        EOFError,
        NotImplementedError,
        CompressionError,
        OSError,
    ) as exc:
        logger.warning(
            "prebuild_gate_zip_extract_failed",
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return None, [], None
    return (
        {
            "total_files": total_files,
            "total_bytes": total_bytes,
            "code_or_config_files": code_files,
            "skipped_oversized_files": skipped_oversized,
            "subfolder": subfolder,
        },
        _finalize_candidate_subfolders(cand_d1, cand_d2),
        None,
    )


def _extract_tar_to_dir(
    data: bytes,
    dest_dir: Path,
    subfolder: str,
) -> tuple[PrebuildSourceStats | None, list[str], tuple[str, str, str] | None]:
    if len(data) > PREBUILD_MAX_BYTES:
        return (
            None,
            [],
            (
                "source_too_large",
                f"Archive exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB size limit.",
                "Remove large assets, dependencies, or build artifacts and retry.",
            ),
        )
    sub_parts = tuple(subfolder.split("/")) if subfolder else ()
    raw_d1: set[str] = set()
    raw_d2: set[str] = set()
    stripped_d1: set[str] = set()
    stripped_d2: set[str] = set()
    recorded_links: list[tuple[tuple[str, ...], str, bool, str]] = []
    saw_file = False
    all_under_source = True
    raw_entries = 0
    raw_accounted_files = 0
    raw_accounted_bytes = 0
    raw_total_files = 0
    raw_total_bytes = 0
    raw_code_files = 0
    raw_skipped_oversized = 0
    raw_err: tuple[str, str, str] | None = None
    stripped_accounted_files = 0
    stripped_accounted_bytes = 0
    stripped_total_files = 0
    stripped_total_bytes = 0
    stripped_code_files = 0
    stripped_skipped_oversized = 0
    stripped_err: tuple[str, str, str] | None = None

    try:
        with tempfile.TemporaryDirectory(prefix="fa-prebuild-stage-") as stage_str:
            stage_root = Path(stage_str)
            stage_raw = stage_root / "raw"
            stage_raw.mkdir()
            stage_raw_resolved = stage_raw.resolve()
            stage_stripped = stage_root / "stripped"
            stage_stripped.mkdir()
            stage_stripped_resolved = stage_stripped.resolve()

            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                for member in tf:
                    raw_entries += 1
                    if raw_entries > PREBUILD_MAX_FILES * 4:
                        return (
                            None,
                            [],
                            (
                                "source_too_large",
                                f"Archive contains more than {PREBUILD_MAX_FILES * 4:,} entries.",
                                "Trim generated files or select a narrower subfolder.",
                            ),
                        )
                    parts, valid = _safe_rel_parts(member.name)
                    if not valid or parts is None:
                        return (
                            None,
                            [],
                            (
                                "security_violation",
                                f"Archive contains unsafe path: {member.name!r}.",
                                "Remove parent-directory or absolute paths from the archive.",
                            ),
                        )
                    if not parts:
                        continue
                    if member.isdir():
                        continue
                    if (
                        _is_ignored_parts(parts, sub_parts)
                        or _is_raw_env_file(parts[-1])
                        or parts[-1].lower() == ".ds_store"
                    ):
                        continue
                    if member.issym() or member.islnk():
                        linkname = str(member.linkname or "")
                        link_err = _validate_tar_link(
                            parts,
                            linkname,
                            is_sym=member.issym(),
                            raw_name=member.name,
                            stripped_source=False,
                        )
                        if link_err is not None:
                            return None, [], link_err
                        recorded_links.append(
                            (parts, linkname, member.issym(), member.name)
                        )
                        continue
                    if not member.isfile():
                        return (
                            None,
                            [],
                            (
                                "security_violation",
                                f"Archive contains non-regular file: {member.name!r}.",
                                "Remove special device or FIFO entries from the archive.",
                            ),
                        )

                    saw_file = True
                    can_strip = parts[0] == "source" and len(parts) > 1
                    if not can_strip:
                        all_under_source = False

                    _record_archive_candidate_subfolder(parts, raw_d1, raw_d2)
                    if all_under_source and can_strip:
                        _record_archive_candidate_subfolder(
                            parts[1:], stripped_d1, stripped_d2
                        )

                    if not sub_parts:
                        raw_accounted_files += 1
                        if raw_accounted_files > PREBUILD_MAX_FILES:
                            return (
                                None,
                                [],
                                (
                                    "source_too_large",
                                    f"Source contains more than {PREBUILD_MAX_FILES:,} non-ignored files.",
                                    "Trim generated files or select a narrower subfolder.",
                                ),
                            )
                        raw_total_files += 1
                        declared_size = int(member.size or 0)
                        if declared_size > PREBUILD_MAX_FILE_BYTES:
                            raw_accounted_bytes += declared_size
                            if raw_accounted_bytes > PREBUILD_MAX_BYTES:
                                return (
                                    None,
                                    [],
                                    (
                                        "source_too_large",
                                        f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                        "Remove large assets or binaries and retry.",
                                    ),
                                )
                            raw_total_bytes += declared_size
                            raw_skipped_oversized += 1
                            if _is_code_or_config(parts[-1]):
                                raw_code_files += 1
                            continue
                        handle = tf.extractfile(member)
                        if handle is None:
                            continue
                        target_path = (stage_raw / Path(*parts)).resolve()
                        if not target_path.is_relative_to(stage_raw_resolved):
                            return (
                                None,
                                [],
                                (
                                    "security_violation",
                                    "Archive entry resolves outside the destination directory.",
                                    "Remove escaping paths from the archive.",
                                ),
                            )
                        payload, read_bytes, hit_file_limit, hit_total_limit = (
                            _read_bounded_stream(
                                handle,
                                max_file_bytes=PREBUILD_MAX_FILE_BYTES,
                                remaining_total_bytes=PREBUILD_MAX_BYTES
                                - raw_accounted_bytes,
                            )
                        )
                        if hit_total_limit:
                            return (
                                None,
                                [],
                                (
                                    "source_too_large",
                                    f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                    "Remove large assets or binaries and retry.",
                                ),
                            )
                        raw_accounted_bytes += read_bytes
                        if raw_accounted_bytes > PREBUILD_MAX_BYTES:
                            return (
                                None,
                                [],
                                (
                                    "source_too_large",
                                    f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                    "Remove large assets or binaries and retry.",
                                ),
                            )
                        raw_total_bytes += read_bytes
                        if hit_file_limit or payload is None:
                            raw_skipped_oversized += 1
                            if _is_code_or_config(parts[-1]):
                                raw_code_files += 1
                            continue
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        target_path.write_bytes(payload)
                        if _is_code_or_config(parts[-1]):
                            raw_code_files += 1
                        continue

                    raw_in_scope = parts[: len(sub_parts)] == sub_parts
                    raw_is_ancestor = (
                        len(parts) <= len(sub_parts)
                        and parts[:-1] == sub_parts[: len(parts) - 1]
                        and _is_ancestor_manifest_or_lockfile(parts[-1])
                    )
                    need_raw = raw_err is None and (raw_in_scope or raw_is_ancestor)

                    stripped_parts = parts[1:] if can_strip else ()
                    stripped_in_scope = (
                        all_under_source
                        and can_strip
                        and stripped_parts[: len(sub_parts)] == sub_parts
                    )
                    stripped_is_ancestor = (
                        all_under_source
                        and can_strip
                        and len(stripped_parts) <= len(sub_parts)
                        and stripped_parts[:-1] == sub_parts[: len(stripped_parts) - 1]
                        and _is_ancestor_manifest_or_lockfile(stripped_parts[-1])
                    )
                    need_stripped = (
                        all_under_source
                        and stripped_err is None
                        and (stripped_in_scope or stripped_is_ancestor)
                    )

                    if not need_raw and not need_stripped:
                        continue

                    declared_size = int(member.size or 0)
                    if need_raw:
                        raw_accounted_files += 1
                        if raw_accounted_files > PREBUILD_MAX_FILES:
                            raw_err = (
                                "source_too_large",
                                f"Source contains more than {PREBUILD_MAX_FILES:,} non-ignored files.",
                                "Trim generated files or select a narrower subfolder.",
                            )
                            need_raw = False
                        elif raw_in_scope:
                            raw_total_files += 1

                    if need_stripped:
                        stripped_accounted_files += 1
                        if stripped_accounted_files > PREBUILD_MAX_FILES:
                            stripped_err = (
                                "source_too_large",
                                f"Source contains more than {PREBUILD_MAX_FILES:,} non-ignored files.",
                                "Trim generated files or select a narrower subfolder.",
                            )
                            need_stripped = False
                        elif stripped_in_scope:
                            stripped_total_files += 1

                    if declared_size > PREBUILD_MAX_FILE_BYTES:
                        if need_raw:
                            raw_accounted_bytes += declared_size
                            if raw_accounted_bytes > PREBUILD_MAX_BYTES:
                                raw_err = (
                                    "source_too_large",
                                    f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                    "Remove large assets or binaries and retry.",
                                )
                            elif raw_in_scope:
                                raw_total_bytes += declared_size
                                raw_skipped_oversized += 1
                                if _is_code_or_config(parts[-1]):
                                    raw_code_files += 1
                        if need_stripped:
                            stripped_accounted_bytes += declared_size
                            if stripped_accounted_bytes > PREBUILD_MAX_BYTES:
                                stripped_err = (
                                    "source_too_large",
                                    f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                    "Remove large assets or binaries and retry.",
                                )
                            elif stripped_in_scope:
                                stripped_total_bytes += declared_size
                                stripped_skipped_oversized += 1
                                if _is_code_or_config(stripped_parts[-1]):
                                    stripped_code_files += 1
                        continue

                    if not need_raw and not need_stripped:
                        continue

                    handle = tf.extractfile(member)
                    if handle is None:
                        continue
                    remaining_budget = max(
                        (PREBUILD_MAX_BYTES - raw_accounted_bytes) if need_raw else 0,
                        (PREBUILD_MAX_BYTES - stripped_accounted_bytes)
                        if need_stripped
                        else 0,
                    )
                    payload, read_bytes, hit_file_limit, hit_total_limit = (
                        _read_bounded_stream(
                            handle,
                            max_file_bytes=PREBUILD_MAX_FILE_BYTES,
                            remaining_total_bytes=remaining_budget,
                        )
                    )
                    if need_raw:
                        raw_accounted_bytes += read_bytes
                        if hit_total_limit or raw_accounted_bytes > PREBUILD_MAX_BYTES:
                            raw_err = (
                                "source_too_large",
                                f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                "Remove large assets or binaries and retry.",
                            )
                        else:
                            if raw_in_scope:
                                raw_total_bytes += read_bytes
                            if hit_file_limit or payload is None:
                                if raw_in_scope:
                                    raw_skipped_oversized += 1
                                    if _is_code_or_config(parts[-1]):
                                        raw_code_files += 1
                            else:
                                raw_target = (stage_raw / Path(*parts)).resolve()
                                if not raw_target.is_relative_to(stage_raw_resolved):
                                    return (
                                        None,
                                        [],
                                        (
                                            "security_violation",
                                            "Archive entry resolves outside the destination directory.",
                                            "Remove escaping paths from the archive.",
                                        ),
                                    )
                                raw_target.parent.mkdir(parents=True, exist_ok=True)
                                raw_target.write_bytes(payload)
                                if raw_in_scope and _is_code_or_config(parts[-1]):
                                    raw_code_files += 1

                    if need_stripped:
                        stripped_accounted_bytes += read_bytes
                        if (
                            hit_total_limit
                            or stripped_accounted_bytes > PREBUILD_MAX_BYTES
                        ):
                            stripped_err = (
                                "source_too_large",
                                f"Unpacked source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB limit.",
                                "Remove large assets or binaries and retry.",
                            )
                        else:
                            if stripped_in_scope:
                                stripped_total_bytes += read_bytes
                            if hit_file_limit or payload is None:
                                if stripped_in_scope:
                                    stripped_skipped_oversized += 1
                                    if _is_code_or_config(stripped_parts[-1]):
                                        stripped_code_files += 1
                            else:
                                stripped_target = (
                                    stage_stripped / Path(*stripped_parts)
                                ).resolve()
                                if not stripped_target.is_relative_to(
                                    stage_stripped_resolved
                                ):
                                    return (
                                        None,
                                        [],
                                        (
                                            "security_violation",
                                            "Archive entry resolves outside the destination directory.",
                                            "Remove escaping paths from the archive.",
                                        ),
                                    )
                                stripped_target.parent.mkdir(
                                    parents=True, exist_ok=True
                                )
                                stripped_target.write_bytes(payload)
                                if stripped_in_scope and _is_code_or_config(
                                    stripped_parts[-1]
                                ):
                                    stripped_code_files += 1

            strip_source = saw_file and all_under_source
            for link_parts, linkname, is_sym, raw_name in recorded_links:
                link_err = _validate_tar_link(
                    link_parts,
                    linkname,
                    is_sym=is_sym,
                    raw_name=raw_name,
                    stripped_source=strip_source,
                )
                if link_err is not None:
                    return None, [], link_err

            if not sub_parts:
                if strip_source and (stage_raw / "source").is_dir():
                    _move_dir_contents(stage_raw / "source", dest_dir)
                    suggestions = _finalize_candidate_subfolders(
                        stripped_d1, stripped_d2
                    )
                else:
                    _move_dir_contents(stage_raw, dest_dir)
                    suggestions = _finalize_candidate_subfolders(raw_d1, raw_d2)
                return (
                    {
                        "total_files": raw_total_files,
                        "total_bytes": raw_total_bytes,
                        "code_or_config_files": raw_code_files,
                        "skipped_oversized_files": raw_skipped_oversized,
                        "subfolder": subfolder,
                    },
                    suggestions,
                    None,
                )

            if strip_source:
                if stripped_err is not None:
                    return None, [], stripped_err
                _move_dir_contents(stage_stripped, dest_dir)
                return (
                    {
                        "total_files": stripped_total_files,
                        "total_bytes": stripped_total_bytes,
                        "code_or_config_files": stripped_code_files,
                        "skipped_oversized_files": stripped_skipped_oversized,
                        "subfolder": subfolder,
                    },
                    _finalize_candidate_subfolders(stripped_d1, stripped_d2),
                    None,
                )
            if raw_err is not None:
                return None, [], raw_err
            _move_dir_contents(stage_raw, dest_dir)
            return (
                {
                    "total_files": raw_total_files,
                    "total_bytes": raw_total_bytes,
                    "code_or_config_files": raw_code_files,
                    "skipped_oversized_files": raw_skipped_oversized,
                    "subfolder": subfolder,
                },
                _finalize_candidate_subfolders(raw_d1, raw_d2),
                None,
            )
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        logger.warning(
            "prebuild_gate_tar_extract_failed",
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return None, [], None


def _inventory_directory(
    target_dir: Path,
    subfolder: str,
) -> tuple[PrebuildSourceStats, tuple[str, str, str] | None]:
    total_files = 0
    total_bytes = 0
    code_files = 0
    skipped_oversized = 0
    for dirpath, dirs, files in os.walk(target_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in PREBUILD_SKIP_DIRS)
        for fname in files:
            if fname.lower() == ".ds_store" or _is_raw_env_file(fname):
                continue
            fpath = Path(dirpath) / fname
            try:
                st = fpath.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            total_files += 1
            total_bytes += st.st_size
            if total_files > PREBUILD_MAX_FILES:
                return (
                    {
                        "total_files": total_files,
                        "total_bytes": total_bytes,
                        "code_or_config_files": code_files,
                        "skipped_oversized_files": skipped_oversized,
                        "subfolder": subfolder,
                    },
                    (
                        "source_too_large",
                        f"Source contains more than {PREBUILD_MAX_FILES:,} non-ignored files.",
                        "Trim generated files or select a narrower subfolder.",
                    ),
                )
            if total_bytes > PREBUILD_MAX_BYTES:
                return (
                    {
                        "total_files": total_files,
                        "total_bytes": total_bytes,
                        "code_or_config_files": code_files,
                        "skipped_oversized_files": skipped_oversized,
                        "subfolder": subfolder,
                    },
                    (
                        "source_too_large",
                        f"Source exceeds the {PREBUILD_MAX_BYTES // (1024 * 1024)} MiB size limit.",
                        "Remove large assets or binaries and select a narrower subfolder.",
                    ),
                )
            if st.st_size > PREBUILD_MAX_FILE_BYTES:
                skipped_oversized += 1
            if _is_code_or_config(fname):
                code_files += 1
    return (
        {
            "total_files": total_files,
            "total_bytes": total_bytes,
            "code_or_config_files": code_files,
            "skipped_oversized_files": skipped_oversized,
            "subfolder": subfolder,
        },
        None,
    )


def _list_candidate_subfolders(repo_root: Path, limit: int = 5) -> list[str]:
    found: list[str] = []
    if not repo_root.is_dir():
        return found
    try:
        entries = sorted(repo_root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return found
    for child in entries:
        if (
            not child.is_dir()
            or child.name in PREBUILD_SKIP_DIRS
            or child.name.startswith(".")
        ):
            continue
        if any(
            (child / marker).is_file()
            for marker in (
                "pyproject.toml",
                "requirements.txt",
                "package.json",
                "langgraph.json",
            )
        ):
            found.append(child.name)
            if len(found) >= limit:
                return found
    return found


def _read_small_text(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_INSPECT_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _has_manifest_in_dir(directory: Path) -> tuple[bool, bool, list[str]]:
    if not directory.is_dir():
        return False, False, []
    has_manifest = False
    has_docker = False
    lockfiles: list[str] = []
    try:
        names = [p.name for p in directory.iterdir() if p.is_file()]
    except OSError:
        return False, False, []
    for name in names:
        low = name.lower()
        if (
            low in _PY_MANIFEST_NAMES
            or low in _JS_MANIFEST_NAMES
            or (low.startswith("requirements") and low.endswith(".txt"))
        ):
            has_manifest = True
        if low == "dockerfile" or low.startswith("dockerfile."):
            has_docker = True
        if low in _ALL_LOCKFILES:
            lockfiles.append(low)
    return has_manifest, has_docker, sorted(lockfiles)


def _has_ancestor_lockfile(target_dir: Path, repo_root: Path) -> tuple[bool, str]:
    try:
        cur = target_dir.resolve().parent
        root = repo_root.resolve()
    except OSError:
        return False, ""
    while True:
        if not cur.is_relative_to(root):
            return False, ""
        _, _, locks = _has_manifest_in_dir(cur)
        if locks:
            rel = cur.relative_to(root).as_posix()
            loc = locks[0] if rel == "." else f"{rel}/{locks[0]}"
            return True, loc
        if cur == root:
            return False, ""
        cur = cur.parent


def _normalize_dep_name(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned.startswith("@"):
        return cleaned
    return cleaned.replace("_", "-")


def _strip_dockerfile_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _extract_runtime_deps(rel_name: str, text: str) -> tuple[set[str], bool]:
    low = PurePosixPath(rel_name.lower()).name
    deps: set[str] = set()
    has_git_dep = False
    if low == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            return deps, False
        if not isinstance(data, Mapping):
            return deps, False
        raw_deps = data.get("dependencies")
        if isinstance(raw_deps, Mapping):
            for k, v in raw_deps.items():
                deps.add(_normalize_dep_name(str(k)))
                if _GIT_URL_DEP_RE.search(str(v or "")):
                    has_git_dep = True
        return deps, has_git_dep
    if low == "pyproject.toml":
        if tomllib is not None:
            try:
                data = tomllib.loads(text)
            except (ValueError, TypeError):
                data = None
            if isinstance(data, Mapping):
                proj = data.get("project")
                if isinstance(proj, Mapping):
                    for item in proj.get("dependencies") or []:
                        s = str(item or "")
                        if _GIT_URL_DEP_RE.search(s):
                            has_git_dep = True
                        m = _REQ_PKG_NAME_RE.match(s)
                        if m:
                            deps.add(_normalize_dep_name(m.group(1)))
                tool = data.get("tool")
                if isinstance(tool, Mapping):
                    poetry = tool.get("poetry")
                    if isinstance(poetry, Mapping):
                        pdeps = poetry.get("dependencies")
                        if isinstance(pdeps, Mapping):
                            for k, v in pdeps.items():
                                name = _normalize_dep_name(str(k))
                                if name == "python":
                                    continue
                                if isinstance(v, Mapping) and v.get("optional"):
                                    continue
                                deps.add(name)
                                if isinstance(v, Mapping) and v.get("git"):
                                    has_git_dep = True
                return deps, has_git_dep
        in_deps = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                in_deps = stripped in ("[project]", "[tool.poetry.dependencies]")
                continue
            if not in_deps or stripped.startswith("#"):
                continue
            if _GIT_URL_DEP_RE.search(stripped):
                has_git_dep = True
            m = re.match(r'^["\']([A-Za-z0-9][A-Za-z0-9._-]*)', stripped)
            if m:
                deps.add(_normalize_dep_name(m.group(1)))
        return deps, has_git_dep
    if low.startswith("requirements") and low.endswith(".txt"):
        if "dev" in low or "test" in low or "lint" in low or "docs" in low:
            return deps, False
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if not stripped or stripped.startswith(("-", "--")):
                continue
            if _GIT_URL_DEP_RE.search(stripped):
                has_git_dep = True
            m = _REQ_PKG_NAME_RE.match(stripped)
            if m:
                deps.add(_normalize_dep_name(m.group(1)))
        return deps, has_git_dep
    if low == "pipfile":
        in_pkg = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                in_pkg = stripped.lower() == "[packages]"
                continue
            if not in_pkg or not stripped or stripped.startswith("#"):
                continue
            if "=" in stripped:
                key, val = stripped.split("=", 1)
                deps.add(_normalize_dep_name(key.strip().strip("\"'")))
                if "git" in val.lower() and (
                    "http" in val.lower() or "ssh" in val.lower()
                ):
                    has_git_dep = True
        return deps, has_git_dep
    return deps, False


def _is_heavy_gpu_pkg(name: str) -> bool:
    if name in _HEAVY_GPU_PACKAGES:
        return True
    return name.startswith(("cuda-", "nvidia-", "cupy"))


def _inspect_code_risk_signals(target_dir: Path) -> dict[str, Any]:
    local_svc_hits: list[str] = []
    browser_code_hits: list[str] = []
    oauth_code_hits: list[str] = []
    modal_code_hits: list[str] = []
    llm_code_hits: list[str] = []
    inspected = 0
    max_files = 30
    code_exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
    try:
        for dirpath, dirnames, filenames in os.walk(target_dir):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in PREBUILD_SKIP_DIRS
                and not d.startswith(".")
                and d.lower() not in _TEST_SKIP_NAMES
            )
            for fname in sorted(filenames):
                if inspected >= max_files:
                    break
                ext = PurePosixPath(fname.lower()).suffix
                if ext not in code_exts:
                    continue
                low = fname.lower()
                if low.startswith("test_") or low.endswith(
                    ("_test.py", ".test.ts", ".test.js", ".spec.ts", ".spec.js")
                ):
                    continue
                fpath = Path(dirpath) / fname
                text = _read_small_text(fpath)
                if not text:
                    continue
                inspected += 1
                try:
                    rel = fpath.relative_to(target_dir).as_posix()
                except ValueError:
                    rel = fname
                if _CODE_LOCAL_SVC_RE.search(text):
                    local_svc_hits.append(rel)
                if _CODE_BROWSER_RE.search(text):
                    browser_code_hits.append(rel)
                if _CODE_OAUTH_RE.search(text):
                    oauth_code_hits.append(rel)
                if ext == ".py" and _CODE_MODAL_RE.search(text):
                    modal_code_hits.append(rel)
                if _CODE_LLM_IMPORT_RE.search(text):
                    llm_code_hits.append(rel)
            if inspected >= max_files:
                break
    except OSError:
        pass
    return {
        "local_svc_hits": sorted(set(local_svc_hits))[:5],
        "browser_code_hits": sorted(set(browser_code_hits))[:5],
        "oauth_code_hits": sorted(set(oauth_code_hits))[:5],
        "modal_code_hits": sorted(set(modal_code_hits))[:5],
        "llm_code_hits": sorted(set(llm_code_hits))[:5],
    }


def _inspect_compose_services(
    target_dir: Path,
    repo_root: Path | None = None,
    subfolder: str = "",
) -> tuple[bool, list[str], str]:
    compose_names = (
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    )
    search_dirs: list[tuple[Path, str]] = [
        (target_dir, ""),
        (target_dir / "docker", "docker/"),
        (target_dir / "deploy", "deploy/"),
    ]
    if subfolder and repo_root is not None and repo_root != target_dir:
        search_dirs.append((repo_root, "../"))
    for sdir, prefix in search_dirs:
        if not sdir.is_dir():
            continue
        for cname in compose_names:
            cpath = sdir / cname
            if not cpath.is_file():
                continue
            text = _read_small_text(cpath)
            if not text:
                continue
            if yaml is None:
                if _COMPOSE_EXTERNAL_IMAGE_RE.search(text):
                    return True, ["external-service"], f"{prefix}{cname}"
                continue
            try:
                parsed = yaml.safe_load(text)
            except yaml.YAMLError:
                parsed = None
            if not isinstance(parsed, Mapping):
                continue
            services = parsed.get("services")
            if not isinstance(services, Mapping) or not services:
                continue
            active_non_proxy: list[str] = []
            external: list[str] = []
            for svc_name, svc_cfg in services.items():
                svc_key = str(svc_name)
                cfg = svc_cfg if isinstance(svc_cfg, Mapping) else {}
                if cfg.get("profiles"):
                    continue
                image = str(cfg.get("image") or "")
                if _COMPOSE_PROXY_RE.search(svc_key) or _COMPOSE_PROXY_RE.search(image):
                    continue
                active_non_proxy.append(svc_key)
                if _COMPOSE_EXTERNAL_IMAGE_RE.search(
                    svc_key
                ) or _COMPOSE_EXTERNAL_IMAGE_RE.search(image):
                    external.append(svc_key)
            if external or len(active_non_proxy) >= 3:
                return True, sorted(external or active_non_proxy), f"{prefix}{cname}"
    return False, [], ""


def _inspect_packaging_signals(
    target_dir: Path,
    repo_root: Path,
    subfolder: str,
) -> dict[str, Any]:
    has_local_manifest, has_local_docker, local_locks = _has_manifest_in_dir(target_dir)
    has_parent_lock, parent_lock_path = (
        _has_ancestor_lockfile(target_dir, repo_root) if subfolder else (False, "")
    )
    has_parent_manifest = False
    if subfolder and not has_local_manifest:
        try:
            cur = target_dir.resolve().parent
            root = repo_root.resolve()
            while cur.is_relative_to(root):
                pm, _, _ = _has_manifest_in_dir(cur)
                if pm:
                    has_parent_manifest = True
                    break
                if cur == root:
                    break
                cur = cur.parent
        except OSError:
            pass

    js_locks = [lk for lk in local_locks if lk in _JS_LOCKFILES]
    py_locks = [lk for lk in local_locks if lk in _PY_LOCKFILES]
    conflicting_locks = (
        js_locks if len(js_locks) >= 2 else (py_locks if len(py_locks) >= 2 else [])
    )

    compose_multi, compose_services, compose_file = _inspect_compose_services(
        target_dir, repo_root=repo_root, subfolder=subfolder
    )

    try:
        top_dirs = sorted(
            (
                p
                for p in target_dir.iterdir()
                if p.is_dir()
                and p.name not in PREBUILD_SKIP_DIRS
                and not p.name.startswith(".")
            ),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        top_dirs = []

    dep_texts: list[tuple[str, str]] = []
    manifest_candidates = [
        "pyproject.toml",
        "requirements.txt",
        "package.json",
        "Pipfile",
        "environment.yml",
        "environment.yaml",
        "Dockerfile",
    ]
    for mname in manifest_candidates:
        mpath = target_dir / mname
        if mpath.is_file():
            dep_texts.append((mname, _read_small_text(mpath)))

    for child in top_dirs[:15]:
        for mname in (
            "pyproject.toml",
            "requirements.txt",
            "package.json",
            "Dockerfile",
        ):
            mpath = child / mname
            if mpath.is_file():
                dep_texts.append((f"{child.name}/{mname}", _read_small_text(mpath)))

    external_db_hits: list[str] = []
    browser_hits: list[str] = []
    heavy_gpu_hits: list[str] = []
    dockerfile_apt_hits: list[str] = []
    serverless_hits: list[str] = []
    oauth_hits: list[str] = []
    git_dep_hits: list[str] = []
    all_runtime_deps: set[str] = set()
    has_conda_only = (
        (target_dir / "environment.yml").is_file()
        or (target_dir / "environment.yaml").is_file()
    ) and not any(
        (target_dir / f).is_file()
        for f in (
            "pyproject.toml",
            "requirements.txt",
            "uv.lock",
            "poetry.lock",
            "package.json",
        )
    )

    for rel_name, text in dep_texts:
        if not text:
            continue
        low = rel_name.lower()
        if low.endswith("dockerfile") or "dockerfile." in low:
            cleaned_docker = _strip_dockerfile_comments(text)
            if _DOCKERFILE_HEAVY_APT_RE.search(cleaned_docker):
                dockerfile_apt_hits.append(rel_name)
            if _DOCKERFILE_BROWSER_RE.search(cleaned_docker):
                browser_hits.append(rel_name)
            if "/var/run/docker.sock" in cleaned_docker:
                external_db_hits.append(rel_name)
            continue
        is_js_manifest = PurePosixPath(low).name == "package.json"
        if is_js_manifest:
            try:
                pkg_json = json.loads(text)
            except ValueError:
                pkg_json = None
            if isinstance(pkg_json, Mapping):
                dev_deps = pkg_json.get("devDependencies")
                if isinstance(dev_deps, Mapping):
                    dev_names = {_normalize_dep_name(str(k)) for k in dev_deps}
                    if dev_names & _ELECTRON_DEV_PACKAGES:
                        browser_hits.append(rel_name)
                engines = pkg_json.get("engines")
                if isinstance(engines, Mapping) and "vscode" in engines:
                    serverless_hits.append(rel_name)
        rdeps, has_git_dep = _extract_runtime_deps(rel_name, text)
        all_runtime_deps |= rdeps
        if has_git_dep:
            git_dep_hits.append(rel_name)
        if rdeps & _EXTERNAL_DB_PACKAGES:
            external_db_hits.append(rel_name)
        if rdeps & _BROWSER_DESKTOP_PACKAGES:
            browser_hits.append(rel_name)
        if any(_is_heavy_gpu_pkg(pkg_name) for pkg_name in rdeps):
            heavy_gpu_hits.append(rel_name)
        if not is_js_manifest and (rdeps & _SERVERLESS_EDGE_PACKAGES):
            serverless_hits.append(rel_name)
        if rdeps & _OAUTH_FILE_PACKAGES:
            oauth_hits.append(rel_name)

    for wname in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
        wpath = target_dir / wname
        if wpath.is_file():
            wtext = _read_small_text(wpath)
            if "durable_objects" in wtext or "containers" in wtext:
                serverless_hits.append(wname)

    code_risks = _inspect_code_risk_signals(target_dir)
    if code_risks["local_svc_hits"]:
        external_db_hits.extend(code_risks["local_svc_hits"])
    if code_risks["browser_code_hits"]:
        browser_hits.extend(code_risks["browser_code_hits"])
    if code_risks["oauth_code_hits"]:
        oauth_hits.extend(code_risks["oauth_code_hits"])
    if code_risks["modal_code_hits"]:
        serverless_hits.extend(code_risks["modal_code_hits"])

    has_infra_dirs: list[str] = []
    has_frontend_dir = False
    has_backend_dir = False
    subproject_dirs: list[str] = []
    workspace_packages: list[str] = []
    root_has_py = any(
        (target_dir / m).is_file()
        for m in ("pyproject.toml", "requirements.txt", "Pipfile", "setup.py")
    )
    root_has_js = (target_dir / "package.json").is_file()
    child_has_py = False
    child_has_js = False

    for child in top_dirs:
        low = child.name.lower()
        if low in _INFRA_DIR_NAMES:
            has_infra_dirs.append(child.name)
        cpy = any(
            (child / m).is_file()
            for m in ("pyproject.toml", "requirements.txt", "Pipfile", "setup.py")
        )
        cjs = (child / "package.json").is_file()
        if cpy:
            child_has_py = True
        if cjs:
            child_has_js = True
        if low in _FRONTEND_DIR_NAMES and cjs:
            has_frontend_dir = True
        if low in _BACKEND_DIR_NAMES and (cpy or cjs):
            has_backend_dir = True
        if cpy or cjs or (child / "langgraph.json").is_file():
            subproject_dirs.append(child.name)
            workspace_packages.append(child.name)
        if low in _WORKSPACE_PARENT_DIRS:
            try:
                for sub in sorted(child.iterdir(), key=lambda p: p.name.lower())[:20]:
                    if (
                        not sub.is_dir()
                        or sub.name in PREBUILD_SKIP_DIRS
                        or sub.name.startswith(".")
                    ):
                        continue
                    if any(
                        (sub / m).is_file()
                        for m in (
                            "package.json",
                            "pyproject.toml",
                            "requirements.txt",
                            "langgraph.json",
                            "Cargo.toml",
                            "go.mod",
                        )
                    ):
                        workspace_packages.append(f"{child.name}/{sub.name}")
            except OSError:
                pass

    has_terraform_root = any(
        p.is_file() and (p.suffix.lower() == ".tf" or p.name.lower() == "pulumi.yaml")
        for p in (target_dir.iterdir() if target_dir.is_dir() else [])
    )
    if has_terraform_root:
        has_infra_dirs.append("terraform")

    is_workspace_root = (
        (target_dir / "pnpm-workspace.yaml").is_file()
        or (target_dir / "lerna.json").is_file()
        or (target_dir / "nx.json").is_file()
        or (target_dir / "turbo.json").is_file()
        or _pyproject_has_workspace(target_dir / "pyproject.toml")
        or _package_json_has_workspaces(target_dir / "package.json")
    )

    has_llm_sdk_signals = bool(all_runtime_deps & _LLM_AGENT_SDK_PACKAGES) or bool(
        code_risks["llm_code_hits"]
    )

    return {
        "has_local_manifest": has_local_manifest,
        "has_local_docker": has_local_docker,
        "has_child_manifest": bool(subproject_dirs),
        "local_locks": local_locks,
        "has_parent_manifest": has_parent_manifest,
        "has_parent_lock": has_parent_lock,
        "parent_lock_path": parent_lock_path,
        "conflicting_locks": conflicting_locks,
        "compose_multi": compose_multi,
        "compose_services": compose_services,
        "compose_file": compose_file,
        "external_db_hits": sorted(set(external_db_hits)),
        "browser_hits": sorted(set(browser_hits)),
        "heavy_gpu_hits": sorted(set(heavy_gpu_hits)),
        "dockerfile_apt_hits": sorted(set(dockerfile_apt_hits)),
        "serverless_hits": sorted(set(serverless_hits)),
        "oauth_hits": sorted(set(oauth_hits)),
        "git_dep_hits": sorted(set(git_dep_hits)),
        "has_conda_only": has_conda_only,
        "has_infra_dirs": sorted(set(has_infra_dirs)),
        "dual_stack": (
            (has_frontend_dir and has_backend_dir)
            or (root_has_py and child_has_js and has_frontend_dir)
            or (root_has_js and child_has_py and has_backend_dir)
            or (child_has_py and child_has_js and not has_local_manifest)
        ),
        "subproject_dirs": subproject_dirs,
        "workspace_packages": sorted(set(workspace_packages)),
        "is_workspace_root": is_workspace_root,
        "uses_sqlite": bool(all_runtime_deps & _SQLITE_PACKAGES),
        "has_llm_sdk_signals": has_llm_sdk_signals,
    }


def _pyproject_has_workspace(path: Path) -> bool:
    text = _read_small_text(path)
    if not text:
        return False
    if tomllib is None:
        return "[tool.uv.workspace]" in text and "members" in text
    try:
        data = tomllib.loads(text)
    except (ValueError, TypeError):
        return False
    tool = data.get("tool")
    if not isinstance(tool, Mapping):
        return False
    uv = tool.get("uv")
    if not isinstance(uv, Mapping):
        return False
    ws = uv.get("workspace")
    return isinstance(ws, Mapping) and bool(ws.get("members"))


def _package_json_has_workspaces(path: Path) -> bool:
    text = _read_small_text(path)
    if not text:
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, Mapping):
        return False
    ws = data.get("workspaces")
    if isinstance(ws, list):
        return len(ws) > 0
    if isinstance(ws, Mapping):
        return bool(ws.get("packages"))
    return False


_JS_FALLBACK_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_FALLBACK_SKIP_DIRS = (
    PREBUILD_SKIP_DIRS
    | _TEST_SKIP_NAMES
    | frozenset({"public", "static", "styles", "components", "hooks", "ui", "coverage"})
)
_JS_FALLBACK_MAX_FILES = 300
_JS_FALLBACK_MAX_FILE_BYTES = 256 * 1024
_JS_IGNORED_ENV_NAMES = frozenset(
    {
        "NODE_ENV",
        "PORT",
        "HOST",
        "HOSTNAME",
        "PWD",
        "HOME",
        "PATH",
        "CI",
        "TZ",
        "DEBUG",
        "VERCEL",
        "VERCEL_URL",
        "VERCEL_ENV",
        "VERCEL_REGION",
        "NEXT_RUNTIME",
        "NEXT_PHASE",
        "NODE_OPTIONS",
        "LOG_LEVEL",
        "BASE_URL",
        "APP_URL",
        "SITE_URL",
    }
)
_JS_ENV_PLACEHOLDER_RE = re.compile(
    r"^(?:your[_ -]|add\s+your|replace[_ -]|changeme|placeholder|xxx+|"
    r"sk-[.x*]+|pk-[.x*]+|<[^>]+>|enter[_ -]|paste[_ -]|put[_ -]|insert[_ -]|todo\b|"
    r"[a-z0-9_]*api[_ -]?key[_ -]?here)",
    re.IGNORECASE,
)
_JS_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]{1,127})\s*=\s*(.*)$")
_JS_ENV_READ_RE = re.compile(
    r"""(?<![\w$.])(?:(?:globalThis|global)\.)?(?:process\.env|import\.meta\.env|Bun\.env)"""
    r"""(?:\.([A-Z][A-Z0-9_]{1,127})\b|\[\s*["'`]([A-Z][A-Z0-9_]{1,127})["'`]\s*\])"""
    r"""|(?<![\w$.])Deno\.env\.get\(\s*["'`]([A-Z][A-Z0-9_]{1,127})["'`]\s*\)"""
)
_JS_ENV_DESTRUCT_RE = re.compile(
    r"""(?<![\w$])(?:const|let|var)\s*\{([^{}]{1,2000})\}\s*=\s*(?:(?:globalThis|global)\.)?process\.env\b"""
)
_JS_ENV_DESTRUCT_ENTRY_RE = re.compile(
    r"""\s*([A-Z][A-Z0-9_]{1,127})\s*(?::\s*([A-Za-z_$][\w$]*)\s*)?(=)?"""
)
_JS_EMPTY_STRING_FALLBACK_RE = re.compile(r"""^\s*(?:\?\?|\|\|)\s*(?:""|''|``)""")
_JS_FALLBACK_OP_RE = re.compile(r"""^\s*(?:\?\?|\|\||\?(?!\?|\.))""")
_JS_COMPARE_OP_RE = re.compile(r"""^\s*(?:===?|!==?|[<>]=?|\bin\b)""")
_JS_ASSERT_OP_RE = re.compile(r"""^!(?!=)""")
_JS_IF_COND_BEFORE_RE = re.compile(r"""(?:^|[;\n{])\s*(?:else\s+)?if\s*\(\s*!?\s*\Z""")
_JS_NEGATED_IF_BEFORE_RE = re.compile(
    r"""(?:^|[;\n{])\s*(?:else\s+)?if\s*\(\s*!\s*\Z"""
)
_JS_GUARD_THROW_RE = re.compile(
    r"""^[^;{}&|]{0,200}\)\s*(?:\{[^{}]{0,250}?)?(?:throw\b|process\.exit\s*\()"""
)
_JS_BIND_BEFORE_RE = re.compile(
    r"""(?<![\w$])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\Z"""
)
_JS_CRED_KEY_BEFORE_RE = re.compile(
    r"""\b(?:apiKey|api_key|token|secret|password)\s*[:=]\s*\Z""", re.IGNORECASE
)
_JS_NEXT_ROUTE_RE = re.compile(
    r"""(?:^|/)app/api/(?:.+/)?route\.(?:ts|tsx|js|jsx|mjs|cjs)$"""
)
_JS_ROUTE_HANDLER_RE = re.compile(
    r"""\bexport\s+(?:async\s+)?function\s+(?:POST|GET|PUT|PATCH)\b|\bexport\s+const\s+(?:POST|GET)\s*="""
)
_JS_FW_RULES: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "vercel_ai",
        re.compile(r"""from\s*["'](?:ai|@ai-sdk/|@openrouter/ai-sdk-provider)"""),
        re.compile(
            r"""\b(?:streamText|generateText|generateObject|streamObject|createUIMessageStream|createDataStreamResponse)\s*\("""
        ),
    ),
    (
        "langgraph",
        re.compile(r"""from\s*["']@langchain/langgraph"""),
        re.compile(r"""\b(?:new\s+StateGraph|createReactAgent|new\s+MessageGraph)\b"""),
    ),
    (
        "mastra",
        re.compile(r"""from\s*["'](?:@mastra/core|mastra)(?:["'/])"""),
        re.compile(r"""\bnew\s+(?:Agent|Mastra)\s*\("""),
    ),
    (
        "openai_agents",
        re.compile(r"""from\s*["']@openai/agents"""),
        re.compile(r"""\b(?:new\s+Agent|Agent\.create|run)\s*\("""),
    ),
    (
        "claude_agent_sdk",
        re.compile(r"""from\s*["']@anthropic-ai/claude-(?:agent|code)-sdk["']"""),
        re.compile(r"""\bquery\s*\("""),
    ),
    (
        "anthropic_sdk",
        re.compile(r"""from\s*["']@anthropic-ai/sdk["']"""),
        re.compile(r"""\b(?:messages\.(?:create|stream)|beta\.agents)\b"""),
    ),
    (
        "livekit",
        re.compile(r"""from\s*["']@livekit/agents"""),
        re.compile(r"""\b(?:defineAgent|cli\.runApp)\s*\("""),
    ),
    (
        "langchain",
        re.compile(r"""from\s*["'](?:@langchain/core|langchain)(?:["'/])"""),
        re.compile(
            r"""\b(?:createAgent|AgentExecutor|createToolCallingAgent|createOpenAIToolsAgent)\b"""
        ),
    ),
)
_JS_HTTP_SERVER_RE = re.compile(
    r"""from\s*["'](?:next/server|express|fastify|hono|koa|@hono/)"""
)
_JS_PRIMARY_ENTRY_NAMES = frozenset(
    {
        "route.ts",
        "route.js",
        "route.mjs",
        "index.ts",
        "index.js",
        "index.mjs",
        "server.ts",
        "server.js",
        "app.ts",
        "app.js",
        "main.ts",
        "main.js",
        "agent.ts",
        "agent.js",
    }
)


def _read_setting_or_env(name: str) -> str:
    try:
        from django.conf import settings as django_settings

        if django_settings.configured:
            val = getattr(django_settings, name, None)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
    except (ImportError, RuntimeError):
        pass
    return os.getenv(name, "").strip()


def _discover_alk_runner_python() -> str:
    for candidate in _ALK_RUNNER_CANDIDATE_PATHS:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return ""


def _alk_runner_python() -> str:
    configured = _read_setting_or_env("ALK_RUNNER_PYTHON")
    if configured:
        return configured
    return _discover_alk_runner_python()


def _has_tree_sitter() -> bool:
    try:
        return (
            importlib.util.find_spec("tree_sitter") is not None
            and importlib.util.find_spec("tree_sitter_typescript") is not None
        )
    except (ImportError, ValueError):
        return False


def _run_alk_static_analysis_subprocess(
    target_dir: Path,
    *,
    repo_root: Path,
    subfolder: str,
    use_llm_fallback: bool,
    llm_model: str | None = None,
) -> dict[str, Any] | None:
    if os.environ.get(_ALK_SUBPROCESS_GUARD_ENV) == "1":
        return None
    runner_python = _alk_runner_python()
    if not runner_python:
        return None
    if Path(runner_python).is_absolute():
        if not Path(runner_python).is_file():
            return None
        executable = runner_python
    else:
        resolved = shutil.which(runner_python)
        if not resolved:
            return None
        executable = resolved

    child_env: dict[str, str] = {
        _ALK_SUBPROCESS_GUARD_ENV: "1",
        "PYTHONSAFEPATH": "1",
    }
    for key in (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "VIRTUAL_ENV",
        "PYTHONPATH",
    ):
        val = os.environ.get(key)
        if val:
            child_env[key] = val
    if use_llm_fallback:
        for key in ("ANTHROPIC_API_KEY", "AGENTCC_BASE_URL", "AGENTCC_API_KEY"):
            val = _read_setting_or_env(key)
            if val:
                child_env[key] = val

    req_bytes = json.dumps(
        {
            "target_dir": str(target_dir),
            "repo_root": str(repo_root),
            "subfolder": subfolder,
            "use_llm_fallback": bool(use_llm_fallback),
            "llm_model": llm_model,
        }
    ).encode("utf-8")

    with tempfile.TemporaryDirectory(prefix="fa-alk-cwd-") as safe_cwd:
        try:
            proc = subprocess.Popen(
                [executable, "-P", "-c", _ALK_SUBPROCESS_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                cwd=safe_cwd,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "prebuild_gate_alk_subprocess_spawn_failed",
                error_type=type(exc).__name__,
                exc_info=True,
            )
            return None

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_bytes = 0
        stderr_bytes = 0
        timed_out = False
        stdout_overflow = False
        deadline = time.monotonic() + _ALK_SUBPROCESS_TIMEOUT_SECONDS
        sel = selectors.DefaultSelector()

        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(req_bytes)
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            if proc.stdout is not None:
                sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            if proc.stderr is not None:
                sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                events = sel.select(timeout=remaining)
                if not events:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    continue
                for key_obj, _mask in events:
                    stream_fd = key_obj.fd
                    try:
                        chunk = os.read(stream_fd, _ARCHIVE_READ_CHUNK_BYTES)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(key_obj.fileobj)
                        continue
                    if key_obj.data == "stdout":
                        stdout_bytes += len(chunk)
                        if stdout_bytes > _ALK_SUBPROCESS_MAX_STDOUT_BYTES:
                            stdout_overflow = True
                            break
                        stdout_chunks.append(chunk)
                    elif stderr_bytes < _ALK_SUBPROCESS_MAX_STDERR_BYTES:
                        keep = chunk[: _ALK_SUBPROCESS_MAX_STDERR_BYTES - stderr_bytes]
                        stderr_chunks.append(keep)
                        stderr_bytes += len(keep)
                if stdout_overflow:
                    break

            if not timed_out and not stdout_overflow:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            sel.close()
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    if timed_out:
        logger.warning(
            "prebuild_gate_alk_subprocess_timeout",
            timeout_seconds=_ALK_SUBPROCESS_TIMEOUT_SECONDS,
        )
        return None
    if stdout_overflow:
        logger.warning(
            "prebuild_gate_alk_subprocess_stdout_overflow",
            max_bytes=_ALK_SUBPROCESS_MAX_STDOUT_BYTES,
        )
        return None
    if proc.returncode != 0:
        logger.warning(
            "prebuild_gate_alk_subprocess_nonzero",
            returncode=proc.returncode,
            stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace").strip(),
        )
        return None
    if not stdout_chunks:
        logger.warning("prebuild_gate_alk_subprocess_empty_stdout")
        return None
    try:
        parsed = json.loads(b"".join(stdout_chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.warning(
            "prebuild_gate_alk_subprocess_invalid_json",
            error_type=type(exc).__name__,
        )
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _strip_js_comments(text: str) -> str:
    kept: list[str] = []
    quote = ""
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if quote:
            kept.append(ch)
            if ch == "\\" and index + 1 < length:
                kept.append(text[index + 1])
                index += 2
                continue
            if ch == quote or (ch == "\n" and quote != "`"):
                quote = ""
            index += 1
            continue
        if ch == "/" and index + 1 < length and text[index + 1] == "/":
            nl = text.find("\n", index + 2)
            index = length if nl == -1 else nl
            continue
        if ch == "/" and index + 1 < length and text[index + 1] == "*":
            close = text.find("*/", index + 2)
            block = text[index:] if close == -1 else text[index : close + 2]
            newlines = block.count("\n")
            kept.append(" " + ("\n" * newlines) if newlines else " ")
            index = length if close == -1 else close + 2
            continue
        if ch in "'\"`":
            quote = ch
        kept.append(ch)
        index += 1
    return "".join(kept)


def _read_env_template_vars(target_dir: Path) -> tuple[set[str], set[str]]:
    placeholders: set[str] = set()
    defaults: set[str] = set()
    for name in sorted(_ENV_TEMPLATE_NAMES):
        candidate = target_dir / name
        if not candidate.is_file():
            continue
        text = _read_small_text(candidate)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _JS_ENV_LINE_RE.match(line)
            if match is None:
                continue
            key = match.group(1)
            if key in _JS_IGNORED_ENV_NAMES:
                continue
            raw_val = match.group(2).strip()
            if (
                raw_val
                and raw_val[0] in ("'", '"')
                and raw_val[-1] == raw_val[0]
                and len(raw_val) >= 2
            ):
                val = raw_val[1:-1].strip()
            else:
                val = raw_val.split("#", 1)[0].strip()
            if _JS_ENV_PLACEHOLDER_RE.match(val):
                placeholders.add(key)
            else:
                defaults.add(key)
    return placeholders, defaults - placeholders


def _is_ignored_js_env(name: str) -> bool:
    if name in _JS_IGNORED_ENV_NAMES:
        return True
    if name.startswith("NEXT_PUBLIC_") and not name.endswith(
        ("_API_KEY", "_TOKEN", "_SECRET")
    ):
        return True
    return name.startswith(("NPM_", "BUN_", "PNPM_", "YARN_"))


def _js_ts_env_reads_detailed(code: str) -> tuple[set[str], set[str], set[str]]:
    required: set[str] = set()
    explicit_optional: set[str] = set()
    bare_optional: set[str] = set()
    var_guards: set[str] = set()
    for gmatch in re.finditer(
        r"""\bif\s*\(\s*!\s*([A-Za-z_$][\w$]*)\s*\)\s*(?:\{[^{}]{0,250}?)?(?:throw\b|process\.exit\s*\()""",
        code,
    ):
        var_guards.add(gmatch.group(1))

    for match in _JS_ENV_READ_RE.finditer(code):
        name = next((grp for grp in match.groups() if grp is not None), "")
        if not name or _is_ignored_js_env(name):
            continue
        start, end = match.start(), match.end()
        before = code[max(0, start - 64) : start]
        after = code[end : min(len(code), end + 240)]
        if _JS_ASSERT_OP_RE.match(after):
            required.add(name)
        elif _JS_NEGATED_IF_BEFORE_RE.search(before):
            if _JS_GUARD_THROW_RE.match(after):
                required.add(name)
            else:
                explicit_optional.add(name)
        elif _JS_EMPTY_STRING_FALLBACK_RE.match(after):
            bind_m = _JS_BIND_BEFORE_RE.search(before)
            if _JS_CRED_KEY_BEFORE_RE.search(before) or (
                bind_m is not None and bind_m.group(1) in var_guards
            ):
                required.add(name)
            else:
                explicit_optional.add(name)
        elif _JS_FALLBACK_OP_RE.match(after):
            explicit_optional.add(name)
        elif _JS_IF_COND_BEFORE_RE.search(before):
            explicit_optional.add(name)
        elif _JS_COMPARE_OP_RE.match(after):
            explicit_optional.add(name)
        elif _JS_CRED_KEY_BEFORE_RE.search(before):
            required.add(name)
        else:
            bind_m = _JS_BIND_BEFORE_RE.search(before)
            if bind_m is not None and bind_m.group(1) in var_guards:
                required.add(name)
            else:
                bare_optional.add(name)

    for dmatch in _JS_ENV_DESTRUCT_RE.finditer(code):
        for item in dmatch.group(1).split(","):
            entry_m = _JS_ENV_DESTRUCT_ENTRY_RE.match(item)
            if entry_m is None:
                continue
            key = entry_m.group(1)
            if _is_ignored_js_env(key):
                continue
            bound_name = entry_m.group(2) or key
            if entry_m.group(3):
                explicit_optional.add(key)
            elif bound_name in var_guards:
                required.add(key)
            else:
                bare_optional.add(key)
    return (
        required,
        explicit_optional - required,
        bare_optional - required - explicit_optional,
    )


def _js_ts_env_reads(code: str) -> tuple[set[str], set[str]]:
    required, explicit_optional, bare_optional = _js_ts_env_reads_detailed(code)
    return required, explicit_optional | bare_optional


def _detect_js_ts_agent_fallback(target_dir: Path) -> dict[str, Any] | None:
    pkg_json_path = target_dir / "package.json"
    pkg_data: dict[str, Any] = {}
    if pkg_json_path.is_file():
        try:
            loaded = json.loads(_read_small_text(pkg_json_path))
            if isinstance(loaded, Mapping):
                pkg_data = dict(loaded)
        except ValueError:
            pkg_data = {}

    pkg_deps: dict[str, str] = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        raw_sec = pkg_data.get(section)
        if isinstance(raw_sec, Mapping):
            for dep_k, dep_v in raw_sec.items():
                pkg_deps[str(dep_k).lower()] = str(dep_v or "")
    raw_scripts = pkg_data.get("scripts")
    pkg_scripts = dict(raw_scripts) if isinstance(raw_scripts, Mapping) else {}

    js_files: list[tuple[str, str]] = []
    has_ts = False
    for dirpath, dirnames, filenames in os.walk(target_dir, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _JS_FALLBACK_SKIP_DIRS and not d.startswith(".")
        )
        rel_dir = os.path.relpath(dirpath, target_dir)
        for fname in sorted(filenames):
            low = fname.lower()
            if not low.endswith(_JS_FALLBACK_SUFFIXES):
                continue
            if ".test." in low or ".spec." in low or low.endswith(".d.ts"):
                continue
            full = Path(dirpath) / fname
            if full.is_symlink() or not full.is_file():
                continue
            try:
                if full.stat().st_size > _JS_FALLBACK_MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = fname if rel_dir == "." else f"{rel_dir.replace(os.sep, '/')}/{fname}"
            if low.endswith((".ts", ".tsx", ".mts", ".cts")):
                has_ts = True
            text = _read_small_text(full)
            if text:
                js_files.append((rel, _strip_js_comments(text)))
            if len(js_files) >= _JS_FALLBACK_MAX_FILES:
                break
        if len(js_files) >= _JS_FALLBACK_MAX_FILES:
            break

    if not js_files:
        return None

    fw_hits: dict[str, list[str]] = {}
    next_api_routes: list[str] = []
    has_http_server = "next" in pkg_deps
    all_req_env: set[str] = set()
    all_explicit_opt_env: set[str] = set()
    all_bare_opt_env: set[str] = set()

    for rel, code in js_files:
        if _JS_HTTP_SERVER_RE.search(code):
            has_http_server = True
        if _JS_NEXT_ROUTE_RE.search(rel) and _JS_ROUTE_HANDLER_RE.search(code):
            next_api_routes.append(rel)
        for fw_name, imp_re, call_re in _JS_FW_RULES:
            if imp_re.search(code) and call_re.search(code):
                fw_hits.setdefault(fw_name, []).append(rel)
        f_req, f_exp_opt, f_bare_opt = _js_ts_env_reads_detailed(code)
        all_req_env |= f_req
        all_explicit_opt_env |= f_exp_opt
        all_bare_opt_env |= f_bare_opt

    if not fw_hits:
        return None

    is_published_sdk = (
        pkg_data
        and pkg_data.get("private") is not True
        and bool(pkg_data.get("exports") or pkg_data.get("types"))
        and not next_api_routes
        and "start" not in pkg_scripts
        and "dev" not in pkg_scripts
    )
    if is_published_sdk:
        return None

    primary_fw = next(
        (fw_name for fw_name, _, _ in _JS_FW_RULES if fw_name in fw_hits),
        next(iter(fw_hits)),
    )
    secondary_fws = [fw for fw in fw_hits if fw != primary_fw]
    matched_files = sorted(
        set(next_api_routes) | {rel for files in fw_hits.values() for rel in files},
        key=lambda p: (
            0 if p in next_api_routes else 1,
            0 if posixpath.basename(p).lower() in _JS_PRIMARY_ENTRY_NAMES else 1,
            p.count("/"),
            p,
        ),
    )
    entrypoints = matched_files[:4]

    placeholder_env, default_env = _read_env_template_vars(target_dir)
    req_env = sorted(all_req_env)
    opt_env = sorted(
        (all_explicit_opt_env | all_bare_opt_env | placeholder_env | default_env)
        - all_req_env
    )
    all_env = sorted(all_req_env | set(opt_env))

    if (target_dir / "bun.lock").is_file() or (target_dir / "bun.lockb").is_file():
        install_family, install_cmd, run_prefix = "bun", "bun install", "bun run"
    elif (target_dir / "pnpm-lock.yaml").is_file():
        install_family, install_cmd, run_prefix = "pnpm", "pnpm install", "pnpm run"
    elif (target_dir / "yarn.lock").is_file():
        install_family, install_cmd, run_prefix = "yarn", "yarn install", "yarn"
    elif pkg_json_path.is_file():
        install_family, install_cmd, run_prefix = "npm", "npm install", "npm run"
    else:
        install_family, install_cmd, run_prefix = "none", "", ""

    start_cmd = ""
    if "start" in pkg_scripts and run_prefix:
        start_cmd = "npm start" if install_family == "npm" else f"{run_prefix} start"
    elif "dev" in pkg_scripts and run_prefix:
        start_cmd = f"{run_prefix} dev"

    run_mode_kind = "http" if (next_api_routes or has_http_server) else "cli"
    language = "typescript" if has_ts else "javascript"

    return {
        "agent_found": True,
        "agent_confidence": "high" if next_api_routes else "medium",
        "has_llm_or_agent_signals": True,
        "structural_negative_reason": "",
        "entrypoints": entrypoints,
        "candidate_entrypoints": matched_files[:10],
        "framework": primary_fw,
        "framework_version": None,
        "secondary_frameworks": secondary_fws,
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": req_env,
            "optional": opt_env,
            "either_or_groups": [],
            "all_names": all_env,
            "evidence": {},
            "confidence": "medium",
        },
        "run_mode": {
            "mode": run_mode_kind,
            "install_command": install_cmd,
            "install_family": install_family,
            "start_command": start_cmd,
            "language": language,
            "runtime_version": None,
            "port": 3000 if "next" in pkg_deps else None,
            "has_dockerfile": (target_dir / "Dockerfile").is_file(),
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [],
            "runtime_blocks": [],
            "confidence": "medium",
        },
        "agents": [],
        "truncated": False,
        "confidence": {"overall": "medium", "framework": "high"},
        "evidence": entrypoints[:3],
        "_analyzer_unavailable": False,
    }


_PY_FALLBACK_MAX_FILES = 300
_PY_FALLBACK_MAX_FILE_BYTES = 256 * 1024
_PY_FALLBACK_SKIP_DIRS = _JS_FALLBACK_SKIP_DIRS | frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "docs",
        "doc",
        "migrations",
    }
)
_PY_PRIMARY_ENTRY_NAMES = frozenset(
    {
        "agent.py",
        "main.py",
        "app.py",
        "server.py",
        "graph.py",
        "crew.py",
        "bot.py",
        "run.py",
        "cli.py",
    }
)
_PY_AGENT_FILENAME_STEMS = frozenset(
    {"agent", "agents", "bot", "graph", "crew", "workflow", "assistant", "copilot"}
)
_PY_HTTP_IMPORTS = frozenset(
    {
        "fastapi",
        "flask",
        "starlette",
        "aiohttp",
        "uvicorn",
        "gunicorn",
        "gradio",
        "streamlit",
    }
)
_PY_FW_RULES: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    (
        "langgraph",
        frozenset({"langgraph"}),
        frozenset({"StateGraph", "create_react_agent", "MessageGraph"}),
    ),
    ("crewai", frozenset({"crewai"}), frozenset({"Crew", "Agent"})),
    ("openai_agents", frozenset({"agents"}), frozenset({"Agent", "Runner"})),
    ("pydantic_ai", frozenset({"pydantic_ai"}), frozenset({"Agent"})),
    ("google_adk", frozenset({"google.adk"}), frozenset({"LlmAgent", "Agent"})),
    (
        "autogen",
        frozenset({"autogen", "autogen_agentchat", "pyautogen"}),
        frozenset(
            {"AssistantAgent", "ConversableAgent", "GroupChat", "RoundRobinGroupChat"}
        ),
    ),
    (
        "llamaindex",
        frozenset({"llama_index"}),
        frozenset({"ReActAgent", "FunctionAgent", "OpenAIAgent", "AgentWorkflow"}),
    ),
    (
        "livekit",
        frozenset({"livekit"}),
        frozenset({"Agent", "AgentSession", "VoicePipelineAgent", "JobContext"}),
    ),
    ("pipecat", frozenset({"pipecat"}), frozenset({"Pipeline", "PipelineTask"})),
    (
        "smolagents",
        frozenset({"smolagents"}),
        frozenset(
            {
                "CodeAgent",
                "ToolCallingAgent",
                "MultiStepAgent",
                "ManagedAgent",
                "ReactCodeAgent",
                "ReactJsonAgent",
            }
        ),
    ),
    ("strands", frozenset({"strands"}), frozenset({"Agent", "BedrockModel"})),
    (
        "langchain",
        frozenset(
            {
                "langchain",
                "langchain_core",
                "langchain_openai",
                "langchain_anthropic",
                "langchain_aws",
                "langchain_google_vertexai",
                "langchain_google_genai",
            }
        ),
        frozenset(
            {
                "AgentExecutor",
                "create_tool_calling_agent",
                "create_openai_tools_agent",
                "create_react_agent",
                "bind_tools",
                "ChatBedrock",
                "ChatBedrockConverse",
                "ChatVertexAI",
                "ChatGoogleGenerativeAI",
            }
        ),
    ),
    (
        "anthropic_sdk",
        frozenset({"anthropic"}),
        frozenset({"Anthropic", "AsyncAnthropic"}),
    ),
    (
        "custom_loop",
        frozenset({"boto3", "botocore"}),
        frozenset(
            {
                "converse",
                "converse_stream",
                "invoke_model",
                "invoke_model_with_response_stream",
                "invoke_agent",
            }
        ),
    ),
    (
        "custom_loop",
        frozenset(
            {
                "vertexai",
                "google.cloud.aiplatform",
                "google.genai",
                "google.generativeai",
            }
        ),
        frozenset(
            {
                "GenerativeModel",
                "start_chat",
                "generate_content",
                "generate_content_stream",
                "ReasoningEngine",
                "AdkApp",
            }
        ),
    ),
    (
        "custom_loop",
        frozenset({"huggingface_hub", "transformers"}),
        frozenset(
            {
                "InferenceClient",
                "AsyncInferenceClient",
                "chat_completion",
                "text_generation",
                "ReactCodeAgent",
                "ReactJsonAgent",
                "CodeAgent",
                "ToolCallingAgent",
                "AutoModelForCausalLM",
            }
        ),
    ),
    (
        "custom_loop",
        frozenset({"openai", "litellm", "groq", "mistralai"}),
        frozenset({"OpenAI", "AsyncOpenAI", "completion", "Groq", "Mistral"}),
    ),
)
_WEB_LLM_SIGNAL_TOKENS = frozenset(
    {
        "openai",
        "anthropic",
        "langgraph",
        "langchain",
        "langchain_core",
        "langchain_openai",
        "langchain_anthropic",
        "langchain_aws",
        "langchain_google_vertexai",
        "langchain_google_genai",
        "crewai",
        "pydantic_ai",
        "autogen",
        "autogen_agentchat",
        "llama_index",
        "llamaindex",
        "livekit",
        "pipecat",
        "litellm",
        "groq",
        "mistralai",
        "cohere",
        "google_adk",
        "adk",
        "vertexai",
        "aiplatform",
        "google_genai",
        "google_generativeai",
        "bedrock",
        "boto3",
        "botocore",
        "huggingface_hub",
        "transformers",
        "agents",
        "agno",
        "smolagents",
        "strands",
        "dspy",
        "haystack",
        "semantic_kernel",
        "browser_use",
        "vapi",
        "retell",
        "mcp",
        "fastmcp",
        "claude_agent_sdk",
        "mastra",
        "voltagent",
        "ai",
    }
)
_PY_IGNORED_ENV_NAMES = _JS_IGNORED_ENV_NAMES | frozenset(
    {"PYTHONPATH", "PYTHONUNBUFFERED", "VIRTUAL_ENV", "USER", "SHELL", "LANG", "TERM"}
)


def _is_main_if_node(node: ast.If) -> bool:
    test = node.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _is_os_environ_expr(
    node: ast.AST,
    *,
    os_aliases: set[str],
    environ_names: set[str],
) -> bool:
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id in os_aliases
    ):
        return True
    return isinstance(node, ast.Name) and node.id in environ_names


def _py_ast_inspect(
    code: str,
) -> tuple[set[str], set[str], set[str], set[str], bool, bool]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return set(), set(), set(), set(), False, False
    imports: set[str] = set()
    submodules: set[str] = set()
    names: set[str] = set()
    req_env: set[str] = set()
    opt_env: set[str] = set()
    written_env: set[str] = set()
    os_aliases: set[str] = {"os"}
    environ_names: set[str] = set()
    getenv_names: set[str] = set()
    has_main = False
    guarded_nodes: set[int] = set()
    try_star_type = getattr(ast, "TryStar", None)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                imports.add(top)
                submodules.add(alias.name)
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                top = node.module.split(".")[0]
                imports.add(top)
                submodules.add(node.module)
                if node.module == "google":
                    for a in node.names:
                        if a.name in ("adk", "genai", "generativeai"):
                            submodules.add(f"google.{a.name}")
                elif node.module == "google.cloud":
                    for a in node.names:
                        if a.name == "aiplatform":
                            submodules.add("google.cloud.aiplatform")
                elif node.module == "os":
                    for a in node.names:
                        if a.name == "environ":
                            environ_names.add(a.asname or "environ")
                        elif a.name == "getenv":
                            getenv_names.add(a.asname or "getenv")
            for alias in node.names:
                names.add(alias.name)

    def _mark_subtree(root: ast.AST) -> None:
        for sub in ast.walk(root):
            guarded_nodes.add(id(sub))

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Try)
            or (try_star_type is not None and isinstance(node, try_star_type))
        ) and node.handlers:
            for stmt in (*node.body, *node.handlers, *node.orelse):
                _mark_subtree(stmt)
        elif isinstance(node, ast.If):
            if _is_main_if_node(node):
                has_main = True
                for stmt in node.orelse:
                    _mark_subtree(stmt)
            else:
                for stmt in (*node.body, *node.orelse):
                    _mark_subtree(stmt)
        elif isinstance(node, ast.IfExp):
            _mark_subtree(node.body)
            _mark_subtree(node.orelse)
        elif isinstance(node, ast.BoolOp):
            for value in node.values[1:]:
                _mark_subtree(value)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
                if (
                    node.func.id in getenv_names
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    env_name = node.args[0].value.strip()
                    if env_name and env_name not in _PY_IGNORED_ENV_NAMES:
                        opt_env.add(env_name)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
                if (
                    node.func.attr == "getenv"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in os_aliases
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    env_name = node.args[0].value.strip()
                    if env_name and env_name not in _PY_IGNORED_ENV_NAMES:
                        opt_env.add(env_name)
                elif (
                    node.func.attr in ("get", "setdefault", "pop")
                    and _is_os_environ_expr(
                        node.func.value,
                        os_aliases=os_aliases,
                        environ_names=environ_names,
                    )
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    env_name = node.args[0].value.strip()
                    if env_name and env_name not in _PY_IGNORED_ENV_NAMES:
                        if node.func.attr == "setdefault":
                            written_env.add(env_name)
                            opt_env.add(env_name)
                        elif (
                            node.func.attr == "get"
                            or len(node.args) >= 2
                            or bool(node.keywords)
                            or id(node) in guarded_nodes
                        ):
                            opt_env.add(env_name)
                        else:
                            req_env.add(env_name)
        elif isinstance(node, ast.Subscript):
            if (
                _is_os_environ_expr(
                    node.value,
                    os_aliases=os_aliases,
                    environ_names=environ_names,
                )
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                env_name = node.slice.value.strip()
                if env_name and env_name not in _PY_IGNORED_ENV_NAMES:
                    if isinstance(node.ctx, ast.Store):
                        written_env.add(env_name)
                    elif isinstance(node.ctx, ast.Load):
                        if id(node) in guarded_nodes:
                            opt_env.add(env_name)
                        else:
                            req_env.add(env_name)

    req_env -= written_env
    has_http = bool(imports & _PY_HTTP_IMPORTS)
    return imports | submodules, names, req_env, opt_env - req_env, has_http, has_main


def _manifest_has_web_llm_signal(target_dir: Path) -> bool:
    for fname in (
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "package.json",
    ):
        cand = target_dir / fname
        if not cand.is_file() or cand.is_symlink():
            continue
        text = _read_small_text(cand).lower()
        for tok in _WEB_LLM_SIGNAL_TOKENS:
            if tok == "ai":
                if fname == "package.json" and '"ai"' in text:
                    return True
                continue
            if re.search(
                rf"(?<![a-z0-9_]){re.escape(tok.replace('_', '[-_]'))}(?![a-z0-9_])",
                text,
            ):
                return True
    return False


def _detect_python_or_non_agent_fallback(target_dir: Path) -> dict[str, Any]:
    fw_hits: dict[str, list[str]] = {}
    all_req_env: set[str] = set()
    all_opt_env: set[str] = set()
    has_http = False
    has_main = False
    has_llm_signal = _manifest_has_web_llm_signal(target_dir)
    hit_file_cap = False
    py_count = 0
    js_count = 0

    if (target_dir / "langgraph.json").is_file() or (
        target_dir / "root_agent.yaml"
    ).is_file():
        has_llm_signal = True

    for dirpath, dirnames, filenames in os.walk(target_dir, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _PY_FALLBACK_SKIP_DIRS and not d.startswith(".")
        )
        rel_dir = os.path.relpath(dirpath, target_dir)
        for fname in sorted(filenames):
            low = fname.lower()
            full = Path(dirpath) / fname
            if full.is_symlink() or not full.is_file():
                continue
            if low.endswith(_JS_FALLBACK_SUFFIXES):
                js_count += 1
                if js_count > _JS_FALLBACK_MAX_FILES:
                    hit_file_cap = True
                    continue
                if (
                    ".test." not in low
                    and ".spec." not in low
                    and not low.endswith(".d.ts")
                ):
                    text = _read_small_text(full)
                    for _fw, imp_re, _call_re in _JS_FW_RULES:
                        if imp_re.search(text):
                            has_llm_signal = True
                continue
            if not low.endswith(".py"):
                continue
            if (
                low.startswith("test_")
                or low.endswith("_test.py")
                or low == "conftest.py"
            ):
                continue
            stem = low[:-3]
            if stem in _PY_AGENT_FILENAME_STEMS:
                has_llm_signal = True
            py_count += 1
            if py_count > _PY_FALLBACK_MAX_FILES:
                hit_file_cap = True
                break
            try:
                if full.stat().st_size > _PY_FALLBACK_MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = fname if rel_dir == "." else f"{rel_dir.replace(os.sep, '/')}/{fname}"
            code = _read_small_text(full)
            if not code:
                continue
            imports, names, f_req, f_opt, f_http, f_main = _py_ast_inspect(code)
            has_http = has_http or f_http
            has_main = has_main or f_main
            all_req_env |= f_req
            all_opt_env |= f_opt
            top_imports = {imp.split(".")[0] for imp in imports}
            if top_imports & _WEB_LLM_SIGNAL_TOKENS or any(
                imp.startswith(
                    (
                        "google.adk",
                        "google.genai",
                        "google.generativeai",
                        "google.cloud.aiplatform",
                    )
                )
                for imp in imports
            ):
                has_llm_signal = True
            for fw_name, req_imps, req_names in _PY_FW_RULES:
                matched_imp = any(
                    imp in top_imports
                    or any(mod == imp or mod.startswith(f"{imp}.") for mod in imports)
                    for imp in req_imps
                )
                if matched_imp and (names & req_names):
                    fw_hits.setdefault(fw_name, []).append(rel)
        if hit_file_cap:
            break

    if fw_hits:
        primary_fw = next(
            (fw_name for fw_name, _, _ in _PY_FW_RULES if fw_name in fw_hits),
            next(iter(fw_hits)),
        )
        secondary_fws = [fw for fw in fw_hits if fw != primary_fw]
        matched_files = sorted(
            {rel for files in fw_hits.values() for rel in files},
            key=lambda p: (
                0 if posixpath.basename(p).lower() in _PY_PRIMARY_ENTRY_NAMES else 1,
                p.count("/"),
                p,
            ),
        )
        entrypoints = matched_files[:4]
        req_env = sorted(all_req_env)
        opt_env = sorted(all_opt_env - set(req_env))
        if (target_dir / "uv.lock").is_file():
            install_family, install_cmd = "uv", "uv sync"
        elif (target_dir / "poetry.lock").is_file():
            install_family, install_cmd = "poetry", "poetry install"
        elif (target_dir / "requirements.txt").is_file():
            install_family, install_cmd = "pip", "pip install -r requirements.txt"
        elif (target_dir / "pyproject.toml").is_file():
            install_family, install_cmd = "pip", "pip install -e ."
        else:
            install_family, install_cmd = "none", ""
        run_mode_kind = "http" if has_http else ("cli" if has_main else "library")
        start_cmd = (
            f"python {entrypoints[0]}"
            if (entrypoints and has_main and not has_http)
            else ""
        )
        return {
            "agent_found": True,
            "agent_confidence": "high" if primary_fw != "custom_loop" else "medium",
            "has_llm_or_agent_signals": True,
            "structural_negative_reason": "",
            "entrypoints": entrypoints,
            "candidate_entrypoints": matched_files[:10],
            "framework": primary_fw,
            "framework_version": None,
            "secondary_frameworks": secondary_fws,
            "tools": [],
            "tool_names": [],
            "prompt": {
                "has_prompt": False,
                "prompt_text": "",
                "prompt_files": [],
                "prompt_source": "",
                "evidence": [],
                "confidence": "low",
            },
            "env_vars": {
                "required": req_env,
                "optional": opt_env,
                "either_or_groups": [],
                "all_names": sorted(set(req_env) | set(opt_env)),
                "evidence": {},
                "confidence": "medium",
            },
            "run_mode": {
                "mode": run_mode_kind,
                "install_command": install_cmd,
                "install_family": install_family,
                "start_command": start_cmd,
                "language": "python",
                "runtime_version": None,
                "port": None,
                "has_dockerfile": (target_dir / "Dockerfile").is_file(),
                "has_compose": (target_dir / "docker-compose.yml").is_file()
                or (target_dir / "docker-compose.yaml").is_file(),
                "runtime_supported": True,
                "runtime_warnings": [],
                "runtime_blocks": [],
                "confidence": "medium",
            },
            "agents": [],
            "truncated": False,
            "confidence": {"overall": "medium"},
            "evidence": [],
        }

    return {
        "agent_found": False,
        "agent_confidence": "low",
        "has_llm_or_agent_signals": bool(has_llm_signal),
        "structural_negative_reason": "",
        "entrypoints": [],
        "candidate_entrypoints": [],
        "framework": "none",
        "framework_version": None,
        "secondary_frameworks": [],
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
        "run_mode": {
            "mode": "none",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "python"
            if py_count
            else ("javascript" if js_count else "unknown"),
            "runtime_version": None,
            "port": None,
            "has_dockerfile": (target_dir / "Dockerfile").is_file(),
            "has_compose": (target_dir / "docker-compose.yml").is_file()
            or (target_dir / "docker-compose.yaml").is_file(),
            "runtime_supported": True,
            "runtime_warnings": [],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "agents": [],
        "truncated": hit_file_cap,
        "confidence": {"overall": "low"},
        "evidence": [],
        "_fallback_only": True,
    }


def _unavailable_analysis_result(*, fault_code: str = "") -> dict[str, Any]:
    res: dict[str, Any] = {
        "agent_found": False,
        "entrypoints": [],
        "framework": "none",
        "framework_version": None,
        "secondary_frameworks": [],
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
        "run_mode": {
            "mode": "none",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "unknown",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "agents": [],
        "truncated": False,
        "confidence": {"overall": "low"},
        "evidence": [],
        "_analyzer_unavailable": True,
    }
    if fault_code:
        res["_analyzer_fault"] = fault_code
    return res


def _run_alk_static_analysis(
    target_dir: Path,
    *,
    repo_root: Path,
    subfolder: str,
    use_llm_fallback: bool,
    llm_model: str | None = None,
) -> dict[str, Any]:
    raw_result: dict[str, Any] | None = None
    ran_via_subprocess = False
    fault_code = ""
    try:
        from fi.alk.harness.static_analyzer import analyze_target
    except ImportError:
        sub_result = _run_alk_static_analysis_subprocess(
            target_dir,
            repo_root=repo_root,
            subfolder=subfolder,
            use_llm_fallback=use_llm_fallback,
            llm_model=llm_model,
        )
        if sub_result is not None:
            raw_result = sub_result
            ran_via_subprocess = True
    else:
        try:
            raw = analyze_target(
                target_dir,
                repo_root=repo_root,
                subfolder=subfolder,
                use_llm_fallback=use_llm_fallback,
                llm_model=llm_model,
            )
            if isinstance(raw, Mapping):
                raw_result = dict(raw)
        except _ANALYZER_FAULT_ERRORS as exc:
            fault_code = type(exc).__name__
            logger.warning(
                "prebuild_gate_alk_analyzer_fault",
                error_type=fault_code,
                exc_info=True,
            )

    if raw_result is None and not fault_code:
        try:
            from fi.alk.harness.framework_detection import detect_framework
            from fi.alk.harness.scan_document import Row, finish
            from fi.alk.harness.scan_folders import _framework, _unknown
            from fi.alk.harness.scan_walk import walk_repo

            deadline = time.monotonic() + 15.0
            walk = walk_repo(
                target_dir,
                deadline=deadline,
                upload=False,
                clock=time.monotonic,
                hazards={},
            )
            rows: list[Row] = []
            for cand in walk.agents:
                try:
                    fw_raw = detect_framework(
                        target_dir / cand.subfolder if cand.subfolder else target_dir,
                        repo_root=repo_root,
                        package_dir=None,
                        raise_faults=True,
                    )
                    fw = _framework(fw_raw)
                    finished = True
                except _ANALYZER_FAULT_ERRORS as exc:
                    logger.warning(
                        "prebuild_gate_framework_detect_fault",
                        subfolder=cand.subfolder,
                        error_type=type(exc).__name__,
                        exc_info=True,
                    )
                    fw = _unknown()
                    finished = False
                rows.append(Row(cand, fw, finished, False))
            body, _ = finish(
                rows=rows,
                root_name=target_dir.name,
                commit_sha=None,
                truncated=bool(
                    walk.more_than_fifty or walk.stopped or walk.paths_left_out > 0
                ),
                error=None,
                models_first=False,
            )
            doc = json.loads(body.decode("utf-8"))
            agents = doc.get("agents") or []
            first = agents[0] if agents else {}
            fw_obj = first.get("framework") if isinstance(first, Mapping) else {}
            fw_name = (
                str(fw_obj.get("label") or fw_obj.get("name") or "none")
                if isinstance(fw_obj, Mapping)
                else "none"
            )
            if not agents:
                fw_name = "none"
            raw_result = {
                "agent_found": bool(agents),
                "entrypoints": [
                    str(a.get("entry") or "")
                    for a in agents
                    if isinstance(a, Mapping) and a.get("entry")
                ],
                "framework": fw_name,
                "framework_version": fw_obj.get("version")
                if isinstance(fw_obj, Mapping)
                else None,
                "secondary_frameworks": [],
                "tools": [],
                "tool_names": [],
                "prompt": {
                    "has_prompt": False,
                    "prompt_text": "",
                    "prompt_files": [],
                    "prompt_source": "",
                    "evidence": [],
                    "confidence": "low" if agents else "high",
                },
                "env_vars": {
                    "required": list(first.get("required_env_names") or [])
                    if agents
                    else [],
                    "optional": [
                        name
                        for name in (first.get("env_names") or [])
                        if name not in set(first.get("required_env_names") or [])
                    ]
                    if agents
                    else [],
                    "either_or_groups": list(first.get("required_env_choices") or [])
                    if agents
                    else [],
                    "all_names": list(first.get("env_names") or []) if agents else [],
                    "evidence": {},
                    "confidence": "medium" if agents else "high",
                },
                "run_mode": {
                    "mode": "" if agents else "none",
                    "install_command": "",
                    "install_family": "none",
                    "start_command": "",
                    "language": "unknown",
                    "runtime_version": None,
                    "port": None,
                    "has_dockerfile": False,
                    "has_compose": False,
                    "runtime_supported": True,
                    "runtime_warnings": [],
                    "runtime_blocks": [],
                    "confidence": "low" if agents else "high",
                },
                "agents": agents,
                "truncated": bool(doc.get("truncated")),
                "confidence": {
                    "overall": str(
                        first.get("confidence") or ("medium" if agents else "high")
                    )
                },
                "evidence": list(first.get("evidence") or []) if agents else [],
            }
        except ImportError:
            raw_result = _unavailable_analysis_result()
        except _ANALYZER_FAULT_ERRORS as exc:
            fault_code = type(exc).__name__
            logger.warning(
                "prebuild_gate_alk_walk_fault",
                error_type=fault_code,
                exc_info=True,
            )
            raw_result = _unavailable_analysis_result(fault_code=fault_code)

    if raw_result is None:
        raw_result = _unavailable_analysis_result(fault_code=fault_code)

    needs_js_fallback = (
        not raw_result.get("agent_found")
        and not raw_result.get("structural_negative_reason")
        and not raw_result.get("_analyzer_fault")
        and (
            bool(raw_result.get("_analyzer_unavailable"))
            or (not ran_via_subprocess and not _has_tree_sitter())
        )
    )
    if needs_js_fallback:
        js_fallback = _detect_js_ts_agent_fallback(target_dir)
        if js_fallback is not None:
            return js_fallback
        if raw_result.get("_analyzer_unavailable"):
            return _detect_python_or_non_agent_fallback(target_dir)

    return raw_result


def _normalize_analysis(
    raw: Mapping[str, Any],
    overrides: Mapping[str, Any] | None,
) -> dict[str, Any]:
    ov = dict(overrides or {})
    agents = [a for a in (raw.get("agents") or []) if isinstance(a, Mapping)]
    raw_entries = raw.get("entrypoints")
    if raw_entries is None:
        raw_entries = [a.get("entry") for a in agents if a.get("entry")]
    entrypoints = list(
        dict.fromkeys(
            str(ep).strip() for ep in (raw_entries or []) if str(ep or "").strip()
        )
    )
    raw_ov_entry = str(
        ov.get("entrypoint") or ov.get("entry") or ov.get("agent_entry") or ""
    ).strip()
    ov_entry, ov_entry_valid = _normalize_subfolder(raw_ov_entry)
    if not ov_entry_valid:
        ov_entry = ""
    if ov_entry:
        entrypoints = [ov_entry, *[ep for ep in entrypoints if ep != ov_entry]]

    agent_found = (
        bool(raw.get("agent_found"))
        if "agent_found" in raw
        else bool(entrypoints or agents)
    )
    if ov_entry:
        agent_found = True

    fw_raw = raw.get("framework")
    fw_version = raw.get("framework_version")
    if isinstance(fw_raw, Mapping):
        framework = (
            str(fw_raw.get("primary") or fw_raw.get("name") or "none").strip().lower()
        )
        if framework == "other" and fw_raw.get("label"):
            framework = str(fw_raw.get("label")).strip().lower()
        if not fw_version:
            fw_version = fw_raw.get("version")
    else:
        framework = (
            str(fw_raw or ("unknown" if agent_found else "none")).strip().lower()
        )

    ov_fw = str(ov.get("framework") or ov.get("agent_framework") or "").strip().lower()
    if ov_fw:
        framework = ov_fw
        if framework not in ("none", ""):
            agent_found = True

    if not agent_found and framework in ("", "unknown"):
        framework = "none"

    secondary_frameworks = [
        str(x).strip().lower()
        for x in (raw.get("secondary_frameworks") or [])
        if str(x or "").strip() and str(x).strip().lower() != framework
    ]

    raw_tools = raw.get("tools") or []
    tools_list: list[dict[str, Any]] = []
    tool_names: list[str] = []
    seen_tools: set[str] = set()
    for item in raw_tools:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("id") or "").strip()
            if name:
                tools_list.append(dict(item))
                if name.lower() not in seen_tools:
                    seen_tools.add(name.lower())
                    tool_names.append(name)
        elif isinstance(item, str) and item.strip():
            name = item.strip()
            tools_list.append({"name": name})
            if name.lower() not in seen_tools:
                seen_tools.add(name.lower())
                tool_names.append(name)
    for extra_name in raw.get("tool_names") or []:
        name = str(extra_name or "").strip()
        if name and name.lower() not in seen_tools:
            seen_tools.add(name.lower())
            tool_names.append(name)

    raw_prompt = raw.get("prompt")
    if isinstance(raw_prompt, Mapping):
        p_text = str(raw_prompt.get("prompt_text") or raw_prompt.get("text") or "")
        p_files = [
            str(f).strip()
            for f in (raw_prompt.get("prompt_files") or raw_prompt.get("files") or [])
            if str(f or "").strip()
        ]
        p_has = bool(
            raw_prompt["has_prompt"]
            if "has_prompt" in raw_prompt
            else (p_text.strip() or p_files)
        )
        prompt = {
            "has_prompt": p_has,
            "text": p_text,
            "prompt_text": p_text,
            "files": p_files,
            "prompt_files": p_files,
            "prompt_source": str(raw_prompt.get("prompt_source") or ""),
            "evidence": list(raw_prompt.get("evidence") or []),
            "confidence": str(
                raw_prompt.get("confidence") or ("high" if p_has else "medium")
            ),
        }
    else:
        p_text = str(raw_prompt or "")
        prompt = {
            "has_prompt": bool(p_text.strip()),
            "text": p_text,
            "prompt_text": p_text,
            "files": [],
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "high" if p_text.strip() else "medium",
        }

    raw_env_val = raw.get("env_vars")
    raw_env: Mapping[str, Any] = raw_env_val if isinstance(raw_env_val, Mapping) else {}
    req_env = sorted(
        {
            str(x).strip().upper()
            for x in (raw_env.get("required") or [])
            if str(x or "").strip()
        }
    )
    opt_env = sorted(
        {
            str(x).strip().upper()
            for x in (raw_env.get("optional") or [])
            if str(x or "").strip()
        }
        - set(req_env)
    )
    groups: list[list[str]] = []
    seen_groups: set[tuple[str, ...]] = set()
    for grp in raw_env.get("either_or_groups") or []:
        cleaned_grp = sorted(
            {str(x).strip().upper() for x in (grp or []) if str(x or "").strip()}
        )
        if len(cleaned_grp) >= 2 and tuple(cleaned_grp) not in seen_groups:
            seen_groups.add(tuple(cleaned_grp))
            groups.append(cleaned_grp)
    all_env = sorted(
        set(req_env)
        | set(opt_env)
        | {k for grp in groups for k in grp}
        | {
            str(x).strip().upper()
            for x in (raw_env.get("all_names") or [])
            if str(x or "").strip()
        }
    )
    env_vars = {
        "required": req_env,
        "optional": opt_env,
        "either_or_groups": groups,
        "all_names": all_env,
        "evidence": dict(raw_env.get("evidence") or {}),
        "confidence": str(raw_env.get("confidence") or "medium"),
    }

    raw_rm = raw.get("run_mode")
    if isinstance(raw_rm, Mapping):
        rm_details = dict(raw_rm)
    else:
        rm_details = {
            "mode": str(raw_rm or ("none" if not agent_found else "")).strip().lower(),
            "install_command": str(
                raw.get("install_command") or raw.get("install_cmd") or ""
            ),
            "install_family": str(raw.get("install_family") or "none").strip().lower(),
            "start_command": str(
                raw.get("start_command") or raw.get("start_cmd") or ""
            ),
            "language": str(raw.get("language") or "unknown"),
            "runtime_version": raw.get("runtime_version"),
            "port": raw.get("port"),
            "has_dockerfile": bool(raw.get("has_dockerfile")),
            "has_compose": bool(raw.get("has_compose")),
            "runtime_supported": bool(raw.get("runtime_supported", True)),
            "runtime_warnings": list(raw.get("runtime_warnings") or []),
            "runtime_blocks": list(raw.get("runtime_blocks") or []),
            "confidence": str(raw.get("run_mode_confidence") or "medium"),
        }

    mode = (
        str(rm_details.get("mode") or ("none" if not agent_found else ""))
        .strip()
        .lower()
    )
    install_command = str(
        ov.get("install_command")
        or ov.get("installCommand")
        or rm_details.get("install_command")
        or rm_details.get("install_cmd")
        or raw.get("install_command")
        or ""
    ).strip()
    install_family = (
        str(rm_details.get("install_family") or raw.get("install_family") or "none")
        .strip()
        .lower()
    )
    start_command = str(
        ov.get("start_command")
        or ov.get("startCommand")
        or rm_details.get("start_command")
        or rm_details.get("start_cmd")
        or raw.get("start_command")
        or ""
    ).strip()
    rm_details["mode"] = mode
    rm_details["install_command"] = install_command
    rm_details["install_family"] = install_family
    rm_details["start_command"] = start_command

    raw_conf = raw.get("confidence")
    if isinstance(raw_conf, Mapping):
        confidence = dict(raw_conf)
    elif isinstance(raw_conf, str) and raw_conf:
        confidence = {"overall": raw_conf}
    else:
        confidence = {
            "overall": "high"
            if agent_found and framework not in ("none", "unknown")
            else "medium"
        }
    confidence.setdefault(
        "framework",
        str(
            raw.get("framework_confidence")
            or ("high" if framework not in ("none", "unknown") else "medium")
        ),
    )
    confidence.setdefault(
        "tools",
        str(raw.get("tools_confidence") or ("high" if tool_names else "medium")),
    )
    confidence.setdefault("prompt", prompt["confidence"])
    confidence.setdefault("env_vars", env_vars["confidence"])
    confidence.setdefault("run_mode", str(rm_details.get("confidence") or "medium"))

    llm_fallback = raw.get("llm_fallback")
    llm_usage = raw.get("llm_usage") or llm_fallback
    agent_confidence = (
        str(raw.get("agent_confidence") or confidence.get("overall") or "medium")
        .strip()
        .lower()
    )
    raw_llm_signals = raw.get("has_llm_or_agent_signals")
    has_llm_or_agent_signals = (
        bool(raw_llm_signals) if raw_llm_signals is not None else None
    )
    structural_negative_reason = (
        str(raw.get("structural_negative_reason") or "").strip().lower()
    )
    llm_meta_raw = llm_fallback if isinstance(llm_fallback, Mapping) else {}
    llm_negative_reason = (
        str(
            raw.get("non_agent_reason")
            or raw.get("llm_negative_reason")
            or raw.get("negative_reason")
            or llm_meta_raw.get("non_agent_reason")
            or llm_meta_raw.get("llm_negative_reason")
            or llm_meta_raw.get("negative_reason")
            or ""
        )
        .strip()
        .lower()
    )
    if "static_agent_found" in raw:
        static_agent_found: bool | None = bool(raw.get("static_agent_found"))
    elif "static_agent_found" in llm_meta_raw:
        static_agent_found = bool(llm_meta_raw.get("static_agent_found"))
    else:
        static_agent_found = None
    borderline_agent = bool(raw.get("borderline_agent"))
    raw_suggested_subfolders = [
        str(s).strip("/")
        for s in (raw.get("suggested_subfolders") or [])
        if str(s or "").strip("/")
    ]

    return {
        "agent_found": agent_found,
        "agent_confidence": agent_confidence,
        "has_llm_or_agent_signals": has_llm_or_agent_signals,
        "structural_negative_reason": structural_negative_reason,
        "llm_negative_reason": llm_negative_reason,
        "static_agent_found": static_agent_found,
        "borderline_agent": borderline_agent,
        "raw_suggested_subfolders": raw_suggested_subfolders,
        "entrypoints": entrypoints,
        "candidate_entrypoints": [
            str(ep).strip()
            for ep in (raw.get("candidate_entrypoints") or [])
            if str(ep or "").strip()
        ],
        "framework": framework,
        "framework_version": str(fw_version) if fw_version else None,
        "secondary_frameworks": secondary_frameworks,
        "tools": tools_list,
        "tool_names": tool_names,
        "prompt": prompt,
        "env_vars": env_vars,
        "run_mode": mode,
        "install_command": install_command,
        "install_family": install_family,
        "start_command": start_command,
        "run_mode_details": rm_details,
        "agents": agents,
        "truncated": bool(raw.get("truncated")),
        "confidence": confidence,
        "evidence": raw.get("evidence") or [],
        "llm_fallback": llm_fallback,
        "llm_usage": llm_usage,
        "analyzer_unavailable": bool(raw.get("_analyzer_unavailable")),
        "fallback_only": bool(raw.get("_fallback_only")),
    }


def _build_missing_env_prompt(
    env_vars: Mapping[str, Any],
    provided_env_names: Iterable[str],
) -> PrebuildMissingEnvPrompt:
    provided = {
        str(n).strip().upper() for n in provided_env_names if str(n or "").strip()
    }
    required = list(env_vars.get("required") or [])
    optional = list(env_vars.get("optional") or [])
    groups = [list(g) for g in (env_vars.get("either_or_groups") or []) if len(g) >= 2]
    missing_required = [name for name in required if name not in provided]
    missing_optional = [name for name in optional if name not in provided]
    unsatisfied_groups = [
        grp for grp in groups if not any(name in provided for name in grp)
    ]
    return {
        "required": missing_required,
        "either_or_groups": unsatisfied_groups,
        "optional": missing_optional,
        "all_required": required,
        "all_optional": optional,
        "missing_required": missing_required,
        "unsatisfied_groups": unsatisfied_groups,
    }


def _dedupe_issues(items: Sequence[Mapping[str, Any]]) -> list[PrebuildGateIssue]:
    seen: set[str] = set()
    out: list[PrebuildGateIssue] = []
    for item in items:
        code = str(item.get("code") or "warning")
        if code in seen:
            continue
        seen.add(code)
        msg = str(item.get("message") or code)
        fix = str(
            item.get("fix_suggestion")
            or item.get("fix")
            or "Review detected configuration before building."
        )
        ev = item.get("evidence")
        ev_list = list(ev) if isinstance(ev, (list, tuple)) else ([ev] if ev else [])
        out.append(_make_issue(code, msg, fix, ev_list))
    return out


def _resolve_picked_entry(
    entry: str | None,
    *,
    target_dir: Path,
    repo_root: Path,
) -> tuple[str | None, bool]:
    raw_entry = str(entry or "").strip()
    if not raw_entry:
        return None, False
    clean_entry, valid = _normalize_subfolder(raw_entry)
    if not valid or not clean_entry:
        return None, False
    resolved_root = repo_root.resolve()
    resolved_target = target_dir.resolve()
    for base in (resolved_target, resolved_root):
        candidate = (base / clean_entry).resolve()
        if (
            candidate.is_relative_to(resolved_root)
            and candidate.is_relative_to(resolved_target)
            and candidate.is_file()
        ):
            return candidate.relative_to(resolved_target).as_posix(), True
    return None, False


def _evaluate_directory(
    target_dir: Path,
    *,
    repo_root: Path,
    subfolder: str,
    entry: str | None = None,
    source_stats: Mapping[str, Any],
    use_llm_fallback: bool,
    llm_model: str | None,
    probe_results: Sequence[Mapping[str, Any]],
    browser_disabled: bool,
    provided_env_names: Iterable[str],
    overrides: Mapping[str, Any] | None,
    t0: float,
    archive_inspected: bool,
    archive_suggested_subfolders: Sequence[str] = (),
) -> PrebuildGateResult:
    if int(source_stats.get("code_or_config_files") or 0) == 0:
        return _blocked_result(
            "empty_source",
            "No code or configuration files were found in the selected source.",
            "Upload or point to a folder containing the agent's source code.",
            t0=t0,
            subfolder=subfolder,
            archive_inspected=archive_inspected,
            source_stats=source_stats,
            suggested_subfolders=[
                sub for sub in archive_suggested_subfolders if sub != subfolder
            ][:5],
        )

    effective_overrides: dict[str, Any] = {
        key: val
        for key, val in (overrides or {}).items()
        if key not in ("entrypoint", "entry", "agent_entry")
    }
    raw_entry_candidate = entry
    if not str(raw_entry_candidate or "").strip() and overrides:
        for key in ("entrypoint", "entry", "agent_entry"):
            if str(overrides.get(key) or "").strip():
                raw_entry_candidate = str(overrides[key])
                break
    picked_entry, picked_entry_exists = _resolve_picked_entry(
        raw_entry_candidate, target_dir=target_dir, repo_root=repo_root
    )
    if picked_entry_exists and picked_entry:
        effective_overrides["entrypoint"] = picked_entry

    raw_analysis = _run_alk_static_analysis(
        target_dir,
        repo_root=repo_root,
        subfolder=subfolder,
        use_llm_fallback=use_llm_fallback,
        llm_model=llm_model,
    )
    norm = _normalize_analysis(raw_analysis, effective_overrides or None)
    pkg = _inspect_packaging_signals(target_dir, repo_root, subfolder)

    blocks: list[PrebuildGateIssue] = []
    warnings: list[PrebuildGateIssue] = []
    info_notes: list[PrebuildGateIssue] = []

    rejected_aliases = sorted(
        {
            str(alias)
            for item in probe_results
            if isinstance(item, Mapping) and item.get("rejected") is True
            for alias in (item.get("aliases") or [])
        }
    )
    if rejected_aliases:
        blocks.append(
            _make_issue(
                "credentials_rejected",
                f"Provider rejected credentials: {', '.join(rejected_aliases)}.",
                "Replace the rejected API key(s) with valid credentials and run preflight again.",
                rejected_aliases,
            )
        )

    rm_details = norm["run_mode_details"]
    runtime_blocks = [
        item
        for item in (rm_details.get("runtime_blocks") or [])
        if isinstance(item, Mapping)
    ]
    for rb in runtime_blocks:
        blocks.append(
            _make_issue(
                str(rb.get("code") or "unsupported_runtime"),
                str(
                    rb.get("message")
                    or "Repository runtime is not supported for hosted execution."
                ),
                str(
                    rb.get("fix_suggestion")
                    or rb.get("fix")
                    or "Select a repository or subfolder that contains a Python or JS/TS AI agent."
                ),
                rb.get("evidence") or [],
            )
        )

    llm_signals = bool(norm["has_llm_or_agent_signals"]) or pkg["has_llm_sdk_signals"]
    llm_meta = norm["llm_fallback"] if isinstance(norm["llm_fallback"], Mapping) else {}
    refined_fields = [str(f) for f in (llm_meta.get("fields_refined") or [])]
    static_had_agent = (
        norm["static_agent_found"]
        if norm["static_agent_found"] is not None
        else ("agent_found" in refined_fields)
    )
    llm_neg_reason = norm["llm_negative_reason"]
    llm_confirmed_negative = (
        bool(llm_meta.get("triggered"))
        and not llm_meta.get("error")
        and not static_had_agent
        and norm["agent_confidence"] == "high"
        and llm_neg_reason in _EXPLICIT_LLM_NEGATIVE_REASONS
    )
    structural_neg = norm["structural_negative_reason"]
    archive_alt_subs = [
        sub for sub in archive_suggested_subfolders if sub and sub != subfolder
    ][:5]

    if (
        not runtime_blocks
        and not norm["analyzer_unavailable"]
        and not norm["agent_found"]
        and norm["framework"] in ("none", "", "unknown")
        and not norm["entrypoints"]
    ):
        candidate_subs = (
            norm["raw_suggested_subfolders"]
            or _list_candidate_subfolders(repo_root)
            or archive_alt_subs
        )
        if norm["fallback_only"]:
            fix = (
                f"Specify the agent entrypoint or select a subfolder such as `{candidate_subs[0]}` before building."
                if candidate_subs
                else "Verify the repository contains a runnable AI agent or specify the entrypoint before building."
            )
            warnings.append(
                _make_issue(
                    "uncertain_agent_entrypoint",
                    "Fallback static inspection could not confirm an agent entrypoint; full analysis will run in the sandbox.",
                    fix,
                    candidate_subs[:5],
                )
            )
        elif structural_neg:
            neg_msg, neg_fix = _STRUCTURAL_NEGATIVE_MESSAGES.get(
                structural_neg,
                (
                    "No runnable AI agent entrypoint or agent framework was detected in this source.",
                    "Point to a repository or subfolder containing a runnable AI agent.",
                ),
            )
            if candidate_subs:
                neg_fix = f"Select an agent subfolder such as `{candidate_subs[0]}` or point to a runnable agent repository."
            blocks.append(
                _make_issue(
                    "no_agent",
                    neg_msg,
                    neg_fix,
                    candidate_subs[:5],
                )
            )
        elif not llm_signals:
            fix = (
                f"Select an agent subfolder such as `{candidate_subs[0]}` or point to a runnable agent repository."
                if candidate_subs
                else "Point to a repository or subfolder containing a runnable AI agent."
            )
            blocks.append(
                _make_issue(
                    "no_agent",
                    "No runnable AI agent entrypoint or agent framework was detected in this source.",
                    fix,
                    candidate_subs[:5],
                )
            )
        elif llm_confirmed_negative:
            neg_msg, neg_fix = _STRUCTURAL_NEGATIVE_MESSAGES.get(
                llm_neg_reason,
                (
                    "No runnable AI agent entrypoint or agent framework was detected in this source.",
                    "Point to a repository or subfolder containing a runnable AI agent.",
                ),
            )
            if candidate_subs:
                neg_fix = f"Select an agent subfolder such as `{candidate_subs[0]}` or point to a runnable agent repository."
            blocks.append(
                _make_issue(
                    "no_agent",
                    neg_msg,
                    neg_fix,
                    candidate_subs[:5],
                )
            )
        else:
            fix = (
                f"Specify the agent entrypoint or select a subfolder such as `{candidate_subs[0]}` before building."
                if candidate_subs
                else "AI/LLM code was detected without a confirmed entrypoint; specify the entrypoint or subfolder before building."
            )
            warnings.append(
                _make_issue(
                    "uncertain_agent_entrypoint",
                    "AI/LLM code was detected, but no runnable agent entrypoint could be confirmed statically.",
                    fix,
                    candidate_subs[:5],
                )
            )

    if browser_disabled and pkg["browser_hits"] and norm["agent_found"]:
        blocks.append(
            _make_issue(
                "browser_runtime_disabled",
                "This agent requires browser or desktop automation, which is disabled for this run.",
                "Enable browser or desktop surface support in environment settings before building.",
                pkg["browser_hits"],
            )
        )

    agent_subfolders = sorted(
        {
            str(a.get("subfolder") or "").strip("/")
            for a in norm["agents"]
            if str(a.get("subfolder") or "").strip("/")
        }
    )
    suggested_subfolders = (
        norm["raw_suggested_subfolders"]
        or agent_subfolders
        or pkg["workspace_packages"][:5]
        or pkg["subproject_dirs"][:5]
        or archive_alt_subs
    )

    if norm["agent_found"]:
        if (
            not pkg["has_local_manifest"]
            and not pkg["has_local_docker"]
            and not pkg["has_parent_manifest"]
            and not pkg["has_child_manifest"]
        ):
            warnings.append(
                _make_issue(
                    "missing_manifest",
                    "No dependency manifest (pyproject.toml, requirements.txt, or package.json) was found.",
                    "Add a dependency manifest or specify an install command before building.",
                )
            )

        if subfolder and not pkg["has_local_manifest"] and pkg["has_parent_lock"]:
            info_notes.append(
                _make_issue(
                    "shared_parent_lockfile",
                    f"Subfolder relies on parent workspace lockfile ({pkg['parent_lock_path']}).",
                    "Pin dependencies with a lockfile or point at the workspace root.",
                    [pkg["parent_lock_path"]],
                )
            )

        if pkg["conflicting_locks"]:
            info_notes.append(
                _make_issue(
                    "conflicting_lockfiles",
                    f"Multiple lockfiles detected ({', '.join(pkg['conflicting_locks'])}).",
                    "Keep a single lockfile so dependency installation is deterministic.",
                    pkg["conflicting_locks"],
                )
            )

        if len(pkg["subproject_dirs"]) >= 3:
            warnings.append(
                _make_issue(
                    "monorepo_multiple_subprojects",
                    f"Multiple subprojects detected ({', '.join(pkg['subproject_dirs'][:4])}).",
                    f"Select a subfolder such as `{pkg['subproject_dirs'][0]}` to target one agent.",
                    pkg["subproject_dirs"][:5],
                )
            )
        elif not subfolder:
            if len(agent_subfolders) >= 2:
                warnings.append(
                    _make_issue(
                        "monorepo_multiple_agents",
                        f"Multiple agent folders detected at repository root ({', '.join(agent_subfolders[:3])}).",
                        f"Select a subfolder such as `{agent_subfolders[0]}` to target one agent.",
                        agent_subfolders[:5],
                    )
                )
            elif pkg["is_workspace_root"] and len(pkg["workspace_packages"]) >= 14:
                warnings.append(
                    _make_issue(
                        "monorepo_workspace_root",
                        f"Multi-package workspace detected ({', '.join(pkg['workspace_packages'][:4])}).",
                        f"Select a subfolder such as `{pkg['workspace_packages'][0]}` to target one agent.",
                        pkg["workspace_packages"][:5],
                    )
                )
            elif pkg["dual_stack"]:
                example_sub = next(
                    (
                        d
                        for d in pkg["subproject_dirs"]
                        if d.lower() in _BACKEND_DIR_NAMES
                    ),
                    pkg["subproject_dirs"][0] if pkg["subproject_dirs"] else "backend",
                )
                info_notes.append(
                    _make_issue(
                        "dual_stack_monorepo",
                        "Repository contains separate frontend and backend project directories.",
                        f"Select a subfolder such as `{example_sub}` if you want to target only the backend.",
                        pkg["subproject_dirs"][:4],
                    )
                )

        if norm["run_mode"] == "library":
            warnings.append(
                _make_issue(
                    "library_run_mode",
                    "Agent is structured as an importable library with no HTTP or CLI entrypoint.",
                    "Confirm the exported callable or add a start command.",
                    norm["entrypoints"][:2],
                )
            )

        req_db_envs = sorted(
            env_name
            for env_name in (
                set(norm["env_vars"]["required"]) & _EXTERNAL_DB_REQUIRED_ENVS
            )
            if not (env_name == "DATABASE_URL" and pkg["uses_sqlite"])
        )
        db_evidence = sorted(set(pkg["external_db_hits"]) | set(req_db_envs))
        if norm["run_mode"] == "compose" or pkg["compose_multi"]:
            svc_label = (
                ", ".join(pkg["compose_services"][:4])
                if pkg["compose_services"]
                else "multiple services"
            )
            ev = [pkg["compose_file"]] if pkg["compose_file"] else []
            warnings.append(
                _make_issue(
                    "compose_external_services",
                    f"Multi-service docker-compose stack detected ({svc_label}).",
                    "Configure external service connection env vars or verify compose services before building.",
                    ev,
                )
            )
        elif db_evidence:
            warnings.append(
                _make_issue(
                    "external_database_dependency",
                    f"External database or vector service dependency detected ({', '.join(db_evidence[:2])}).",
                    "Provide connection env vars for required external databases or services before building.",
                    db_evidence[:3],
                )
            )

        if pkg["browser_hits"] and not browser_disabled:
            warnings.append(
                _make_issue(
                    "browser_or_desktop_automation",
                    f"Browser or desktop automation dependency detected ({', '.join(pkg['browser_hits'][:2])}).",
                    "Enable browser or desktop surface settings and verify Chromium/Playwright availability.",
                    pkg["browser_hits"][:3],
                )
            )

        if pkg["heavy_gpu_hits"] or pkg["has_conda_only"] or pkg["dockerfile_apt_hits"]:
            ev = [*pkg["heavy_gpu_hits"], *pkg["dockerfile_apt_hits"]][:3]
            if pkg["has_conda_only"]:
                ev.append("environment.yml")
            warnings.append(
                _make_issue(
                    "heavy_runtime_or_gpu",
                    "Heavy native, GPU/ML, Conda, or system-package installation detected.",
                    "Confirm the hosted container runtime supports these native or GPU dependencies.",
                    ev,
                )
            )

        if pkg["serverless_hits"]:
            warnings.append(
                _make_issue(
                    "edge_or_serverless_runtime",
                    f"Serverless or edge deployment target detected ({', '.join(pkg['serverless_hits'][:2])}).",
                    "Confirm the agent can run standalone outside its edge or serverless platform.",
                    pkg["serverless_hits"][:3],
                )
            )

        if pkg["oauth_hits"]:
            info_notes.append(
                _make_issue(
                    "local_oauth_credentials",
                    f"OAuth credential flow detected ({', '.join(pkg['oauth_hits'][:2])}).",
                    "Provide OAuth credentials or service account configuration before building.",
                    pkg["oauth_hits"][:3],
                )
            )

        if pkg["git_dep_hits"]:
            warnings.append(
                _make_issue(
                    "git_url_dependency",
                    f"Direct git URL dependency detected in {', '.join(pkg['git_dep_hits'][:2])}.",
                    "Ensure git dependencies are publicly accessible or pin released package versions.",
                    pkg["git_dep_hits"][:3],
                )
            )

        if pkg["has_infra_dirs"]:
            warnings.append(
                _make_issue(
                    "cluster_or_sandbox_infra",
                    f"Infrastructure orchestration files detected ({', '.join(pkg['has_infra_dirs'][:3])}).",
                    "Confirm whether the agent can run standalone without external cluster infrastructure.",
                    pkg["has_infra_dirs"][:3],
                )
            )

        if norm["framework"] == "unknown":
            warnings.append(
                _make_issue(
                    "unknown_framework",
                    "Agent framework could not be matched to a standard preset.",
                    "Review detected entrypoint and start command before building.",
                    norm["entrypoints"][:2],
                )
            )

        if norm["truncated"]:
            warnings.append(
                _make_issue(
                    "scan_truncated",
                    "Repository scan reached its traversal budget before inspecting every file.",
                    "Select a narrower subfolder so the full agent tree can be scanned.",
                )
            )

        if (
            norm["confidence"].get("framework") == "low"
            and norm["confidence"].get("run_mode") == "low"
        ):
            warnings.append(
                _make_issue(
                    "low_confidence_detection",
                    "Static detection has low confidence on the framework and start command.",
                    "Review detected entrypoint and start command before building.",
                )
            )

        for rw in rm_details.get("runtime_warnings") or []:
            if isinstance(rw, Mapping):
                rw_code = str(rw.get("code") or "runtime_warning")
                if rw_code in {
                    "missing_lockfile",
                    "no_lockfile",
                    "shared_parent_lockfile",
                }:
                    info_notes.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message")
                                or "No lockfile detected beside dependency manifest."
                            ),
                            "Pin dependencies with a lockfile or point at the workspace root.",
                            rw.get("evidence") or [],
                        )
                    )
                elif rw_code == "root_apt_get" and not pkg["dockerfile_apt_hits"]:
                    info_notes.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message")
                                or "Dockerfile installs OS packages via apt-get."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or "Verify required base packages are available in the hosted runtime."
                            ),
                            rw.get("evidence") or [],
                        )
                    )
                elif (
                    rw_code == "gpu_cuda_required"
                    and subfolder
                    and not pkg["heavy_gpu_hits"]
                ):
                    info_notes.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message")
                                or "Parent repository declares optional GPU/CUDA dependencies."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or "Confirm whether this subfolder requires GPU acceleration."
                            ),
                            rw.get("evidence") or [],
                        )
                    )
                elif (
                    rw_code == "unsupported_compose_service"
                    and not pkg["compose_multi"]
                ):
                    info_notes.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message")
                                or "Optional compose profile references an external service."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or "Verify whether optional compose profiles are required."
                            ),
                            rw.get("evidence") or [],
                        )
                    )
                elif rw_code == "runtime_version_mismatch":
                    info_notes.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message")
                                or "Declared runtime version differs from default hosted catalog."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or "Verify compatibility with Python 3.11-3.13 or Node 20/22."
                            ),
                            rw.get("evidence") or [],
                        )
                    )
                elif rw_code == "library_mode":
                    warnings.append(
                        _make_issue(
                            "library_run_mode",
                            str(
                                rw.get("message")
                                or "Agent is structured as an importable library with no HTTP or CLI entrypoint."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or "Confirm the exported callable or add a start command."
                            ),
                            rw.get("evidence") or [],
                        )
                    )
                else:
                    warnings.append(
                        _make_issue(
                            rw_code,
                            str(
                                rw.get("message") or "Runtime packaging risk detected."
                            ),
                            str(
                                rw.get("fix_suggestion")
                                or rw.get("fix")
                                or "Review install and start commands before building."
                            ),
                            rw.get("evidence") or [],
                        )
                    )

    analyzer_fault = str(raw_analysis.get("_analyzer_fault") or "")
    if analyzer_fault and not blocks:
        warnings.append(
            _make_issue(
                "static_analyzer_fault",
                "In-process static analysis encountered a fault; full analysis will run in the sandbox.",
                "Continue to run full agent discovery in the hosted sandbox.",
            )
        )
    elif norm["analyzer_unavailable"] and not blocks:
        warnings.append(
            _make_issue(
                "static_analyzer_unavailable",
                "In-process static analyzer is unavailable; full analysis will run in the sandbox.",
                "Continue to run full agent discovery in the hosted sandbox.",
            )
        )

    missing_env_prompt = _build_missing_env_prompt(norm["env_vars"], provided_env_names)
    if norm["agent_found"] and (
        missing_env_prompt["missing_required"]
        or missing_env_prompt["unsatisfied_groups"]
    ):
        missing_summary_parts = list(missing_env_prompt["missing_required"][:4])
        for grp in missing_env_prompt["unsatisfied_groups"][:2]:
            missing_summary_parts.append(" or ".join(grp))
        info_notes.append(
            _make_issue(
                "missing_env_values",
                f"Environment values needed before running: {', '.join(missing_summary_parts)}.",
                "Add the required environment variable values (or paste a .env block) before starting a build.",
                missing_summary_parts,
            )
        )

    if norm["agent_found"] and (
        not norm["tool_names"] or not norm["prompt"]["has_prompt"]
    ):
        info_notes.append(
            _make_issue(
                "dynamic_tools_or_prompt",
                "Some tools or system prompt text were not found statically.",
                "Tools or prompts may be loaded dynamically; edit them below if needed.",
            )
        )

    blocks = _dedupe_issues(blocks)
    warnings = _dedupe_issues(warnings)
    info_notes = _dedupe_issues(info_notes)

    if blocks:
        verdict = "block"
    elif warnings:
        verdict = "warn"
    else:
        verdict = "pass"

    return {
        "verdict": verdict,
        "should_start_sandbox": verdict != "block",
        "archive_inspected": archive_inspected,
        "agent_found": norm["agent_found"],
        "picked_entry_exists": picked_entry_exists,
        "agent_confidence": norm["agent_confidence"],
        "has_llm_or_agent_signals": llm_signals,
        "structural_negative_reason": structural_neg,
        "borderline_agent": norm["borderline_agent"],
        "entrypoints": norm["entrypoints"],
        "framework": norm["framework"],
        "framework_version": norm["framework_version"],
        "secondary_frameworks": norm["secondary_frameworks"],
        "tools": norm["tools"],
        "tool_names": norm["tool_names"],
        "prompt": norm["prompt"],
        "env_vars": norm["env_vars"],
        "run_mode": norm["run_mode"],
        "install_command": norm["install_command"],
        "install_family": norm["install_family"],
        "start_command": norm["start_command"],
        "run_mode_details": rm_details,
        "warnings": warnings,
        "blocks": blocks,
        "info_notes": info_notes,
        "missing_env_prompt": missing_env_prompt,
        "confidence": norm["confidence"],
        "evidence": norm["evidence"],
        "agents": norm["agents"],
        "suggested_subfolders": suggested_subfolders,
        "truncated": norm["truncated"],
        "source_stats": _coerce_source_stats(source_stats, subfolder),
        "estimated_compute_saved": _compute_saved(verdict == "block"),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "llm_fallback": norm["llm_fallback"],
        "llm_usage": norm["llm_usage"],
    }


def evaluate_prebuild_gate(
    source: Path | str | bytes,
    *,
    repo_root: Path | None = None,
    subfolder: str = "",
    entry: str | None = None,
    use_llm_fallback: bool = False,
    llm_model: str | None = None,
    probe_results: Sequence[Mapping[str, Any]] = (),
    browser_disabled: bool = False,
    provided_env_names: Iterable[str] = (),
    overrides: Mapping[str, Any] | None = None,
) -> PrebuildGateResult:
    t0 = time.monotonic()
    clean_subfolder, sub_valid = _normalize_subfolder(subfolder)
    if not sub_valid:
        return _blocked_result(
            "security_violation",
            f"Invalid subfolder path: {subfolder!r}.",
            "Use a relative repository subfolder without '..' or leading slashes.",
            t0=t0,
            subfolder=str(subfolder or ""),
        )

    if isinstance(source, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(source)
        if not raw_bytes:
            return _blocked_result(
                "empty_source",
                "Source archive is empty.",
                "Upload a non-empty repository archive or choose a valid GitHub repository.",
                t0=t0,
                subfolder=clean_subfolder,
            )
        is_zip = _is_zip_bytes(raw_bytes)
        is_tar = _is_gzip_or_tar_bytes(raw_bytes)
        if not is_zip and not is_tar:
            return _unreadable_archive_result(t0=t0, subfolder=clean_subfolder)

        with tempfile.TemporaryDirectory(prefix="fa-prebuild-") as tmp_str:
            tmp_root = Path(tmp_str)
            if is_zip:
                stats, archive_subfolders, err = _extract_zip_to_dir(
                    raw_bytes, tmp_root, clean_subfolder
                )
            else:
                stats, archive_subfolders, err = _extract_tar_to_dir(
                    raw_bytes, tmp_root, clean_subfolder
                )
            if err is not None:
                return _blocked_result(
                    err[0],
                    err[1],
                    err[2],
                    t0=t0,
                    subfolder=clean_subfolder,
                )
            if stats is None:
                return _unreadable_archive_result(t0=t0, subfolder=clean_subfolder)
            if not stats["code_or_config_files"] and holds_set_aside_source(
                raw_bytes, clean_subfolder
            ):
                return _unreadable_archive_result(
                    t0=t0,
                    subfolder=clean_subfolder,
                    warning=_make_issue(
                        "archive_not_inspected",
                        "All code of this source is in a `target` or `site-packages` folder, which the pre-build check does not read.",
                        "Continue: the sandbox reads the whole source.",
                    ),
                )

            target_dir = tmp_root / clean_subfolder if clean_subfolder else tmp_root
            if clean_subfolder and not target_dir.is_dir():
                suggestions = _list_candidate_subfolders(tmp_root) or archive_subfolders
                fix = (
                    f"Choose an existing subfolder such as `{suggestions[0]}`."
                    if suggestions
                    else "Check the subfolder path matches a directory in the repository."
                )
                return _blocked_result(
                    "subfolder_not_found",
                    f"Subfolder `{clean_subfolder}` was not found in the repository.",
                    fix,
                    t0=t0,
                    subfolder=clean_subfolder,
                    source_stats=stats,
                    suggested_subfolders=suggestions,
                )
            return _evaluate_directory(
                target_dir,
                repo_root=tmp_root,
                subfolder=clean_subfolder,
                entry=entry,
                source_stats=stats,
                use_llm_fallback=use_llm_fallback,
                llm_model=llm_model,
                probe_results=probe_results,
                browser_disabled=browser_disabled,
                provided_env_names=provided_env_names,
                overrides=overrides,
                t0=t0,
                archive_inspected=True,
                archive_suggested_subfolders=archive_subfolders,
            )

    source_path = Path(source)
    if not source_path.exists() or not source_path.is_dir():
        return _blocked_result(
            "source_inaccessible",
            f"Source directory is missing or inaccessible: {source_path}.",
            "Check that the repository path exists and is readable.",
            t0=t0,
            subfolder=clean_subfolder,
        )

    resolved_root = (
        Path(repo_root).resolve() if repo_root is not None else source_path.resolve()
    )
    resolved_source = source_path.resolve()
    if clean_subfolder:
        if repo_root is not None:
            if resolved_source == resolved_root:
                target_dir = (resolved_root / clean_subfolder).resolve()
            else:
                target_dir = resolved_source
        elif (
            resolved_source.as_posix().endswith("/" + clean_subfolder)
            and not (resolved_source / clean_subfolder).exists()
        ):
            target_dir = resolved_source
        else:
            target_dir = (resolved_root / clean_subfolder).resolve()
    else:
        target_dir = resolved_source

    if not target_dir.is_relative_to(resolved_root):
        return _blocked_result(
            "security_violation",
            "Target subfolder escapes repository root.",
            "Choose a subfolder located inside the repository.",
            t0=t0,
            subfolder=clean_subfolder,
        )

    if not target_dir.is_dir():
        suggestions = _list_candidate_subfolders(resolved_root)
        fix = (
            f"Choose an existing subfolder such as `{suggestions[0]}`."
            if suggestions
            else "Check the subfolder path matches a directory in the repository."
        )
        return _blocked_result(
            "subfolder_not_found",
            f"Subfolder `{clean_subfolder}` was not found in the repository.",
            fix,
            t0=t0,
            subfolder=clean_subfolder,
            suggested_subfolders=suggestions,
        )

    dir_stats, dir_err = _inventory_directory(target_dir, clean_subfolder)
    if dir_err is not None:
        return _blocked_result(
            dir_err[0],
            dir_err[1],
            dir_err[2],
            t0=t0,
            subfolder=clean_subfolder,
            source_stats=dir_stats,
        )

    return _evaluate_directory(
        target_dir,
        repo_root=resolved_root,
        subfolder=clean_subfolder,
        entry=entry,
        source_stats=dir_stats,
        use_llm_fallback=use_llm_fallback,
        llm_model=llm_model,
        probe_results=probe_results,
        browser_disabled=browser_disabled,
        provided_env_names=provided_env_names,
        overrides=overrides,
        t0=t0,
        archive_inspected=True,
    )
