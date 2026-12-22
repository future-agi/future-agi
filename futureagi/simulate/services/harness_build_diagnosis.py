"""Classify a stopped environment build's failure into a secret-safe summary for its owner."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    egress_blocked_message,
)
from simulate.services.hosted_harness_diagnostics import (
    cached_attempt_redaction_values,
    redact_log_text,
)

_INTERNAL_PATH_RE = re.compile(
    r"(?:/opt/alk-venv|/work/alk-src|/work/alk-chat-src|/home/svc-control|/usr/local/bin/e2b-)[^\s'\"`)\]]*"
)
_SOURCE_PREFIX_RE = re.compile(r"/work/source/")

_SECRET_MATERIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"generated_runtime_secret_material_detected:.*"),
        "A hardcoded secret or key-like string was detected in your agent repository.",
    ),
    (
        re.compile(r"bundle_secret_material_detected:.*"),
        "A hardcoded secret or key-like string was detected in your agent repository while sealing the environment.",
    ),
    (
        re.compile(r"bundle_secret_file_forbidden:.*"),
        "A restricted secret file (such as .env or a private key) was found in your agent repository while sealing the environment.",
    ),
)

_SECRET_MATERIAL_CODES = frozenset(
    {
        "bundle_secret_material_detected",
        "bundle_secret_file_forbidden",
        "generated_runtime_secret_material_detected",
    }
)

_NATIVE_ADDON_MESSAGE = (
    "A Node.js package's native binary could not be loaded. Hosted builds "
    "install packages with install scripts disabled (--ignore-scripts), so "
    "a package that compiles or downloads its binary in an install script "
    "(for example sqlite3, or bcrypt before version 6) is installed without it."
)
_NATIVE_ADDON_ACTION_HINT = (
    "Upgrade to a version that ships its Linux binary inside the npm package "
    "(for example bcrypt 6 or better-sqlite3 13.2), or use a pure-JavaScript "
    "or WebAssembly alternative (such as bcryptjs or sql.js), then rebuild."
)
_NATIVE_ADDON_ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^(?:(?:Error|TypeError|RuntimeError):\s*)?Could not locate the bindings file\b",
            re.IGNORECASE,
        ),
        _NATIVE_ADDON_MESSAGE,
    ),
    (
        re.compile(
            r"^(?:(?:Error|TypeError|SyntaxError):\s*)?(?:Cannot find module|ERR_MODULE_NOT_FOUND)"
            r"[^\n]*?['\"`][^'\"`\n]*node_modules/[^'\"`\n]*\.node['\"`]",
            re.IGNORECASE,
        ),
        _NATIVE_ADDON_MESSAGE,
    ),
    (
        re.compile(
            r"^(?:(?:Error|TypeError|RuntimeError):\s*)?No native build was found\b",
            re.IGNORECASE,
        ),
        _NATIVE_ADDON_MESSAGE,
    ),
)
_LATER_GENERIC_ERROR_RE = re.compile(r"^(?:Uncaught\s+)?[\w.]*(?:Error|Exception)\b.*:")
_SKIP_NATIVE_ADDON_CAUSES = frozenset(
    {
        "tool_not_bound",
        "dependency_not_ready_in_time",
        "world_seed_failed",
    }
)

_RUNTIME_NODE_GENERIC_MESSAGE = (
    "Your Node.js agent repository is missing a valid package.json, lockfile, "
    "or Node runtime configuration."
)

# Maps each runtime_node_* refusal code emitted by the Node.js runtime author
# to (title, message, action_hint).
_RUNTIME_NODE_DIAGNOSES: dict[str, tuple[str, str, str]] = {
    "runtime_node_command_required": (
        "Unsupported Node.js start command",
        (
            "Your Node.js agent start command is missing or uses an unsupported "
            "wrapper (such as a shell, dlx, or flags before the package-manager "
            "subcommand)."
        ),
        (
            "Use a direct node command, a package.json script (npm/pnpm/yarn run "
            "or start), or a local node_modules/.bin executable, then rebuild."
        ),
    ),
    "runtime_node_entrypoint_outside_workdir": (
        "Node.js entrypoint is outside the package directory",
        (
            "Your Node.js entry script or preload file resolves outside the agent "
            "package's working directory."
        ),
        (
            "Keep the entry script and any preloaded modules inside the agent "
            "package directory, update your start command, and rebuild."
        ),
    ),
    "runtime_node_http_interface_required": (
        "Node.js agent must expose an HTTP interface",
        (
            "Your Node.js agent does not expose a supported HTTP server interface "
            "for hosted validation."
        ),
        (
            "Expose an HTTP endpoint in your Node.js agent that listens on the "
            "configured port, then rebuild."
        ),
    ),
    "runtime_node_launcher_mismatch": (
        "Node.js start command does not match the package manager",
        (
            "Your start command invokes a different Node.js package manager than "
            "the one declared by your repository's lockfile or packageManager field."
        ),
        (
            "Update your start command to use the same package manager (npm, pnpm, "
            "or yarn) as your repository's lockfile, then rebuild."
        ),
    ),
    "runtime_node_layout_unsupported": (
        "Unsupported Node.js workspace layout",
        (
            "Your repository uses nested workspaces, nested lockfiles, or an "
            "unlisted workspace member, which is not supported."
        ),
        (
            "Run a listed workspace member from a single workspace-root lockfile "
            "without nested workspaces or nested lockfiles, then rebuild."
        ),
    ),
    "runtime_node_lock_required": (
        "Node.js lockfile missing or ambiguous",
        (
            "Hosted Node.js builds require a single unambiguous lockfile matching "
            "your package manager (commit pnpm-lock.yaml for pnpm or yarn.lock "
            "for yarn, and avoid multiple lockfiles)."
        ),
        (
            "Commit exactly one lockfile for your chosen package manager at the "
            "package or workspace root, remove extra lockfiles, and rebuild."
        ),
    ),
    "runtime_node_manifest_invalid": (
        "Invalid Node.js manifest or config file",
        (
            "Your package.json or Node.js package-manager config file is malformed "
            "or could not be parsed."
        ),
        (
            "Fix the JSON or YAML syntax in package.json (and any .npmrc, "
            ".yarnrc.yml, or pnpm-workspace.yaml), then rebuild."
        ),
    ),
    "runtime_node_manifest_unsafe": (
        "Unsafe symlink or path in Node.js package configuration",
        (
            "A Node.js manifest, lockfile, or config file uses a symlink or path "
            "outside the repository root that cannot be loaded safely."
        ),
        (
            "Replace symlinked or out-of-tree package.json, lockfile, or "
            "package-manager config files with regular files inside the "
            "repository, then rebuild."
        ),
    ),
    "runtime_node_option_unsupported": (
        "Unsupported Node.js runtime or package-manager option",
        (
            "Your Node.js start command or package-manager config uses an option "
            "or flag that is not supported in hosted sandboxes."
        ),
        (
            "Remove the unsupported Node.js or package-manager flag from your "
            "command or config file and rebuild."
        ),
    ),
    "runtime_node_package_manager_mismatch": (
        "Workspace member packageManager does not match root",
        (
            "The packageManager field in the selected workspace member's "
            "package.json conflicts with the workspace root's packageManager."
        ),
        (
            "Align the member's packageManager field with the workspace root (or "
            "remove the conflicting member override), then rebuild."
        ),
    ),
    "runtime_node_package_manager_missing": (
        "Missing package.json in Node.js launch directory",
        "No package.json was found in the Node.js launch directory or workspace root.",
        (
            "Add a valid package.json in your agent's launch folder (or point the "
            "subfolder setting to the folder containing package.json), then "
            "rebuild."
        ),
    ),
    "runtime_node_package_manager_unpinned": (
        "Node.js packageManager version is not pinned",
        (
            "Your repository requires an exact packageManager version pin (for "
            "example, yarn@4.x.y or pnpm@9.x.y in package.json) to match its "
            "lockfile."
        ),
        (
            "Add an exact packageManager field (name@x.y.z) in package.json "
            "matching your lockfile, then rebuild."
        ),
    ),
    "runtime_node_pnpm_config_dependencies_unsupported": (
        "pnpm configDependencies is not supported",
        (
            "Your repository configures pnpm configDependencies, which executes "
            "code during dependency installation and is disabled in hosted "
            "sandboxes."
        ),
        (
            "Remove configDependencies from your pnpm configuration (package.json "
            "or pnpm-workspace.yaml) and rebuild."
        ),
    ),
    "runtime_node_pnpm_node_version_unsupported": (
        "pnpm Node.js version switching is not supported",
        (
            "Your pnpm configuration requests automatic Node.js version switching, "
            "which is not supported in hosted sandboxes."
        ),
        (
            "Remove pnpm Node version switching settings (such as use-node-version "
            "or manage-package-manager-versions) from .npmrc or "
            "pnpm-workspace.yaml, then rebuild."
        ),
    ),
    "runtime_node_python_options_invalid": (
        "Invalid Python options on a Node.js runtime",
        "Your runtime configuration sets Python-specific options on a Node.js agent.",
        (
            "Remove Python-specific runtime options from your Node.js agent "
            "configuration and rebuild."
        ),
    ),
    "runtime_node_script_missing": (
        "Missing npm/pnpm/yarn script in package.json",
        (
            "The script named in your Node.js start command is not defined under "
            "scripts in package.json."
        ),
        (
            "Add the missing script to package.json (or update your start command "
            "to reference an existing script), then rebuild."
        ),
    ),
    "runtime_node_version_unsupported": (
        "Declared Node.js version is not supported",
        (
            "The Node.js version declared in your repository (such as engines.node "
            "or .nvmrc) is not supported by the hosted sandbox runtime."
        ),
        (
            "Update your declared Node.js version range to a supported Node.js "
            "LTS release and rebuild."
        ),
    ),
    "runtime_node_workdir_outside_source": (
        "Node.js working directory is outside the repository",
        (
            "The configured Node.js working directory resolves outside your "
            "repository source tree."
        ),
        (
            "Set the agent subfolder or working directory to a relative path "
            "inside your repository and rebuild."
        ),
    ),
    "runtime_node_workspace_unbuilt": (
        "Workspace package outputs are missing or unbuilt",
        (
            "A local Node.js workspace package exports compiled files that were "
            "not produced during the workspace build."
        ),
        (
            "Ensure each workspace dependency defines a build script that outputs "
            "its exported entry files (or adjust the package exports), then "
            "rebuild."
        ),
    ),
    "runtime_node_yarn_env_files_unsupported": (
        "Yarn environment injection files are not supported",
        (
            "Your repository uses .yarnrc.yml injectEnvironmentFiles or a "
            ".env.yarn file, which injects unchecked environment variables during "
            "install."
        ),
        (
            "Remove injectEnvironmentFiles from .yarnrc.yml and delete .env.yarn, "
            "supply needed variables under Environment values instead, then "
            "rebuild."
        ),
    ),
    "runtime_node_yarn_plugins_unsupported": (
        "Yarn plugins are not supported",
        (
            "Your .yarnrc.yml configures Yarn plugins, which execute code at "
            "install time and are disabled in hosted sandboxes."
        ),
        "Remove plugins from .yarnrc.yml and rebuild.",
    ),
}

_RUNTIME_NODE_CODE_RE = re.compile(r"\b(runtime_node_[a-z0-9_]+)\b")

_RUNTIME_NODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    *(
        (re.compile(rf"\b{re.escape(node_code)}\b.*"), spec[1])
        for node_code, spec in _RUNTIME_NODE_DIAGNOSES.items()
    ),
    (
        re.compile(r"\bruntime_node_[a-z0-9_]+\b.*"),
        _RUNTIME_NODE_GENERIC_MESSAGE,
    ),
)

_AGENT_CODE_ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    *_SECRET_MATERIAL_PATTERNS,
    *_RUNTIME_NODE_PATTERNS,
    (
        re.compile(
            r"(?:generated_runtime_entrypoint_ambiguous|component_ambiguous):.*"
        ),
        "Could not uniquely determine your agent's entrypoint in the repository.",
    ),
    (
        re.compile(r"(?:runtime_dockerfile_unsupported|managed_name_unsupported):.*"),
        "Your repository's Docker or Compose configuration uses an unsupported setup.",
    ),
    (
        re.compile(r"psql:.*ERROR:\s+.*"),
        "Your repository's database schema or seed SQL failed to execute in PostgreSQL.",
    ),
    (
        re.compile(r"(?:anthropic|openai|google\.genai)\.\w*Error:.*"),
        "Your agent code made a model API call that the provider rejected.",
    ),
    (
        re.compile(r"\b(SyntaxError|IndentationError|TabError)\b.*"),
        "Your agent code has a syntax error and could not be loaded.",
    ),
    (
        re.compile(r"\b(ModuleNotFoundError|ImportError)\b.*"),
        "Your agent code is missing a Python dependency or has a broken import.",
    ),
    (
        re.compile(r"(?:Cannot find module|ERR_MODULE_NOT_FOUND).*"),
        "Your agent code is missing a Node.js module or dependency.",
    ),
    (
        re.compile(
            r"\b(NameError|TypeError|AttributeError|ValueError|ZeroDivisionError|ReferenceError)\b.*"
        ),
        "Your agent raised an unhandled error while starting or handling requests.",
    ),
    (
        re.compile(
            r"(?:TimeoutExpired:.*timed out|submitted command (?:exited|produced no stdout)|Failed to spawn:|depends_on/spawn_failed|exited before started_check passed).*"
        ),
        "Your agent command crashed, timed out, or exited before becoming ready during validation.",
    ),
    (
        re.compile(
            r"(?:build/build_failed|ERROR:\s*Could not find a version|No matching distribution found|npm ERR!|ERR_PNPM_|uv sync.*failed).*",
            re.IGNORECASE,
        ),
        "Installing your agent's dependencies failed.",
    ),
    (
        re.compile(
            r"(?:depends_on_timeout|readiness probe did not pass|started_check did not pass).*"
        ),
        "Your agent started, but its server or readiness probe did not pass in time (check bound port and health endpoint).",
    ),
    (
        re.compile(
            r"(?:Address already in use|EADDRINUSE|failed to bind|could not start server).*",
            re.IGNORECASE,
        ),
        "Your agent server failed to bind and start cleanly.",
    ),
)

# Mirrors simulate.services.harness_failure_attribution._BUILD_FAILED_PROCESS_RE
_BUILD_FAILED_PROCESS_RE = re.compile(r"\bbuild/build_failed \(([^)]+)\): ")
_HARNESS_OWNED_BUILD_PROCESSES = frozenset({"tool-proxy", "world-door", "mcp-toolbox"})

_INSTALL_FAILURE_CODES = frozenset(
    {
        "dependency_install_failed",
        "source_build_failed",
        "build_failed",
    }
)

_LOOPBACK_HOST_RE = re.compile(
    r"(?:^|[\s:/@\[\(])(?:127(?:\.\d{1,3}){3}|localhost|::1|0\.0\.0\.0)(?:$|[\s:/\]\),;])",
    re.IGNORECASE,
)

_TRANSIENT_INSTALL_RETRY_RE = re.compile(
    r"(?:\bWARNING:\s*Retrying\b|\bRetrying\s*\(Retry\()",
    re.IGNORECASE,
)

_NON_FATAL_NPM_WARN_RE = re.compile(
    r"^\s*(?:npm\s+warn\b|warning\b|WARN\b.*\bWill retry\b)",
    re.IGNORECASE,
)

_PIP_INSTALL_FAILED_RE = re.compile(
    r"(?:ERROR:\s*Could not find a version that satisfies the requirement|"
    r"ERROR:\s*No matching distribution found\b)",
    re.IGNORECASE,
)

_INSTALL_SUCCESS_BOUNDARY_RE = re.compile(
    r"(?:"
    r"\bSuccessfully installed\b"
    r"|\badded\s+\d+\s+packages?\b"
    r"|\bDone in\s+\d+(?:\.\d+)?\s*(?:ms|s)\b"
    r"|\bInstalled\s+\d+\s+packages?\b"
    r")",
    re.IGNORECASE,
)

_NON_BOUNDARY_AGENT_CODE_MESSAGES = frozenset(
    {
        "Installing your agent's dependencies failed.",
        "Your agent command crashed, timed out, or exited before becoming ready during validation.",
    }
)
_AGENT_CODE_BOUNDARY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    pattern
    for pattern, message in _AGENT_CODE_ERROR_PATTERNS
    if message not in _NON_BOUNDARY_AGENT_CODE_MESSAGES
)

_PIP_FROM_VERSIONS_RE = re.compile(r"\(from versions:\s*([^)]+)\)", re.IGNORECASE)
_PIP_FAILED_REQ_RE = re.compile(
    r"(?:satisfies the requirement|No matching distribution found for)\s+([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_PIP_SIMPLE_PKG_RE = re.compile(r"/simple/([A-Za-z0-9._-]+)/", re.IGNORECASE)


def _normalize_pip_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


_UV_REQUEST_ERROR_RE = re.compile(
    r"(?:error sending request for url\s*\([^)]+\)|Failed to fetch:\s*`?https?://)",
    re.IGNORECASE,
)

_UV_CAUSED_BY_NETWORK_RE = re.compile(
    r"Caused by:.*(?:dns error|failed to lookup|connection refused|connection reset|"
    r"timed out|proxy|tls|error trying to connect|temporary failure in name resolution|"
    r"name or service not known)",
    re.IGNORECASE,
)

_PUBLIC_PACKAGE_REGISTRY_RE = re.compile(
    r"\b(?:"
    r"registry\.npmjs\.org"
    r"|registry\.yarnpkg\.com"
    r"|pypi\.org"
    r"|files\.pythonhosted\.org"
    r"|registry\.pypi\.org"
    r"|crates\.io"
    r"|static\.crates\.io"
    r"|index\.crates\.io"
    r"|rubygems\.org"
    r"|proxy\.golang\.org"
    r"|sum\.golang\.org"
    r"|repo\.maven\.apache\.org"
    r"|deb\.debian\.org"
    r"|archive\.ubuntu\.com"
    r"|security\.ubuntu\.com"
    r"|dl-cdn\.alpinelinux\.org"
    r")\b",
    re.IGNORECASE,
)

_EXPLICIT_EGRESS_REFUSAL_RE = re.compile(
    r"(?:"
    r"\begress_blocked\b"
    r"|blocked by egress"
    r"|egress policy"
    r"|not in allowed egress"
    r"|disallowed host"
    r"|Tunneling socket could not be established"
    r"|Tunnel connection failed"
    r"|\bProxyError\b"
    r")",
    re.IGNORECASE,
)

_HTTP_403_RE = re.compile(
    r"(?:"
    r"\bERR_PNPM_FETCH_403\b"
    r"|npm (?:ERR!|error) code E403\b"
    r"|403\s+Forbidden"
    r"|403\s+Client\s+Error"
    r"|HTTP\s+403\b"
    r"|status\s+code\s+403\b"
    r")",
    re.IGNORECASE,
)

_REGISTRY_AUTH_ERROR_RE = re.compile(
    r"(?:"
    r"unable to authenticate"
    r"|authentication\s+(?:failed|required|token)"
    r"|invalid\s+(?:auth\s+)?token"
    r"|bad\s+credentials"
    r"|not\s+authorized"
    r"|\bneed\s+auth\b"
    r"|\bnpm_token\b"
    r"|private\s+registry"
    r"|permission\s+denied\s+to\s+package"
    r")",
    re.IGNORECASE,
)

_PRIVATE_REGISTRY_HOST_RE = re.compile(
    r"\b(?:"
    r"npm\.pkg\.github\.com"
    r"|pkgs\.dev\.azure\.com"
    r"|[^\s/]+\.jfrog\.io"
    r"|[^\s/]+\.pkg\.dev"
    r"|[^\s/]+\.d\.codeartifact\.[^\s/]+\.amazonaws\.com"
    r")\b",
    re.IGNORECASE,
)

_INSTALL_NETWORK_REFUSAL_RE = re.compile(
    r"(?:"
    r"\begress_blocked\b"
    r"|blocked by egress"
    r"|egress policy"
    r"|not in allowed egress"
    r"|disallowed host"
    r"|\bENOTFOUND\b"
    r"|\bEAI_AGAIN\b"
    r"|\bECONNREFUSED\b"
    r"|\bEHOSTUNREACH\b"
    r"|\bENETUNREACH\b"
    r"|\bERR_PNPM_FETCH_403\b"
    r"|\bERR_PNPM_META_FETCH_FAIL\b"
    r"|npm (?:ERR!|error) code (?:E403|FETCH_ERROR)\b"
    r"|403\s+Forbidden"
    r"|403\s+Client\s+Error"
    r"|HTTP\s+403\b"
    r"|status\s+code\s+403\b"
    r"|Tunneling socket could not be established"
    r"|Tunnel connection failed"
    r"|\bProxyError\b"
    r"|\bNameResolutionError\b"
    r"|\bNewConnectionError\b"
    r"|Temporary failure in name resolution"
    r"|Failed to establish a new connection"
    r")",
    re.IGNORECASE,
)

_HARNESS_INTERNAL_ERROR_RE = re.compile(
    r"(?:StoreError:\s*no_world_role|Source data invariant review|Completed tool evidence collection failed|Tool contract certification rejected|platform ingress request was rejected)",
    re.IGNORECASE,
)

_CAUSE_DIAGNOSES: dict[str, tuple[str, str, str, str]] = {
    "agent_exited_before_ready": (
        "agent_code",
        "Your agent crashed during startup",
        "Your agent process exited before passing its health/readiness check.",
        "Check your agent's startup code, dependencies, and entrypoint, push a fix (or upload an updated archive), then rebuild.",
    ),
    "agent_not_ready_in_time": (
        "agent_code",
        "Your agent did not become ready in time",
        "Your agent started, but its server or readiness endpoint did not respond before the startup timeout.",
        "Check that your agent listens on the expected port/host and finishes initialization promptly, then update your code and try again.",
    ),
    "chat_ingress_unsupported": (
        "agent_code",
        "Unsupported agent interface",
        "Your agent does not expose a supported HTTP/chat server interface (for example, it only runs as an interactive CLI/REPL).",
        "Expose an HTTP or supported framework endpoint in your agent code, update your repository or archive, and rebuild.",
    ),
    "voice_transport_unsupported": (
        "agent_code",
        "Unsupported voice transport in your agent",
        "Your agent's voice transport could not be wired into the hosted test harness.",
        "Update your agent to use a supported voice transport configuration, then rebuild.",
    ),
    "chat_target_refused": (
        "agent_code",
        "Your agent refused incoming requests",
        "The test harness could not connect to your agent's endpoint (connection refused).",
        "Verify your agent binds to the configured host/port and stays running, then push a fix and try again.",
    ),
    "chat_target_timeout": (
        "agent_code",
        "Your agent timed out responding to test messages",
        "Your agent started, but did not respond to validation messages before timing out.",
        "Check your agent's request handler for hangs or unhandled errors, update your code, and try again.",
    ),
    "dependency_not_ready_in_time": (
        "agent_code",
        "A service your agent depends on failed to start",
        "A dependency service declared by your repository (for example, in Docker Compose) did not become ready in time.",
        "Check your service definitions, migrations, and startup scripts in your repository, fix the issue, and rebuild.",
    ),
    "tool_not_bound": (
        "agent_code",
        "Your agent's tools couldn't be bound to the test world",
        "Your agent started and answered, but its tools aren't in a shape the test world can bind.",
        "Change the listed tools to module-level definitions or HTTP endpoints (see Supported agents -> Tool shapes), then rebuild.",
    ),
}

_CODE_OWNER_CODES = frozenset(
    {
        "source_subfolder_not_found",
        "unsupported_chat_ingress",
        "generated_runtime_plan_invalid",
        "agent_exited_before_ready",
        "agent_not_ready_in_time",
        "chat_ingress_unsupported",
        "voice_transport_unsupported",
        "dependency_install_failed",
        "source_build_failed",
        "build_failed",
        "seed_failed",
        "depends_on_timeout",
        "bundle_secret_material_detected",
        "bundle_secret_file_forbidden",
        "generated_runtime_secret_material_detected",
        *_RUNTIME_NODE_DIAGNOSES,
        "runtime_dockerfile_unsupported",
        "managed_name_unsupported",
        "component_ambiguous",
        "runtime_environment_reserved_name",
        "agent_type_unsupported",
        "tool_not_bound",
    }
)

_UNSUPPORTED_RUNTIME_CODES = frozenset(
    {
        "runtime_bun_toolchain_missing",
        "runtime_unsupported",
    }
)

_CONFIG_OWNER_CODES = frozenset(
    {
        "credential_unavailable",
        "provider_credentials_invalid",
        "provider_endpoint_invalid",
        "livekit_agent_name_missing",
        "phone_number_invalid",
        "agent_prompt_missing",
        "agent_prompt_too_long",
        "provider_import_public_capability_invalid",
        "provider_import_public_capability_ambiguous",
        "provider_lifecycle_connector_mismatch",
        "provider_tool_implementation_missing",
        "build_input_rounds_exceeded",
    }
)
# ALK provider configuration errors only reach Django in an authoring failure's text.
_CONFIG_CODES_IN_MESSAGE = (
    "provider_import_public_capability_invalid",
    "provider_import_public_capability_ambiguous",
    "provider_lifecycle_connector_mismatch",
    "provider_tool_implementation_missing",
)


def _sanitize_excerpt(text: str, secret_values: Iterable[str] = ()) -> str:
    cleaned = _INTERNAL_PATH_RE.sub("[harness]", text)
    cleaned = _SOURCE_PREFIX_RE.sub("", cleaned)
    return redact_log_text(cleaned, secret_values).strip()


def _matches_blocked_host(text: str, blocked_hosts: tuple[str, ...]) -> bool:
    lowered = text.lower()
    for host in blocked_hosts:
        candidate = host.strip().lower()
        if not candidate:
            continue
        pattern = (
            r"(?:^|[\s:/@\[\(\'\"`])"
            + re.escape(candidate)
            + r"(?:$|[\s:/\]\),;\'\"`])"
        )
        if re.search(pattern, lowered):
            return True
    return False


def _is_customer_install_step(code: str, primary_failure_text: str) -> bool:
    if code in _INSTALL_FAILURE_CODES:
        return True
    match = _BUILD_FAILED_PROCESS_RE.search(primary_failure_text)
    if match is None:
        return False
    process = match.group(1).strip()
    return bool(process) and process not in _HARNESS_OWNED_BUILD_PROCESSES


def _extract_egress_refusal_line(
    raw_sources: list[str],
    *,
    secret_values: Iterable[str] = (),
) -> str | None:
    """Return a sanitized refusal line for an explicit egress_blocked failure."""
    for text in raw_sources:
        if not text:
            continue
        for raw_line in reversed(text.splitlines()):
            line = raw_line.strip()
            if not line or _NON_FATAL_NPM_WARN_RE.search(line):
                continue
            is_explicit = bool(_EXPLICIT_EGRESS_REFUSAL_RE.search(line))
            if not is_explicit and _LOOPBACK_HOST_RE.search(line):
                continue
            if _TRANSIENT_INSTALL_RETRY_RE.search(line) and not is_explicit:
                continue
            if _INSTALL_NETWORK_REFUSAL_RE.search(line):
                return _sanitize_excerpt(line, secret_values)[:400]
    return None


def _extract_uv_multiline_refusal(
    lines: list[str],
    *,
    blocked_hosts: tuple[str, ...],
    secret_values: Iterable[str] = (),
) -> str | None:
    """Match multi-line uv request errors where URL and Caused by: dns/network error span lines."""
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if not _UV_REQUEST_ERROR_RE.search(line):
            continue
        block_lines = [line]
        for nxt in lines[idx + 1 : idx + 6]:
            if nxt.lower().startswith("caused by:"):
                block_lines.append(nxt)
            else:
                break
        block = " | ".join(block_lines)
        has_network_cause = any(
            _UV_CAUSED_BY_NETWORK_RE.search(part)
            or _INSTALL_NETWORK_REFUSAL_RE.search(part)
            for part in block_lines[1:]
        )
        if not has_network_cause:
            continue
        is_explicit = bool(_EXPLICIT_EGRESS_REFUSAL_RE.search(block))
        if not is_explicit and _LOOPBACK_HOST_RE.search(block):
            continue
        if (
            is_explicit
            or _PUBLIC_PACKAGE_REGISTRY_RE.search(block)
            or _matches_blocked_host(block, blocked_hosts)
        ):
            return _sanitize_excerpt(block, secret_values)[:400]
    return None


def _extract_pip_multiline_refusal(
    lines: list[str],
    *,
    blocked_hosts: tuple[str, ...],
    secret_values: Iterable[str] = (),
) -> str | None:
    """Match pip WARNING: Retrying lines when pip subsequently fails to resolve/install."""
    failed_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        if _PIP_INSTALL_FAILED_RE.search(lines[idx]):
            failed_idx = idx
            break
    if failed_idx < 0:
        return None

    # If pip reported available versions other than 'none' on a "Could not find a
    # version" line for this failure, the index was reachable and the failure is a
    # genuine version-pin mismatch rather than an egress/network refusal.
    for check_idx in range(failed_idx, max(failed_idx - 3, -1), -1):
        check_line = lines[check_idx]
        if _INSTALL_SUCCESS_BOUNDARY_RE.search(check_line):
            break
        versions_match = _PIP_FROM_VERSIONS_RE.search(check_line)
        if (
            versions_match is not None
            and versions_match.group(1).strip().lower() != "none"
        ):
            return None

    failed_req_match = _PIP_FAILED_REQ_RE.search(lines[failed_idx])
    failed_pkg = (
        _normalize_pip_pkg_name(failed_req_match.group(1))
        if failed_req_match is not None
        else None
    )

    for idx in range(failed_idx - 1, -1, -1):
        line = lines[idx]
        if _INSTALL_SUCCESS_BOUNDARY_RE.search(line):
            return None
        if not _TRANSIENT_INSTALL_RETRY_RE.search(line):
            continue
        if not _INSTALL_NETWORK_REFUSAL_RE.search(line):
            continue
        is_explicit = bool(_EXPLICIT_EGRESS_REFUSAL_RE.search(line))
        if not is_explicit and _LOOPBACK_HOST_RE.search(line):
            continue
        simple_match = _PIP_SIMPLE_PKG_RE.search(line)
        if (
            failed_pkg is not None
            and simple_match is not None
            and _normalize_pip_pkg_name(simple_match.group(1)) != failed_pkg
        ):
            continue
        is_pip_index = "/simple/" in line.lower() or bool(
            _PUBLIC_PACKAGE_REGISTRY_RE.search(line)
        )
        if is_explicit or is_pip_index or _matches_blocked_host(line, blocked_hosts):
            excerpt_text = f"{line} | {lines[failed_idx]}"
            return _sanitize_excerpt(excerpt_text, secret_values)[:400]
    return None


def _is_agent_code_boundary(line: str) -> bool:
    if (
        _INSTALL_NETWORK_REFUSAL_RE.search(line)
        or _UV_REQUEST_ERROR_RE.search(line)
        or _UV_CAUSED_BY_NETWORK_RE.search(line)
    ):
        return False
    return any(pattern.search(line) for pattern in _AGENT_CODE_BOUNDARY_PATTERNS)


def _active_install_tail(lines: list[str]) -> list[str]:
    """Return only lines after the latest install-success or agent-code boundary.

    A tolerated network warning or refusal that precedes a successful install
    or a later agent-code failure must never override the final failure block.
    """
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if _INSTALL_SUCCESS_BOUNDARY_RE.search(line) or _is_agent_code_boundary(line):
            return lines[idx + 1 :]
    return lines


def _extract_install_network_failure(
    raw_sources: list[str],
    *,
    code: str,
    primary_failure_text: str,
    blocked_hosts: Iterable[str] = (),
    secret_values: Iterable[str] = (),
) -> tuple[str, str] | None:
    """Return (kind, sanitized_excerpt) for an install-step network or private-registry failure."""
    if not _is_customer_install_step(code, primary_failure_text):
        return None

    normalized_hosts = tuple(
        h for h in blocked_hosts if isinstance(h, str) and h.strip()
    )
    has_blocked_hosts = bool(normalized_hosts)
    combined = "\n".join(text for text in raw_sources if text)
    if not combined:
        return None
    combined_has_auth_error = bool(_REGISTRY_AUTH_ERROR_RE.search(combined))

    for text in raw_sources:
        if not text:
            continue
        lines = [raw_line.strip() for raw_line in text.splitlines() if raw_line.strip()]
        lines = _active_install_tail(lines)
        if not lines:
            continue

        for line in reversed(lines):
            if _NON_FATAL_NPM_WARN_RE.search(line):
                continue
            if _TRANSIENT_INSTALL_RETRY_RE.search(line):
                continue
            if not _INSTALL_NETWORK_REFUSAL_RE.search(line):
                continue

            is_explicit_egress = bool(_EXPLICIT_EGRESS_REFUSAL_RE.search(line))
            if not is_explicit_egress and _LOOPBACK_HOST_RE.search(line):
                continue

            is_public_registry = bool(_PUBLIC_PACKAGE_REGISTRY_RE.search(line))
            is_private_registry = bool(_PRIVATE_REGISTRY_HOST_RE.search(line))
            is_403 = bool(_HTTP_403_RE.search(line))
            matches_blocked = _matches_blocked_host(line, normalized_hosts)

            if is_403 and not is_explicit_egress:
                if _REGISTRY_AUTH_ERROR_RE.search(line) or (
                    not has_blocked_hosts
                    and (
                        is_private_registry
                        or (combined_has_auth_error and not is_public_registry)
                    )
                ):
                    return (
                        "private_registry_auth",
                        _sanitize_excerpt(line, secret_values)[:400],
                    )

            if is_explicit_egress or is_public_registry or matches_blocked:
                return ("egress", _sanitize_excerpt(line, secret_values)[:400])

        uv_excerpt = _extract_uv_multiline_refusal(
            lines,
            blocked_hosts=normalized_hosts,
            secret_values=secret_values,
        )
        if uv_excerpt is not None:
            return ("egress", uv_excerpt)

        pip_excerpt = _extract_pip_multiline_refusal(
            lines,
            blocked_hosts=normalized_hosts,
            secret_values=secret_values,
        )
        if pip_excerpt is not None:
            return ("egress", pip_excerpt)

    return None


def _extract_code_evidence(
    raw_texts: list[str],
    patterns: tuple[tuple[re.Pattern[str], str], ...] = _AGENT_CODE_ERROR_PATTERNS,
    secret_values: Iterable[str] = (),
) -> tuple[str | None, str | None]:
    """Return ``(friendly_message, sanitized_excerpt)`` for recognizable user-code errors."""
    for text in raw_texts:
        if not text:
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for pattern, friendly in patterns:
            for idx, line in enumerate(lines):
                if not pattern.search(line):
                    continue
                snippet_lines: list[str] = []
                if idx > 0 and (
                    "File " in lines[idx - 1]
                    or "/work/source/" in lines[idx - 1]
                    or lines[idx - 1].startswith("at ")
                ):
                    snippet_lines.append(lines[idx - 1])
                snippet_lines.append(line)
                excerpt = _sanitize_excerpt("\n".join(snippet_lines), secret_values)[
                    :400
                ]
                return friendly, excerpt
    return None, None


def _is_later_non_addon_fatal(line: str) -> bool:
    if _NON_FATAL_NPM_WARN_RE.search(line):
        return False
    if any(p.search(line) for p, _ in _NATIVE_ADDON_ERROR_PATTERNS):
        return False
    return bool(
        _LATER_GENERIC_ERROR_RE.search(line)
        or _INSTALL_NETWORK_REFUSAL_RE.search(line)
        or _is_agent_code_boundary(line)
    )


def _extract_native_addon_evidence(
    raw_texts: list[str],
    secret_values: Iterable[str] = (),
) -> tuple[str | None, str | None]:
    """Return ``(message, sanitized_excerpt)`` for a fatal Node native-addon load crash.

    Skips non-fatal npm warnings and refuses to shadow a later fatal error in the same log.
    """
    for text in raw_texts:
        if not text:
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        matched_idx: int | None = None
        matched_msg: str | None = None
        for idx, line in enumerate(lines):
            if _NON_FATAL_NPM_WARN_RE.search(line):
                continue
            for pattern, friendly in _NATIVE_ADDON_ERROR_PATTERNS:
                if pattern.search(line):
                    matched_idx = idx
                    matched_msg = friendly
                    break
        if matched_idx is None or matched_msg is None:
            continue
        later_fatal = any(
            _is_later_non_addon_fatal(later) for later in lines[matched_idx + 1 :]
        )
        if later_fatal:
            return None, None
        snippet_lines: list[str] = []
        if matched_idx > 0 and (
            "File " in lines[matched_idx - 1]
            or "/work/source/" in lines[matched_idx - 1]
            or lines[matched_idx - 1].startswith("at ")
        ):
            snippet_lines.append(lines[matched_idx - 1])
        snippet_lines.append(lines[matched_idx])
        excerpt = _sanitize_excerpt("\n".join(snippet_lines), secret_values)[:400]
        return matched_msg, excerpt
    return None, None


def _extract_runtime_node_code(code: str, raw_sources: list[str]) -> str | None:
    """Return a runtime_node_* code from ``code`` or the failure logs/messages."""
    if code.startswith("runtime_node_"):
        return code
    for text in raw_sources:
        if not text:
            continue
        match = _RUNTIME_NODE_CODE_RE.search(text)
        if match is not None:
            return match.group(1)
    return None


def diagnose_build_failure(
    failure: Mapping[str, Any] | None,
    *,
    secret_values: Iterable[str] = (),
    attempt_id: Any = None,
) -> dict[str, Any] | None:
    """Classify a non-input build failure into an actionable, secret-safe user summary.

    Clearly distinguishes issues in the user's own agent code (``owner="agent_code"``)
    from configuration issues, environment authoring issues, and transient platform
    failures so the UI shows a concrete explanation instead of a generic error.
    """
    if not isinstance(failure, Mapping) or not failure:
        return None

    code = str(failure.get("code") or "").strip()
    cause = str(failure.get("cause") or "").strip()
    domain = str(failure.get("domain") or "").strip().lower()
    raw_message = str(failure.get("message") or "").strip()
    cached = (
        cached_attempt_redaction_values(attempt_id) if attempt_id is not None else None
    )
    secrets = (*secret_values, *(cached or ()))

    from simulate.services.harness_failure_attribution import harness_owned_failure

    if harness_owned_failure(failure):
        return {
            "owner": "infrastructure",
            "title": "Temporary build infrastructure issue",
            "message": _sanitize_excerpt(
                raw_message
                or "The build sandbox encountered a temporary infrastructure error.",
                secrets,
            )[:500],
            "action_hint": "Try again to resume from the last completed step.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or "infrastructure_error",
        }

    raw_details = failure.get("details")
    details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}
    raw_harness = details.get("harness_failure")
    harness_failure: Mapping[str, Any] = (
        raw_harness if isinstance(raw_harness, Mapping) else {}
    )
    raw_process_logs = details.get("process_logs")
    if isinstance(raw_process_logs, Mapping):
        process_logs_text = "\n".join(
            v for v in raw_process_logs.values() if isinstance(v, str) and v
        )
    else:
        process_logs_text = str(raw_process_logs or "")
    raw_sources = [
        process_logs_text,
        str(harness_failure.get("message") or ""),
        str(harness_failure.get("detail") or ""),
        raw_message,
        str(details.get("guest_log_tail") or ""),
    ]

    # Do not blame user agent code when the primary failure is a known harness/platform error.
    primary_failure_text = "\n".join(
        p for p in (str(harness_failure.get("message") or ""), raw_message) if p
    )
    harness_internal = bool(_HARNESS_INTERNAL_ERROR_RE.search(primary_failure_text))

    friendly_code_msg, excerpt = (
        (None, None)
        if harness_internal
        else _extract_code_evidence(raw_sources, secret_values=secrets)
    )
    secret_msg, secret_excerpt = (
        (None, None)
        if harness_internal
        else _extract_code_evidence(raw_sources, _SECRET_MATERIAL_PATTERNS, secrets)
    )
    if secret_msg is not None or code in _SECRET_MATERIAL_CODES:
        if code in _SECRET_MATERIAL_CODES:
            secret_code = code
        elif secret_excerpt and "bundle_secret_file_forbidden:" in secret_excerpt:
            secret_code = "bundle_secret_file_forbidden"
        elif secret_excerpt and "bundle_secret_material_detected:" in secret_excerpt:
            secret_code = "bundle_secret_material_detected"
        else:
            secret_code = "generated_runtime_secret_material_detected"

        if secret_code == "bundle_secret_file_forbidden":
            secret_title = "Restricted secret file in your agent code"
            default_secret_msg = (
                "A restricted secret file (such as .env or a private key) was found "
                "in your agent repository while sealing the environment."
            )
            secret_hint = (
                "Remove the secret file from the repository or archive, supply runtime "
                "credentials under Environment values instead, then rebuild. Hosted "
                "builds cannot allowlist committed secret files via a repository setting."
            )
        else:
            secret_title = "Hardcoded secret in your agent code"
            default_secret_msg = (
                "A hardcoded secret or key-like string was detected in your agent "
                "repository while sealing the environment."
                if secret_code == "bundle_secret_material_detected"
                else "A hardcoded secret or key-like string was detected in your agent repository."
            )
            secret_hint = (
                "Remove the hardcoded key from the listed file (or replace example or "
                "fixture keys matching secret patterns with a non-matching placeholder), "
                "supply real credentials under Environment values, then rebuild. Hosted "
                "builds cannot approve key-like strings via a repository setting."
            )

        return {
            "owner": "agent_code",
            "title": secret_title,
            "message": secret_msg or default_secret_msg,
            "action_hint": secret_hint,
            "evidence_excerpt": secret_excerpt,
            "cause": cause or None,
            "code": secret_code,
        }

    if code in _UNSUPPORTED_RUNTIME_CODES or cause in _UNSUPPORTED_RUNTIME_CODES:
        is_bun = (
            code == "runtime_bun_toolchain_missing"
            or cause == "runtime_bun_toolchain_missing"
        )
        return {
            "owner": "environment",
            "title": (
                "Bun runtime is not supported in hosted sandboxes"
                if is_bun
                else "Unsupported agent runtime"
            ),
            "message": _sanitize_excerpt(
                raw_message
                or (
                    "Hosted build sandboxes currently ship Python and Node.js only; "
                    "the Bun runtime is not available."
                    if is_bun
                    else "This repository requires a runtime that is not supported in hosted build sandboxes."
                ),
                secrets,
            )[:500],
            "action_hint": (
                "Use a Python or Node.js runtime (with npm, pnpm, or yarn) and rebuild."
                if is_bun
                else "Use a supported Python or Node.js runtime and rebuild."
            ),
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or cause,
        }

    if code == "agent_type_unsupported":
        return {
            "owner": "agent_code",
            "title": "Unsupported agent type",
            "message": _sanitize_excerpt(
                raw_message or "This agent type is not supported yet.",
                secrets,
            )[:500],
            "action_hint": "Use a supported chat, tool-calling, or voice agent repository/archive.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code,
        }

    if code == EGRESS_BLOCKED or cause == EGRESS_BLOCKED:
        hosts = blocked_hosts_from(failure)
        refusal_excerpt = _extract_egress_refusal_line(
            raw_sources, secret_values=secrets
        )
        return {
            "owner": "environment",
            "title": "Network access blocked by sandbox egress policy",
            "message": _sanitize_excerpt(egress_blocked_message(hosts), secrets)[:500],
            "action_hint": (
                "Allow the required host in Additional egress domains "
                "(security.allowed_egress_domains) and rebuild."
            ),
            "evidence_excerpt": refusal_excerpt,
            "cause": cause or None,
            "code": EGRESS_BLOCKED,
        }

    combined_raw_lower = "\n".join(raw_sources).lower()
    is_build_timeout = (
        "the harness did not finish the build in time" in combined_raw_lower
        or "capabilities_expired" in combined_raw_lower
    )

    skip_native_addon = (
        harness_internal
        or domain == "infrastructure"
        or is_build_timeout
        or cause in _SKIP_NATIVE_ADDON_CAUSES
        or code in _SKIP_NATIVE_ADDON_CAUSES
    )
    native_addon_msg, native_addon_excerpt = (
        (None, None)
        if skip_native_addon
        else _extract_native_addon_evidence(raw_sources, secrets)
    )
    if native_addon_msg is not None:
        return {
            "owner": "environment",
            "title": "Node.js native addon binary is not available in the sandbox",
            "message": _sanitize_excerpt(native_addon_msg, secrets)[:500],
            "action_hint": _NATIVE_ADDON_ACTION_HINT,
            "evidence_excerpt": native_addon_excerpt,
            "cause": cause or None,
            "code": "node_native_addon_unsupported",
        }

    if cause in _CAUSE_DIAGNOSES:
        owner, title, default_msg, action_hint = _CAUSE_DIAGNOSES[cause]
        message = friendly_code_msg or default_msg
        return {
            "owner": owner,
            "title": title,
            "message": _sanitize_excerpt(message, secrets)[:500],
            "action_hint": action_hint,
            "evidence_excerpt": excerpt,
            "cause": cause,
            "code": code or cause,
        }

    from simulate.services.harness_failure_attribution import (
        render_code_sentence,
        seed_decision,
    )

    stored_public_code = str(failure.get("public_code") or "").strip()
    seed_fields = (
        None
        if stored_public_code and stored_public_code != "world_seed_failed"
        else seed_decision(failure)
    )
    if seed_fields is not None:
        return {
            "owner": "environment",
            "title": "The world's starting data couldn't be loaded",
            "message": render_code_sentence("world_seed_failed", seed_fields),
            "action_hint": (
                "Update the starting data for this environment so all values match "
                "the expected column types, then rebuild."
            ),
            "evidence_excerpt": None,
            "cause": "world_seed_failed",
            "code": "world_seed_failed",
        }

    install_network_failure = (
        None
        if (harness_internal or domain == "infrastructure" or is_build_timeout)
        else _extract_install_network_failure(
            raw_sources,
            code=code,
            primary_failure_text=primary_failure_text,
            blocked_hosts=blocked_hosts_from(failure),
            secret_values=secrets,
        )
    )
    if install_network_failure is not None:
        failure_kind, install_refusal_excerpt = install_network_failure
        if failure_kind == "private_registry_auth":
            return {
                "owner": "agent_config",
                "title": "Private package registry authentication failed",
                "message": _sanitize_excerpt(
                    "Installing dependencies failed with HTTP 403 because the private "
                    "package registry rejected the configured credentials.",
                    secrets,
                )[:500],
                "action_hint": (
                    "Check your private registry token or credentials under Environment "
                    "values and rebuild."
                ),
                "evidence_excerpt": install_refusal_excerpt,
                "cause": cause or None,
                "code": code or "private_registry_auth_failed",
            }
        hosts = blocked_hosts_from(failure)
        return {
            "owner": "environment",
            "title": "Package download blocked by sandbox network policy",
            "message": _sanitize_excerpt(
                egress_blocked_message(hosts)
                if hosts
                else (
                    "Installing dependencies failed because the hosted sandbox refused "
                    "or blocked a network request to a package registry."
                ),
                secrets,
            )[:500],
            "action_hint": (
                "Add the required package registry domain to Additional egress domains "
                "(security.allowed_egress_domains) or retry if the registry was temporarily unreachable."
            ),
            "evidence_excerpt": install_refusal_excerpt,
            "cause": cause or None,
            "code": (
                EGRESS_BLOCKED
                if hosts
                else (code or "dependency_install_network_refused")
            ),
        }

    node_code = _extract_runtime_node_code(
        code, raw_sources if not harness_internal else []
    )
    if node_code is not None and node_code in _RUNTIME_NODE_DIAGNOSES:
        node_title, node_msg, node_hint = _RUNTIME_NODE_DIAGNOSES[node_code]
        resolved_code = (
            node_code
            if not code
            or code == "authoring_runtime_validation_failed"
            or code.startswith("runtime_node_")
            else code
        )
        return {
            "owner": "agent_code",
            "title": node_title,
            "message": _sanitize_excerpt(node_msg, secrets)[:500],
            "action_hint": node_hint,
            "evidence_excerpt": excerpt,
            "cause": cause or None,
            "code": resolved_code,
        }

    if (
        friendly_code_msg is not None
        or code in _CODE_OWNER_CODES
        or code.startswith("runtime_node_")
    ):
        return {
            "owner": "agent_code",
            "title": "Issue in your agent code",
            "message": _sanitize_excerpt(
                friendly_code_msg
                or raw_message
                or (
                    _RUNTIME_NODE_GENERIC_MESSAGE
                    if code.startswith("runtime_node_")
                    else "Your agent failed to build or start cleanly."
                ),
                secrets,
            )[:500],
            "action_hint": (
                "Fix this issue in your agent's code (push a fix to your repository or "
                "upload an updated archive), then rebuild or resume."
            ),
            "evidence_excerpt": excerpt,
            "cause": cause or None,
            "code": code or "agent_code_error",
        }

    if code == "authoring_runtime_validation_failed":
        code = next(
            (name for name in _CONFIG_CODES_IN_MESSAGE if f"{name}:" in raw_message),
            code,
        )
    if code in _CONFIG_OWNER_CODES:
        return {
            "owner": "agent_config",
            "title": "Agent configuration issue",
            "message": _sanitize_excerpt(
                raw_message
                or "The agent configuration needs to be updated before the build can continue.",
                secrets,
            )[:500],
            "action_hint": "Update the agent settings or credentials and try again.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code,
        }

    combined_raw = "\n".join(raw_sources)
    if (
        "the harness did not finish the build in time" in combined_raw.lower()
        or "capabilities_expired" in combined_raw.lower()
    ):
        return {
            "owner": "infrastructure",
            "title": "Build timed out before finishing",
            "message": "The build ran out of time in the sandbox before completing all steps.",
            "action_hint": "Resume from the last saved step; earlier completed steps are kept.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or "build_timed_out",
        }

    if domain == "infrastructure":
        return {
            "owner": "infrastructure",
            "title": "Temporary build infrastructure issue",
            "message": _sanitize_excerpt(
                raw_message
                or "The build sandbox encountered a temporary infrastructure error.",
                secrets,
            )[:500],
            "action_hint": "Try again to resume from the last completed step.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or "infrastructure_error",
        }

    return {
        "owner": "environment",
        "title": "Environment build could not complete",
        "message": _sanitize_excerpt(
            raw_message or "The build stopped before finishing validation.",
            secrets,
        )[:500],
        "action_hint": (
            "Review the error details below. If this comes from your agent code or setup, "
            "update your agent and rebuild; otherwise try resuming from the last completed step."
        ),
        "evidence_excerpt": excerpt,
        "cause": cause or None,
        "code": code or "build_failed",
    }
