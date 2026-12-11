"""Open a GitHub Draft PR that wires traceAI zero-code auto-tracing for a connected code agent."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard
from urllib.parse import quote
from uuid import UUID

import requests
import structlog
from django.conf import settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from integrations.services.github_app import (
    _headers as github_api_headers,
)
from integrations.services.github_app import (
    github_app_configured,
    installation_connected,
    installation_has_repository,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
)
from simulate.services.agent_setup import agent_summary
from simulate.services.harness_github import (
    _workspace_installation,
    safe_repository,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import GitHubAppTokenProvider
from simulate.services.voice_binding import workspace_scope_q
from tracer.models.project import Project
from tracer.utils.sdk_urls import sdk_urls

logger = structlog.get_logger(__name__)

TracingLanguage = Literal["python", "node", "go", "java", "dotnet", "ruby", "unknown"]

_TIMEOUT = (5, 30)
_MAX_MANIFEST_BYTES = 256 * 1024
_NO_DRAFTS = "draft pull requests are not supported"
_BRANCH_PREFIX = "futureagi/enable-tracing-"
_ENV_EXAMPLE_NAME = ".env.futureagi.example"
_SETUP_GUIDE_NAME = "TRACING_SETUP.md"
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_NODE_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "npm-shrinkwrap.json",
        "bun.lock",
        "bun.lockb",
    }
)

_TRACEAI_PYTHON_PKG = "fi-instrumentation-otel"
# The first to read FI_TRACES_URL, which a self-hosted install sets: older SDKs
# send spans to FI_BASE_URL, the API, where they are dropped.
_TRACEAI_PYTHON_MIN_VERSION = "1.5.0"
_TRACEAI_PYTHON_REQ = f"{_TRACEAI_PYTHON_PKG}>={_TRACEAI_PYTHON_MIN_VERSION}"
# Quoted for a shell, where ">" redirects.
_TRACEAI_PYTHON_REQ_ARG = f'"{_TRACEAI_PYTHON_REQ}"'
_TRACEAI_PYTHON_MIN_NOTE = (
    f"Make sure it allows version {_TRACEAI_PYTHON_MIN_VERSION} or later,"
    " the first to read `FI_TRACES_URL`."
)
_TRACEAI_NODE_PKG = "@traceai/auto"
_TRACEAI_NODE_VERSION = "^0.4.1"
_TRACEAI_GO_MODULE = "github.com/future-agi/traceAI/go/auto"
_TRACEAI_GO_VERSION = "v0.2.0"
_TRACEAI_JAVA_VERSION = "1.4.1"
_TRACEAI_REPO_URL = "https://github.com/future-agi/traceAI"

_PYTHON_REQ_PRESENT = re.compile(
    r"(?im)^\s*fi[-_]instrumentation[-_]otel(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"
)
_TRACEAI_PYTHON_NAME_RE = r"fi[-_]instrumentation[-_]otel"
# One TOML key segment: bare (`dev`, `my-group`) or quoted (`"my group"`).
_TOML_KEY_PART_RE = r"(?:[A-Za-z0-9_-]+|\"[^\"\n]*\"|'[^'\n]*')"
# Finds fi-instrumentation-otel in pyproject.toml text. Matches:
# - quoted entries: PEP 621 dependency strings, quoted keys and quoted sub-table
#   names, e.g. `"fi-instrumentation-otel>=0.1"`, `"fi-instrumentation-otel" = ...`;
# - bare or dotted keys, e.g. `fi-instrumentation-otel = "^0.1"`,
#   `fi-instrumentation-otel.version = "^0.1"`,
#   `dependencies.fi-instrumentation-otel = "^0.1"`;
# - dependency sub-table headers, e.g. `[tool.poetry.dependencies.<pkg>]` and
#   `[tool.poetry.group.<name>.dependencies.<pkg>]`.
# Each form requires a name boundary after the package name, so names such as
# fi-instrumentation-otel-extra do not match.
_PYPROJECT_PKG_PRESENT = re.compile(
    rf"(?im)[\"']{_TRACEAI_PYTHON_NAME_RE}(?:\[[^\]]*\])?(?:\s|[=<>!~;@\"'])"
    rf"|^[ \t]*(?:{_TOML_KEY_PART_RE}[ \t]*\.[ \t]*)*{_TRACEAI_PYTHON_NAME_RE}"
    rf"[ \t]*(?:\.[ \t]*{_TOML_KEY_PART_RE}[ \t]*)*="
    rf"|^[ \t]*\[[ \t]*(?:{_TOML_KEY_PART_RE}[ \t]*\.[ \t]*)*(?:dev-)?dependencies"
    rf"[ \t]*\.[ \t]*{_TRACEAI_PYTHON_NAME_RE}[ \t]*\]"
)
_PYTHON_SDK_INSTRUMENTORS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?im)^\s*openai(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"), "traceai-openai"),
    (
        re.compile(r"(?im)^\s*anthropic(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"),
        "traceai-anthropic",
    ),
    (
        re.compile(r"(?im)^\s*google[-_]genai(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"),
        "traceai-google-genai",
    ),
    (
        re.compile(r"(?im)^\s*langchain(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"),
        "traceai-langchain",
    ),
    (
        re.compile(r"(?im)^\s*litellm(?:\[[^\]]*\])?(?:\s|[=<>!~;@]|$)"),
        "traceai-litellm",
    ),
)
_SAFE_DOTENV_VALUE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_SAFE_ENTRY_PATH = re.compile(r"^[A-Za-z0-9._/@:+-]+$")
_INLINE_MARKDOWN = re.compile(r"[\\`*\[\]|~]")
_ENTRY_EXTENSIONS: dict[str, TracingLanguage] = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".jsx": "node",
    ".ts": "node",
    ".tsx": "node",
    ".go": "go",
    ".java": "java",
    ".kt": "java",
    ".cs": "dotnet",
    ".rb": "ruby",
}

_FRAMEWORK_INSTRUMENTORS: dict[str, str] = {
    "langchain": "traceAI-langchain",
    "langgraph": "traceAI-langchain",
    "lang_graph": "traceAI-langchain",
    "deepagents": "traceAI-langchain",
    "openai_agents": "traceAI-openai-agents",
    "pydantic_ai": "traceAI-pydantic-ai",
    "pydanticai": "traceAI-pydantic-ai",
    "google_adk": "traceAI-google-adk",
    "adk": "traceAI-google-adk",
    "crewai": "traceAI-crewai",
    "claude_agent_sdk": "traceAI-claude-agent-sdk",
    "agno": "traceAI-agno",
    "livekit": "traceAI-livekit",
    "pipecat": "traceAI-pipecat",
    "litellm": "traceAI-litellm",
    "llamaindex": "traceAI-llamaindex",
    "llama_index": "traceAI-llamaindex",
    "autogen": "traceAI-autogen",
    "ag2": "traceAI-autogen",
    "dspy": "traceAI-DSPy",
    "haystack": "traceAI-haystack",
    "smolagents": "traceAI-smolagents",
    "smol_agents": "traceAI-smolagents",
    "instructor": "traceAI-instructor",
    "guardrails": "traceAI-guardrails",
    "portkey": "traceAI-portkey",
}
_MODEL_PROVIDER_INSTRUMENTORS: dict[str, str] = {
    "anthropic": "traceAI-anthropic",
    "openai": "traceAI-openai",
    "azure": "traceAI-openai",
    "azure_openai": "traceAI-openai",
    "ollama": "traceAI-openai",
    "together": "traceAI-openai",
    "togetherai": "traceAI-openai",
    "together_ai": "traceAI-openai",
    "google": "traceAI-google-genai",
    "gemini": "traceAI-google-genai",
    "google_genai": "traceAI-google-genai",
    "google_ai": "traceAI-google-genai",
    "vertex": "traceAI-vertexai",
    "vertex_ai": "traceAI-vertexai",
    "vertexai": "traceAI-vertexai",
    "bedrock": "traceAI-bedrock",
    "aws_bedrock": "traceAI-bedrock",
    "litellm": "traceAI-litellm",
    "groq": "traceAI-groq",
    "mistral": "traceAI-mistralai",
    "mistralai": "traceAI-mistralai",
    "mistral_ai": "traceAI-mistralai",
}


def _normalize_tech_key(raw: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_")


def instrumentor_packages_for_setup(setup: AgentVersionSetup | None) -> list[str]:
    """Return deduplicated traceAI Python instrumentor packages for a stored setup."""
    if setup is None:
        return []
    packages: list[str] = []
    raw_setup = setup.raw_setup if isinstance(setup.raw_setup, dict) else {}
    framework = raw_setup.get("framework")
    if isinstance(framework, Mapping):
        framework_name = _normalize_tech_key(framework.get("name"))
        if framework_name == "other":
            framework_name = _normalize_tech_key(framework.get("label"))
        if framework_name not in ("", "none", "unknown", "other"):
            pkg = _FRAMEWORK_INSTRUMENTORS.get(framework_name)
            if pkg:
                packages.append(pkg)
    raw_model = raw_setup.get("model")
    model_provider = setup.model_provider or (
        raw_model.get("provider") if isinstance(raw_model, Mapping) else ""
    )
    provider_key = _normalize_tech_key(model_provider)
    if provider_key:
        pkg = _MODEL_PROVIDER_INSTRUMENTORS.get(
            provider_key
        ) or _FRAMEWORK_INSTRUMENTORS.get(provider_key)
        if pkg:
            packages.append(pkg)
    return list(dict.fromkeys(packages))


@dataclass(frozen=True)
class TracingPullRequestResult:
    pr_url: str
    pr_number: int
    branch: str
    created: bool
    language: TracingLanguage
    files_changed: list[str]


@dataclass(frozen=True)
class _TreeEntry:
    path: str
    kind: str
    mode: str
    sha: str
    size: int


@dataclass(frozen=True)
class _PlannedFile:
    content: bytes
    mode: str = "100644"
    allow_overwrite: bool = False


@dataclass(frozen=True)
class _RepoPlan:
    language: TracingLanguage
    files: dict[str, _PlannedFile]
    title: str
    manifest_edited: str | None
    node_pm: str
    python_pm: str
    python_sdks: list[str]
    notes: list[str]


def resolve_agent_for_tracing_pr(
    agent_id: UUID,
    *,
    organization: Organization | None,
    workspace: Workspace | None,
    user: Any,
) -> AgentDefinition | None:
    """Resolve an agent strictly inside the caller's organization and workspace scope."""
    if organization is None:
        return None
    agent = (
        AgentDefinition.no_workspace_objects.select_related(
            "production_project__workspace", "workspace__organization"
        )
        .filter(
            id=agent_id,
            organization=organization,
            deleted=False,
        )
        .filter(workspace_scope_q(workspace, organization.id))
        .first()
    )
    if agent is None:
        return None
    if agent.workspace is not None:
        can_access = getattr(user, "can_access_workspace", None)
        if not callable(can_access) or not can_access(agent.workspace):
            return None
    return agent


class _GitHubClient:
    """Thin GitHub REST client reusing the app's installation token and standard headers."""

    def __init__(self, repository: str, token: str) -> None:
        self.repository = repository
        self._token = token
        self._base_url = str(
            getattr(settings, "GITHUB_API_ENDPOINT", "https://api.github.com")
        ).rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        *,
        action: str,
        expected: tuple[int, ...] = (200,),
        allow_statuses: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> requests.Response:
        try:
            response = requests.request(
                method,
                self._base_url + path,
                headers=github_api_headers(self._token),
                timeout=_TIMEOUT,
                allow_redirects=False,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise HostedHarnessError(
                "tracing_pr_github_unreachable",
                "GitHub could not be reached. Try again shortly.",
                status_code=502,
                retryable=True,
            ) from exc

        if response.status_code in expected or response.status_code in allow_statuses:
            return response
        raise self._refused(response, action=action)

    def _refused(
        self, response: requests.Response, *, action: str
    ) -> HostedHarnessError:
        status_code = response.status_code
        headers = response.headers
        raw_text = response.text or ""
        if self._token:
            raw_text = raw_text.replace(self._token, "[REDACTED]")
        lowered = raw_text.lower()

        if status_code == 429 or (
            status_code == 403
            and (
                headers.get("x-ratelimit-remaining") == "0"
                or headers.get("X-RateLimit-Remaining") == "0"
                or "retry-after" in {k.lower() for k in headers}
                or "rate limit" in lowered
            )
        ):
            return HostedHarnessError(
                "tracing_pr_github_rate_limited",
                "GitHub is rate-limiting the Future AGI GitHub App. Try again in a few"
                " minutes.",
                status_code=429,
                retryable=True,
            )
        if status_code == 403:
            return HostedHarnessError(
                "tracing_pr_github_no_write_access",
                f"The Future AGI GitHub App does not have write permission on"
                f" {self.repository}. Approve contents and pull requests write access"
                " in GitHub.",
                status_code=403,
            )
        if status_code == 404:
            return HostedHarnessError(
                "tracing_pr_repository_not_found",
                f"Repository {self.repository} or its default branch is not accessible"
                " to the GitHub App installation.",
                status_code=404,
            )
        if status_code == 422:
            detail = _github_error_message(raw_text)
            return HostedHarnessError(
                "tracing_pr_github_validation_failed",
                f"GitHub rejected the request during {action}: {detail}",
                status_code=422,
            )
        if status_code >= 500:
            return HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub returned a server error. Try again shortly.",
                status_code=502,
                retryable=True,
            )
        return HostedHarnessError(
            "tracing_pr_github_error",
            f"GitHub returned status {status_code} during {action}.",
            status_code=502,
            retryable=False,
        )

    def read_blob(self, entry: _TreeEntry) -> bytes | None:
        if not _is_regular_file(entry):
            return None
        if entry.size > _MAX_MANIFEST_BYTES:
            logger.info(
                "tracing_pr_manifest_skipped_oversized",
                repository=self.repository,
                path=entry.path,
                size=entry.size,
            )
            return None
        response = self.request(
            "GET",
            f"/repos/{self.repository}/git/blobs/{entry.sha}",
            action=f"read {entry.path}",
        )
        payload = _json_dict(response, action=f"read {entry.path}")
        if payload.get("encoding") != "base64" or not isinstance(
            payload.get("content"), str
        ):
            return None
        try:
            decoded = base64.b64decode(payload["content"], validate=False)
        except ValueError:
            return None
        if len(decoded) > _MAX_MANIFEST_BYTES:
            return None
        return decoded

    def list_tree(self, tree_sha: str) -> dict[str, _TreeEntry]:
        response = self.request(
            "GET",
            f"/repos/{self.repository}/git/trees/{tree_sha}",
            action="inspect repository tree",
        )
        payload = _json_dict(response, action="inspect repository tree")
        if payload.get("truncated"):
            raise HostedHarnessError(
                "tracing_pr_tree_truncated",
                "The repository directory has too many entries to inspect safely via"
                " the GitHub API.",
                status_code=422,
            )
        entries: dict[str, _TreeEntry] = {}
        for item in payload.get("tree") or ():
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            kind = str(item.get("type") or "")
            mode = str(item.get("mode") or ("100644" if kind == "blob" else ""))
            sha = str(item.get("sha") or "")
            size = int(item.get("size") or 0)
            if path and sha:
                entries[path] = _TreeEntry(
                    path=path, kind=kind, mode=mode, sha=sha, size=size
                )
        return entries

    def open_pr_for_branch(
        self, branch: str, *, base_branch: str
    ) -> dict[str, Any] | None:
        owner = self.repository.split("/", 1)[0]
        response = self.request(
            "GET",
            f"/repos/{self.repository}/pulls",
            action="check existing pull requests",
            params={"head": f"{owner}:{branch}", "state": "open", "per_page": 10},
        )
        pulls = _json_list(response, action="check existing pull requests")
        matching_base = next(
            (
                pr
                for pr in pulls
                if (pr.get("base") or {}).get("ref") == base_branch
                and pr.get("html_url")
                and pr.get("number")
            ),
            None,
        )
        if matching_base is not None:
            return matching_base
        return next(
            (pr for pr in pulls if pr.get("html_url") and pr.get("number")),
            None,
        )

    def pr_files(self, pr_number: int) -> list[str]:
        response = self.request(
            "GET",
            f"/repos/{self.repository}/pulls/{pr_number}/files",
            action="list pull request files",
            params={"per_page": 100},
        )
        files = _json_list(response, action="list pull request files")
        return sorted(
            str(item["filename"])
            for item in files
            if isinstance(item, dict) and item.get("filename")
        )

    def create_blob(self, content: bytes) -> str:
        response = self.request(
            "POST",
            f"/repos/{self.repository}/git/blobs",
            action="upload file blob",
            expected=(201,),
            json={
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            },
        )
        sha = str(_json_dict(response, action="upload file blob").get("sha") or "")
        if not sha:
            raise HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub returned no blob SHA.",
                status_code=502,
            )
        return sha

    def create_tree(self, base_tree_sha: str, files: dict[str, _PlannedFile]) -> str:
        tree_entries = [
            {
                "path": path,
                "mode": planned.mode,
                "type": "blob",
                "sha": self.create_blob(planned.content),
            }
            for path, planned in sorted(files.items())
        ]
        response = self.request(
            "POST",
            f"/repos/{self.repository}/git/trees",
            action="create git tree",
            expected=(201,),
            json={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        sha = str(_json_dict(response, action="create git tree").get("sha") or "")
        if not sha:
            raise HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub returned no tree SHA.",
                status_code=502,
            )
        return sha

    def create_commit(self, *, message: str, tree_sha: str, parent_sha: str) -> str:
        response = self.request(
            "POST",
            f"/repos/{self.repository}/git/commits",
            action="create commit",
            expected=(201,),
            json={"message": message, "tree": tree_sha, "parents": [parent_sha]},
        )
        payload = _json_dict(response, action="create commit")
        sha = str(payload.get("sha") or "")
        if not sha:
            raise HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub returned no commit SHA.",
                status_code=502,
            )
        return sha

    def branch_matches_tree(
        self, branch: str, *, tree_sha: str, parent_sha: str
    ) -> bool | None:
        """Return None if branch does not exist, True if it holds the exact same
        commit tree on parent_sha, False if it points anywhere else."""
        response = self.request(
            "GET",
            f"/repos/{self.repository}/git/ref/heads/{quote(branch, safe='/')}",
            action=f"check branch {branch}",
            allow_statuses=(404,),
        )
        if response.status_code == 404:
            return None
        head_sha = str(
            (
                _json_dict(response, action=f"check branch {branch}").get("object")
                or {}
            ).get("sha")
            or ""
        )
        if not head_sha:
            return False
        commit_resp = self.request(
            "GET",
            f"/repos/{self.repository}/git/commits/{head_sha}",
            action=f"read head commit of {branch}",
        )
        commit_data = _json_dict(commit_resp, action=f"read head commit of {branch}")
        commit_tree = str((commit_data.get("tree") or {}).get("sha") or "")
        parents = [
            str(parent.get("sha") or "")
            for parent in (commit_data.get("parents") or ())
            if isinstance(parent, dict)
        ]
        return commit_tree == tree_sha and parents == [parent_sha]


def open_tracing_pull_request(
    agent: AgentDefinition,
    *,
    workspace: Workspace | None = None,
) -> TracingPullRequestResult:
    """Open (or return an existing open) GitHub Draft PR wiring traceAI auto-tracing."""
    runtime = _active_agent_runtime(agent)
    if (
        runtime is None
        or runtime.source_kind != HarnessAgentVersionRuntime.SourceKind.GITHUB
    ):
        raise HostedHarnessError(
            "tracing_pr_github_required",
            "Opening a tracing pull request is only supported for agents connected"
            " from a GitHub repository.",
            status_code=400,
        )

    summary_kind = agent_summary(agent.id).kind
    if summary_kind is not None and summary_kind != "source":
        raise HostedHarnessError(
            "tracing_pr_github_required",
            "Opening a tracing pull request is only supported for code agents"
            " connected from a GitHub repository.",
            status_code=400,
        )

    source = runtime.source or {}
    repository = str(source.get("repository") or "").strip()
    if not safe_repository(repository):
        raise HostedHarnessError(
            "tracing_pr_repository_invalid",
            "The agent does not have a valid GitHub repository.",
            status_code=400,
        )

    subfolder = _safe_subfolder(source.get("subfolder"))

    project = agent.production_project
    if not _project_is_linkable_for_agent(project, agent, workspace):
        raise HostedHarnessError(
            "tracing_pr_project_unlinked",
            "Link a tracing project to this agent before opening a tracing pull"
            " request.",
            status_code=400,
        )

    installation_id = _resolve_installation_id(agent, runtime, workspace=workspace)
    branch = _branch_name(project.name, str(project.id), subfolder)
    entry = _sanitize_entry(
        (runtime.agent_payload or {}).get("entry")
        or (runtime.source or {}).get("entry")
    )

    with GitHubAppTokenProvider.from_settings().credential(installation_id) as token:
        gh = _GitHubClient(repository, token)

        repo_resp = gh.request(
            "GET",
            f"/repos/{repository}",
            action="read repository metadata",
        )
        repo_data = _json_dict(repo_resp, action="read repository metadata")
        if repo_data.get("archived"):
            raise HostedHarnessError(
                "tracing_pr_repository_archived",
                f"Repository {repository} is archived and cannot accept pull requests.",
                status_code=400,
            )
        base_branch = str(repo_data.get("default_branch") or "").strip()
        if not base_branch:
            raise HostedHarnessError(
                "tracing_pr_repository_not_found",
                f"Repository {repository} has no default branch.",
                status_code=404,
            )

        base_ref_resp = gh.request(
            "GET",
            f"/repos/{repository}/git/ref/heads/{quote(base_branch, safe='/')}",
            action=f"read branch {base_branch}",
        )
        base_commit_sha = str(
            (
                _json_dict(base_ref_resp, action=f"read branch {base_branch}").get(
                    "object"
                )
                or {}
            ).get("sha")
            or ""
        )
        if not base_commit_sha:
            raise HostedHarnessError(
                "tracing_pr_repository_not_found",
                f"Default branch '{base_branch}' of {repository} has no commit.",
                status_code=404,
            )

        base_commit_resp = gh.request(
            "GET",
            f"/repos/{repository}/git/commits/{base_commit_sha}",
            action="read default branch commit",
        )
        base_tree_sha = str(
            (
                _json_dict(base_commit_resp, action="read default branch commit").get(
                    "tree"
                )
                or {}
            ).get("sha")
            or ""
        )
        if not base_tree_sha:
            raise HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub returned no tree for the default branch commit.",
                status_code=502,
            )

        target_entries = _resolve_target_tree(gh, base_tree_sha, subfolder)
        language = _detect_language(target_entries, entry=entry)

        existing_pr = gh.open_pr_for_branch(branch, base_branch=base_branch)
        if existing_pr is not None:
            pr_number = int(existing_pr["number"])
            return TracingPullRequestResult(
                pr_url=str(existing_pr["html_url"]),
                pr_number=pr_number,
                branch=branch,
                created=False,
                language=language,
                files_changed=_reusable_pr_files(gh, pr_number, subfolder),
            )

        plan = _build_plan(
            gh=gh,
            entries=target_entries,
            subfolder=subfolder,
            language=language,
            project_name=project.name,
            agent_name=agent.agent_name,
            entry=entry,
        )

        changed_files, skipped_existing = _filter_unchanged_files(
            gh, target_entries, subfolder, plan.files
        )
        if not changed_files:
            raise HostedHarnessError(
                "tracing_pr_already_configured",
                f"Repository {repository} already contains the Future AGI tracing"
                f" configuration on '{base_branch}'.",
                status_code=409,
            )

        files_changed = sorted(changed_files.keys())
        all_notes = [
            *plan.notes,
            *(
                f"Kept existing {_md_code(path)} unchanged."
                for path in skipped_existing
            ),
        ]
        pr_body = _pr_body(
            language=plan.language,
            project_name=project.name,
            agent_name=agent.agent_name,
            entry=entry,
            files=files_changed,
            manifest_edited=(
                plan.manifest_edited if plan.manifest_edited in changed_files else None
            ),
            node_pm=plan.node_pm,
            python_pm=plan.python_pm,
            python_sdks=plan.python_sdks,
            notes=all_notes,
        )

        new_tree_sha = gh.create_tree(base_tree_sha, changed_files)

        branch_state = gh.branch_matches_tree(
            branch, tree_sha=new_tree_sha, parent_sha=base_commit_sha
        )
        if branch_state is False:
            raise HostedHarnessError(
                "tracing_pr_branch_exists",
                f"Branch '{branch}' already exists on {repository} without an open"
                " pull request. Delete or rename that branch on GitHub and try again.",
                status_code=409,
            )

        if branch_state is None:
            commit_sha = gh.create_commit(
                message=f"{plan.title}\n\nConfigured Future AGI traceAI auto-tracing.",
                tree_sha=new_tree_sha,
                parent_sha=base_commit_sha,
            )
            ref_resp = gh.request(
                "POST",
                f"/repos/{repository}/git/refs",
                action=f"create branch {branch}",
                expected=(201,),
                allow_statuses=(422,),
                json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
            )
            if ref_resp.status_code == 422:
                if "already exists" not in ref_resp.text.lower():
                    raise gh._refused(ref_resp, action=f"create branch {branch}")
                raced_pr = gh.open_pr_for_branch(branch, base_branch=base_branch)
                if raced_pr is not None:
                    pr_number = int(raced_pr["number"])
                    return TracingPullRequestResult(
                        pr_url=str(raced_pr["html_url"]),
                        pr_number=pr_number,
                        branch=branch,
                        created=False,
                        language=plan.language,
                        files_changed=_reusable_pr_files(gh, pr_number, subfolder),
                    )
                if (
                    gh.branch_matches_tree(
                        branch, tree_sha=new_tree_sha, parent_sha=base_commit_sha
                    )
                    is not True
                ):
                    raise HostedHarnessError(
                        "tracing_pr_branch_exists",
                        f"Branch '{branch}' already exists on {repository} without an"
                        " open pull request. Delete or rename that branch on GitHub"
                        " and try again.",
                        status_code=409,
                    )

        pr_payload = {
            "title": plan.title,
            "head": branch,
            "base": base_branch,
            "body": pr_body,
            "draft": True,
        }
        pr_resp = gh.request(
            "POST",
            f"/repos/{repository}/pulls",
            action="open draft pull request",
            expected=(201,),
            allow_statuses=(422,),
            json=pr_payload,
        )
        if pr_resp.status_code == 422 and _NO_DRAFTS in pr_resp.text.lower():
            pr_resp = gh.request(
                "POST",
                f"/repos/{repository}/pulls",
                action="open pull request",
                expected=(201,),
                allow_statuses=(422,),
                json={**pr_payload, "draft": False},
            )
        if pr_resp.status_code == 422:
            if "already exists" in pr_resp.text.lower():
                raced_pr = gh.open_pr_for_branch(branch, base_branch=base_branch)
                if raced_pr is not None:
                    pr_number = int(raced_pr["number"])
                    return TracingPullRequestResult(
                        pr_url=str(raced_pr["html_url"]),
                        pr_number=pr_number,
                        branch=branch,
                        created=False,
                        language=plan.language,
                        files_changed=_reusable_pr_files(gh, pr_number, subfolder),
                    )
            raise gh._refused(pr_resp, action="open draft pull request")

        created_pr = _json_dict(pr_resp, action="open draft pull request")
        pr_url = str(created_pr.get("html_url") or "")
        pr_number = int(created_pr.get("number") or 0)
        if not pr_url or pr_number <= 0:
            raise HostedHarnessError(
                "tracing_pr_github_error",
                "GitHub opened a pull request without returning its URL or number.",
                status_code=502,
            )

    logger.info(
        "agent_tracing_pull_request_opened",
        agent_definition_id=str(agent.id),
        project_id=str(project.id),
        repository=repository,
        branch=branch,
        pr_number=pr_number,
        language=plan.language,
        files_changed=files_changed,
    )
    return TracingPullRequestResult(
        pr_url=pr_url,
        pr_number=pr_number,
        branch=branch,
        created=True,
        language=plan.language,
        files_changed=files_changed,
    )


def _active_agent_runtime(
    agent: AgentDefinition,
) -> HarnessAgentVersionRuntime | None:
    """Resolve the runtime for the agent's active version only (or initial draft when
    no active version exists yet). Never falls back to archived/deprecated versions."""
    versions = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=agent.id,
        deleted=False,
    )
    current_version = (
        versions.filter(status=AgentVersion.StatusChoices.ACTIVE)
        .order_by("-version_number")
        .first()
    )
    if current_version is None:
        current_version = (
            versions.filter(status=AgentVersion.StatusChoices.DRAFT)
            .order_by("-version_number")
            .first()
        )
    if current_version is None:
        return None
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=agent.id,
            agent_version_id=current_version.id,
        )
        .defer("credential_blob", "diff")
        .first()
    )


def _project_is_linkable_for_agent(
    project: Project | None,
    agent: AgentDefinition,
    workspace: Workspace | None,
) -> TypeGuard[Project]:
    if (
        project is None
        or project.deleted
        or project.organization_id != agent.organization_id
        or project.simulation_agent_id is not None
    ):
        return False
    if agent.workspace_id is not None:
        return project.workspace_id == agent.workspace_id
    if workspace is not None and not workspace.is_default:
        return project.workspace_id == workspace.id
    return project.workspace_id is None or bool(
        project.workspace is not None and project.workspace.is_default
    )


def _resolve_target_workspace_id(
    agent: AgentDefinition, workspace: Workspace | None
) -> Any:
    target_workspace_id = agent.workspace_id or (
        workspace.id if workspace is not None else None
    )
    if target_workspace_id is None:
        target_workspace_id = (
            Workspace.no_workspace_objects.filter(
                organization_id=agent.organization_id,
                is_default=True,
                is_active=True,
            )
            .values_list("id", flat=True)
            .first()
        )
    return target_workspace_id


def _has_github_write_access(
    agent: AgentDefinition,
    runtime: HarnessAgentVersionRuntime | None,
    *,
    workspace: Workspace | None,
) -> bool:
    if (
        runtime is None
        or runtime.source_kind != HarnessAgentVersionRuntime.SourceKind.GITHUB
    ):
        return False
    target_workspace_id = _resolve_target_workspace_id(agent, workspace)
    access = (runtime.agent_payload or {}).get("source_access") or {}
    source = runtime.source or {}
    configured_id = str(
        access.get("installation_id") or source.get("installation_id") or ""
    ).strip()
    if configured_id:
        return configured_id.isdigit() and installation_connected(
            organization_id=agent.organization_id,
            workspace_id=target_workspace_id,
            installation_id=configured_id,
        )
    workspace_installation = _workspace_installation(
        agent.organization_id, target_workspace_id
    )
    if workspace_installation and workspace_installation.isdigit():
        return installation_has_repository(
            workspace_installation,
            repository=str(source.get("repository") or ""),
            repository_id=access.get("repository_id") or source.get("repository_id"),
        )
    return False


def agent_tracing_setup(
    agent: AgentDefinition,
    *,
    versions: Sequence[AgentVersion] | None = None,
    runtimes: Mapping[UUID, HarnessAgentVersionRuntime] | None = None,
    workspace: Workspace | None = None,
) -> dict[str, Any]:
    """Return detected tracing setup hints and GitHub write status for an agent."""
    if versions is None:
        runtime = _active_agent_runtime(agent)
        target_version_id = runtime.agent_version_id if runtime is not None else None
    else:
        target_version = max(
            (v for v in versions if v.status == AgentVersion.StatusChoices.ACTIVE),
            key=lambda v: v.version_number,
            default=None,
        ) or max(
            (v for v in versions if v.status == AgentVersion.StatusChoices.DRAFT),
            key=lambda v: v.version_number,
            default=None,
        )
        target_version_id = target_version.id if target_version is not None else None
        if target_version_id is None:
            runtime = None
        elif runtimes is not None:
            runtime = runtimes.get(target_version_id)
        else:
            runtime = (
                HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    agent_definition_id=agent.id,
                    agent_version_id=target_version_id,
                )
                .defer("credential_blob", "diff")
                .first()
            )

    setup = (
        AgentVersionSetup.no_workspace_objects.filter(
            agent_version_id=target_version_id,
            status=AgentVersionSetup.Status.STORED,
        )
        .only("model_provider", "raw_setup")
        .first()
        if target_version_id is not None
        else None
    )
    raw_entry = (
        (runtime.agent_payload or {}).get("entry")
        or (runtime.source or {}).get("entry")
        if runtime is not None
        else None
    )
    entry = _sanitize_entry(raw_entry) or None
    is_github = (
        runtime is not None
        and runtime.source_kind == HarnessAgentVersionRuntime.SourceKind.GITHUB
    )
    return {
        "entry": entry,
        "instrumentor_packages": instrumentor_packages_for_setup(setup),
        "github_write_access": _has_github_write_access(
            agent, runtime, workspace=workspace
        ),
        "github_app_configured": github_app_configured() if is_github else False,
    }


def _resolve_installation_id(
    agent: AgentDefinition,
    runtime: HarnessAgentVersionRuntime,
    *,
    workspace: Workspace | None,
) -> str:
    target_workspace_id = _resolve_target_workspace_id(agent, workspace)

    access = (runtime.agent_payload or {}).get("source_access") or {}
    source = runtime.source or {}
    configured_id = str(
        access.get("installation_id") or source.get("installation_id") or ""
    ).strip()
    if configured_id:
        if not configured_id.isdigit() or not installation_connected(
            organization_id=agent.organization_id,
            workspace_id=target_workspace_id,
            installation_id=configured_id,
        ):
            raise HostedHarnessError(
                "tracing_pr_github_not_connected",
                "The GitHub App installation for this repository is not connected or"
                " is suspended. Reconnect GitHub in Settings > Integrations.",
                status_code=400,
            )
        return configured_id

    workspace_installation = _workspace_installation(
        agent.organization_id, target_workspace_id
    )
    if workspace_installation and workspace_installation.isdigit():
        return workspace_installation

    raise HostedHarnessError(
        "tracing_pr_github_not_connected",
        "Connect the Future AGI GitHub App in Settings > Integrations to open a draft"
        " pull request.",
        status_code=400,
    )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _safe_subfolder(raw: Any) -> str:
    raw_text = str(raw or "")
    if _has_control_chars(raw_text) or "`" in raw_text:
        raise HostedHarnessError(
            "tracing_pr_repository_invalid",
            "The agent's repository subfolder path is invalid.",
            status_code=400,
        )
    text = raw_text.strip().strip("/")
    if not text:
        return ""
    parts = text.split("/")
    if any(part in ("", ".", "..") or "\\" in part for part in parts):
        raise HostedHarnessError(
            "tracing_pr_repository_invalid",
            "The agent's repository subfolder path is invalid.",
            status_code=400,
        )
    return "/".join(parts)


def _sanitize_entry(raw: Any) -> str:
    """Keep a repo-relative entry path only when it contains safe path characters."""
    text = str(raw or "").strip()
    if (
        not text
        or _has_control_chars(text)
        or "`" in text
        or ".." in text.split("/")
        or text.startswith(("/", "-"))
        or not _SAFE_ENTRY_PATH.fullmatch(text)
    ):
        return ""
    return text


def _is_regular_file(entry: _TreeEntry | None) -> TypeGuard[_TreeEntry]:
    return (
        entry is not None and entry.kind == "blob" and entry.mode in _REGULAR_FILE_MODES
    )


def _resolve_target_tree(
    gh: _GitHubClient, root_tree_sha: str, subfolder: str
) -> dict[str, _TreeEntry]:
    entries = gh.list_tree(root_tree_sha)
    if not subfolder:
        return entries
    for segment in subfolder.split("/"):
        child = entries.get(segment)
        if child is None or child.kind != "tree":
            raise HostedHarnessError(
                "tracing_pr_repository_not_found",
                f"Subfolder '{subfolder}' was not found on the default branch of"
                f" {gh.repository}.",
                status_code=404,
            )
        entries = gh.list_tree(child.sha)
    return entries


def _branch_name(project_name: str, project_id: str, subfolder: str = "") -> str:
    """Branch unique per project and subfolder; the name slug alone can collide."""
    slug = re.sub(r"[^a-z0-9]+", "-", project_name.lower()).strip("-")[:48].rstrip("-")
    branch = f"{_BRANCH_PREFIX}{slug or 'project'}-{project_id[:8].lower()}"
    if subfolder:
        branch += "-" + hashlib.sha256(subfolder.encode("utf-8")).hexdigest()[:6]
    return branch


def _reusable_pr_files(gh: _GitHubClient, pr_number: int, subfolder: str) -> list[str]:
    """Return an open PR's files; 409 when none sit under the agent's subfolder."""
    files = gh.pr_files(pr_number)
    prefix = f"{subfolder}/"
    if subfolder and not any(path.startswith(prefix) for path in files):
        raise HostedHarnessError(
            "tracing_pr_branch_exists",
            f"Pull request #{pr_number} on this branch does not change files under"
            f" '{subfolder}'. Close that pull request on GitHub and try again.",
            status_code=409,
        )
    return files


def _entry_language(entry: str) -> TracingLanguage | None:
    file_path = entry.strip().split(":", 1)[0].lower()
    for suffix, lang in _ENTRY_EXTENSIONS.items():
        if file_path.endswith(suffix):
            return lang
    return None


def _detect_language(
    entries: dict[str, _TreeEntry], *, entry: str = ""
) -> TracingLanguage:
    names = {name for name, item in entries.items() if _is_regular_file(item)}
    detected: set[TracingLanguage] = set()
    if names & {
        "pyproject.toml",
        "requirements.txt",
        "setup.py",
        "Pipfile",
        "poetry.lock",
        "uv.lock",
    }:
        detected.add("python")
    if "package.json" in names:
        detected.add("node")
    if "go.mod" in names:
        detected.add("go")
    if names & {"pom.xml", "build.gradle", "build.gradle.kts"}:
        detected.add("java")
    if any(name.endswith((".csproj", ".sln")) for name in names):
        detected.add("dotnet")
    if "Gemfile" in names:
        detected.add("ruby")

    entry_lang = _entry_language(entry)
    if len(detected) == 1:
        return next(iter(detected))
    if entry_lang is not None and (not detected or entry_lang in detected):
        return entry_lang
    return "unknown"


def _prefix_path(subfolder: str, filename: str) -> str:
    return f"{subfolder}/{filename}" if subfolder else filename


def _build_plan(
    *,
    gh: _GitHubClient,
    entries: dict[str, _TreeEntry],
    subfolder: str,
    language: TracingLanguage,
    project_name: str,
    agent_name: str,
    entry: str,
) -> _RepoPlan:
    files: dict[str, _PlannedFile] = {
        _prefix_path(subfolder, _ENV_EXAMPLE_NAME): _PlannedFile(
            content=_env_example_content(project_name).encode("utf-8"),
            mode="100644",
            allow_overwrite=False,
        ),
    }
    manifest_edited: str | None = None
    dep_already_present = False
    notes: list[str] = []
    node_pm = _detect_node_package_manager(entries)
    python_pm = _detect_python_package_manager(entries)
    detected_python_sdks: list[str] = []

    if language == "python":
        req_entry = entries.get("requirements.txt")
        pyproject_entry = entries.get("pyproject.toml")
        pyproject_text = (
            _read_utf8(gh, pyproject_entry)
            if _is_regular_file(pyproject_entry)
            else None
        )
        if pyproject_text:
            detected_python_sdks = _detect_python_sdks(pyproject_text)
            if _PYPROJECT_PKG_PRESENT.search(pyproject_text):
                dep_already_present = True
                notes.append(
                    f"`{_TRACEAI_PYTHON_PKG}` is already listed in `pyproject.toml`."
                    f" {_TRACEAI_PYTHON_MIN_NOTE}"
                )

        if (
            not dep_already_present
            and _is_regular_file(req_entry)
            and not _pyproject_manages_deps(pyproject_text)
        ):
            req_text = _read_utf8(gh, req_entry)
            if req_text is not None:
                detected_python_sdks = sorted(
                    set(detected_python_sdks) | set(_detect_python_sdks(req_text))
                )
                updated_req = _add_python_requirement(req_text)
                if updated_req is not None:
                    req_path = _prefix_path(subfolder, "requirements.txt")
                    files[req_path] = _PlannedFile(
                        content=updated_req.encode("utf-8"),
                        mode=req_entry.mode,
                        allow_overwrite=True,
                    )
                    manifest_edited = req_path
                elif _PYTHON_REQ_PRESENT.search(req_text):
                    dep_already_present = True
                    notes.append(
                        f"`{_TRACEAI_PYTHON_PKG}` is already listed in"
                        f" `requirements.txt`. {_TRACEAI_PYTHON_MIN_NOTE}"
                    )

        if manifest_edited is None and not dep_already_present:
            guide_path = _prefix_path(subfolder, _SETUP_GUIDE_NAME)
            files[guide_path] = _PlannedFile(
                content=_setup_guide_content(
                    language="python",
                    project_name=project_name,
                    agent_name=agent_name,
                    entry=entry,
                    node_pm=node_pm,
                    python_pm=python_pm,
                    python_sdks=detected_python_sdks,
                ).encode("utf-8"),
                mode="100644",
                allow_overwrite=False,
            )

    elif language == "node":
        pkg_entry = entries.get("package.json")
        has_lockfile = any(
            _is_regular_file(entries.get(name)) for name in _NODE_LOCKFILES
        )
        if _is_regular_file(pkg_entry):
            pkg_text = _read_utf8(gh, pkg_entry)
            if pkg_text is not None:
                updated_pkg, already_present = _add_node_dependency(pkg_text)
                if already_present:
                    dep_already_present = True
                    notes.append(
                        f"`{_TRACEAI_NODE_PKG}` is already listed in `package.json`."
                    )
                elif updated_pkg is not None and not has_lockfile:
                    pkg_path = _prefix_path(subfolder, "package.json")
                    files[pkg_path] = _PlannedFile(
                        content=updated_pkg.encode("utf-8"),
                        mode=pkg_entry.mode,
                        allow_overwrite=True,
                    )
                    manifest_edited = pkg_path

        if manifest_edited is None and not dep_already_present:
            guide_path = _prefix_path(subfolder, _SETUP_GUIDE_NAME)
            files[guide_path] = _PlannedFile(
                content=_setup_guide_content(
                    language="node",
                    project_name=project_name,
                    agent_name=agent_name,
                    entry=entry,
                    node_pm=node_pm,
                    python_pm=python_pm,
                    python_sdks=[],
                ).encode("utf-8"),
                mode="100644",
                allow_overwrite=False,
            )

    else:
        guide_path = _prefix_path(subfolder, _SETUP_GUIDE_NAME)
        files[guide_path] = _PlannedFile(
            content=_setup_guide_content(
                language=language,
                project_name=project_name,
                agent_name=agent_name,
                entry=entry,
                node_pm=node_pm,
                python_pm=python_pm,
                python_sdks=[],
            ).encode("utf-8"),
            mode="100644",
            allow_overwrite=False,
        )

    title = _pr_title(project_name)
    return _RepoPlan(
        language=language,
        files=files,
        title=title,
        manifest_edited=manifest_edited,
        node_pm=node_pm,
        python_pm=python_pm,
        python_sdks=detected_python_sdks,
        notes=notes,
    )


def _filter_unchanged_files(
    gh: _GitHubClient,
    entries: dict[str, _TreeEntry],
    subfolder: str,
    planned: dict[str, _PlannedFile],
) -> tuple[dict[str, _PlannedFile], list[str]]:
    changed: dict[str, _PlannedFile] = {}
    skipped_existing: list[str] = []
    prefix = f"{subfolder}/" if subfolder else ""
    for full_path, item in planned.items():
        local_name = (
            full_path[len(prefix) :]
            if prefix and full_path.startswith(prefix)
            else full_path
        )
        existing_entry = entries.get(local_name)
        if existing_entry is not None:
            if not _is_regular_file(existing_entry):
                raise HostedHarnessError(
                    "tracing_pr_path_conflict",
                    f"Cannot write '{full_path}' because a non-file entry (symlink,"
                    " directory, or submodule) already exists at that path.",
                    status_code=409,
                )
            existing_bytes = gh.read_blob(existing_entry)
            if existing_bytes is not None and existing_bytes == item.content:
                continue
            if not item.allow_overwrite:
                skipped_existing.append(full_path)
                continue
        changed[full_path] = item
    return changed, sorted(skipped_existing)


def _read_utf8(gh: _GitHubClient, entry: _TreeEntry | None) -> str | None:
    if entry is None:
        return None
    raw = gh.read_blob(entry)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _pyproject_manages_deps(pyproject_text: str | None) -> bool:
    if not pyproject_text:
        return False
    return bool(
        re.search(
            r"(?m)^\s*\[(project|tool\.poetry|tool\.uv)\b",
            pyproject_text,
        )
    )


def _detect_python_package_manager(entries: dict[str, _TreeEntry]) -> str:
    if _is_regular_file(entries.get("uv.lock")):
        return "uv"
    if _is_regular_file(entries.get("poetry.lock")):
        return "poetry"
    return "pip"


def _detect_node_package_manager(entries: dict[str, _TreeEntry]) -> str:
    if _is_regular_file(entries.get("pnpm-lock.yaml")):
        return "pnpm"
    if _is_regular_file(entries.get("yarn.lock")):
        return "yarn"
    return "npm"


def _detect_python_sdks(text: str) -> list[str]:
    return [pkg for pattern, pkg in _PYTHON_SDK_INSTRUMENTORS if pattern.search(text)]


def _add_python_requirement(text: str) -> str | None:
    """Safely append fi-instrumentation-otel, at its minimum version, to a plain
    requirements.txt.

    Returns None when already present, when hash-checking flags would be broken,
    or when the file ends with an open line continuation.
    """
    if _PYTHON_REQ_PRESENT.search(text):
        return None
    lowered = text.lower()
    if "--hash=" in lowered or "--require-hashes" in lowered:
        return None
    non_empty = [line for line in text.splitlines() if line.strip()]
    if non_empty and non_empty[-1].rstrip().endswith("\\"):
        return None
    newline = "\r\n" if "\r\n" in text else "\n"
    if not text:
        return f"{_TRACEAI_PYTHON_REQ}{newline}"
    body = text if text.endswith(("\n", "\r\n")) else f"{text}{newline}"
    return f"{body}{_TRACEAI_PYTHON_REQ}{newline}"


def _add_node_dependency(text: str) -> tuple[str | None, bool]:
    """Safely add @traceai/auto to package.json dependencies.

    Returns ``(updated_text, already_present)``. Returns ``(None, False)`` when
    the manifest is malformed, a workspace root, or otherwise unsafe to edit.
    """
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None, False
    if not isinstance(parsed, dict):
        return None, False

    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        group = parsed.get(section)
        if isinstance(group, dict) and _TRACEAI_NODE_PKG in group:
            return None, True

    scripts = parsed.get("scripts")
    has_start = isinstance(scripts, dict) and bool(scripts.get("start"))
    if "workspaces" in parsed and not parsed.get("dependencies") and not has_start:
        return None, False

    deps = parsed.get("dependencies")
    if deps is not None and not isinstance(deps, dict):
        return None, False

    updated_deps = dict(deps or {})
    updated_deps[_TRACEAI_NODE_PKG] = _TRACEAI_NODE_VERSION
    parsed["dependencies"] = updated_deps

    indent = _detect_json_indent(text)
    newline = "\r\n" if "\r\n" in text else "\n"
    rendered = json.dumps(parsed, indent=indent, ensure_ascii=False)
    if newline == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    return f"{rendered}{newline}", False


def _detect_json_indent(text: str) -> int | str:
    for line in text.splitlines():
        if line.startswith("\t"):
            return "\t"
        match = re.match(r"^( +)\"", line)
        if match:
            return len(match.group(1))
    return 2


def _clean_single_line(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _format_dotenv_value(value: str) -> str:
    cleaned = _clean_single_line(value)
    if _SAFE_DOTENV_VALUE.fullmatch(cleaned):
        return cleaned
    escaped = (
        cleaned.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _md_escape(value: str) -> str:
    flat = html.escape(_clean_single_line(value), quote=False)
    return _INLINE_MARKDOWN.sub(lambda m: f"\\{m.group(0)}", flat)


def _md_code(value: str) -> str:
    """Wrap a path or value in an inline code span fenced with more backticks than it holds."""
    flat = _clean_single_line(value)
    fence = "`" * (max(map(len, re.findall("`+", flat)), default=0) + 1)
    pad = " " if flat[:1] == "`" or flat[-1:] == "`" else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


def _env_example_content(project_name: str) -> str:
    urls = sdk_urls()
    if urls:
        traces_url = urls.get("traces_url") or ""
        # traceAI defaults to Future AGI Cloud: point it at this install.
        if traces_url:
            endpoint_lines = (
                "# This Future AGI install's API and trace collector.\n"
                f"FI_BASE_URL={_format_dotenv_value(urls['api_url'])}\n"
                f"FI_TRACES_URL={_format_dotenv_value(traces_url)}\n"
            )
        else:
            endpoint_lines = (
                "# This Future AGI install's API URL.\n"
                f"FI_BASE_URL={_format_dotenv_value(urls['api_url'])}\n"
            )
    else:
        endpoint_lines = (
            "# For EU or self-hosted deployments, set FI_BASE_URL to your collector URL.\n"
            "# FI_BASE_URL=https://api.futureagi.com\n"
        )
    return (
        "# Future AGI tracing configuration (traceAI)\n"
        "# Copy these variables into your local .env or deployment secrets.\n"
        "# Never commit real API keys to git.\n"
        "\n"
        "FI_API_KEY=your-future-agi-api-key\n"
        "FI_SECRET_KEY=your-future-agi-secret-key\n"
        f"FI_PROJECT_NAME={_format_dotenv_value(project_name)}\n"
        f"{endpoint_lines}"
    )


def _pr_title(project_name: str) -> str:
    clean = _clean_single_line(project_name)[:40]
    if clean:
        return f"chore(tracing): enable Future AGI traceAI for {clean}"
    return "chore(tracing): enable Future AGI traceAI auto-tracing"


def _run_instructions_markdown(
    *,
    language: TracingLanguage,
    project_name: str,
    entry: str,
    node_pm: str,
    python_pm: str,
    python_sdks: list[str],
    manifest_edited: str | None,
) -> str:
    quoted_project = shlex.quote(_clean_single_line(project_name))
    urls = sdk_urls()
    if urls:
        traces_url = urls.get("traces_url") or ""
        endpoint_exports = f"export FI_BASE_URL={shlex.quote(urls['api_url'])}\n"
        if traces_url:
            endpoint_exports += f"export FI_TRACES_URL={shlex.quote(traces_url)}\n"
    else:
        endpoint_exports = ""
    env_block = (
        "```sh\n"
        'export FI_API_KEY="your-future-agi-api-key"\n'
        'export FI_SECRET_KEY="your-future-agi-secret-key"\n'
        f"export FI_PROJECT_NAME={quoted_project}\n"
        f"{endpoint_exports}"
        "```"
    )

    if language == "python":
        entry_cmd = shlex.quote(entry) if entry else "app.py"
        if manifest_edited:
            install_cmd = (
                "pip install -r requirements.txt\nfi-instrument bootstrap --install"
            )
        elif python_pm == "uv":
            install_cmd = (
                f"uv add {_TRACEAI_PYTHON_REQ_ARG}\n"
                "uv run fi-instrument bootstrap --install"
            )
        elif python_pm == "poetry":
            install_cmd = (
                f"poetry add {_TRACEAI_PYTHON_REQ_ARG}\n"
                "poetry run fi-instrument bootstrap --install"
            )
        else:
            extra = f" {' '.join(python_sdks)}" if python_sdks else ""
            install_cmd = (
                f"pip install -U {_TRACEAI_PYTHON_REQ_ARG}{extra}\n"
                "fi-instrument bootstrap --install"
            )
        return (
            "### 1. Install traceAI\n\n"
            f"```sh\n{install_cmd}\n```\n\n"
            "### 2. Set your Future AGI credentials\n\n"
            f"{env_block}\n\n"
            "### 3. Start your agent with zero-code tracing\n\n"
            "```sh\n"
            f"fi-instrument python {entry_cmd}\n"
            "```\n\n"
            "Anything after `fi-instrument` runs as given (for example,"
            " `fi-instrument uvicorn main:app`), or set `FI_AUTO_INSTRUMENT=true`"
            " to keep your existing start command."
        )

    if language == "node":
        install_cmd = (
            f"{node_pm} install"
            if manifest_edited
            else (
                f"pnpm add {_TRACEAI_NODE_PKG}"
                if node_pm == "pnpm"
                else f"yarn add {_TRACEAI_NODE_PKG}"
                if node_pm == "yarn"
                else f"npm install {_TRACEAI_NODE_PKG}"
            )
        )
        start_cmd = f"{node_pm} start"
        direct_target = shlex.quote(entry) if entry else "app.mjs"
        entry_note = f" Or preload directly: {_md_code(f'node --import {_TRACEAI_NODE_PKG}/register {direct_target}')}."
        return (
            "### 1. Install dependencies\n\n"
            f"```sh\n{install_cmd}\n"
            "npx --no-install traceai-auto bootstrap\n"
            "```\n\n"
            "### 2. Set your Future AGI credentials\n\n"
            f"{env_block}\n\n"
            "### 3. Start your agent with zero-code tracing\n\n"
            "```sh\n"
            f'NODE_OPTIONS="--require {_TRACEAI_NODE_PKG}/register" {start_cmd}\n'
            "```\n\n"
            "Requires Node.js 20.6+." + entry_note
        )

    if language == "go":
        return (
            "### 1. Add the traceAI Go auto-tracing module\n\n"
            f"```sh\ngo get {_TRACEAI_GO_MODULE}@{_TRACEAI_GO_VERSION}\n```\n\n"
            "### 2. Add one blank import in your `main` package\n\n"
            "```go\n"
            f'import _ "{_TRACEAI_GO_MODULE}"\n'
            "```\n\n"
            "For short-lived CLI binaries, use the named import and call"
            " `auto.Shutdown(ctx)` before `main` exits.\n\n"
            "### 3. Set your Future AGI credentials and rebuild\n\n"
            f"{env_block}"
        )

    if language == "java":
        jar = f"traceai-javaagent-{_TRACEAI_JAVA_VERSION}.jar"
        url = (
            "https://repo1.maven.org/maven2/com/futureagi/traceai-javaagent/"
            f"{_TRACEAI_JAVA_VERSION}/{jar}"
        )
        return (
            "### 1. Download the traceAI Java agent jar (Java 17+)\n\n"
            f'```sh\ncurl -fLO "{url}"\n```\n\n'
            "### 2. Set your Future AGI credentials\n\n"
            f"{env_block}\n\n"
            "### 3. Start your JVM with `-javaagent`\n\n"
            f"```sh\njava -javaagent:{jar} -jar app.jar\n```"
        )

    if language == "dotnet":
        return (
            "### 1. Clone traceAI and publish the .NET startup hook (.NET 8 / 10)\n\n"
            "`TraceAI.AutoInstrumentation` is built from the"
            f" [traceAI repository]({_TRACEAI_REPO_URL}/blob/main/docs/auto-tracing/dotnet.md)"
            " until the NuGet package is published:\n\n"
            "```sh\n"
            f"git clone --depth 1 {_TRACEAI_REPO_URL}.git /tmp/traceAI\n"
            "dotnet publish /tmp/traceAI/csharp/src/TraceAI.AutoInstrumentation/"
            "TraceAI.AutoInstrumentation.csproj -c Release -o traceai-auto\n"
            "```\n\n"
            "### 2. Set your Future AGI credentials\n\n"
            f"{env_block}\n\n"
            "### 3. Start your app with `DOTNET_STARTUP_HOOKS`\n\n"
            "```sh\n"
            'DOTNET_STARTUP_HOOKS="$PWD/traceai-auto/TraceAI.AutoInstrumentation.dll"'
            " dotnet YourAgent.dll\n"
            "```\n\n"
            "Set `DOTNET_STARTUP_HOOKS` on the application command only; do not"
            " export it globally in your shell."
        )

    if language == "ruby":
        return (
            "### 1. Clone traceAI and add `traceai-auto` to your Gemfile (Ruby 3.2+)\n\n"
            "`traceai-auto` runs from a checkout of the"
            f" [traceAI repository]({_TRACEAI_REPO_URL}/blob/main/docs/auto-tracing/ruby.md)"
            " until published to RubyGems:\n\n"
            "```sh\n"
            f"git clone --depth 1 {_TRACEAI_REPO_URL}.git /path/to/traceAI\n"
            "```\n\n"
            "Then add it to your `Gemfile` with `require: false`:\n\n"
            "```ruby\n"
            "gem 'traceai-auto', path: '/path/to/traceAI/ruby', require: false\n"
            "```\n\n"
            "### 2. Set your Future AGI credentials\n\n"
            f"{env_block}\n\n"
            "### 3. Start your app with `RUBYOPT`\n\n"
            "```sh\n"
            'RUBYOPT="${RUBYOPT:+$RUBYOPT }-rtraceai/auto" bundle exec ruby app.rb\n'
            "```"
        )

    return (
        "This repository uses a custom or multi-language layout, so no package"
        " manifest was modified automatically.\n\n"
        "### 1. Set your Future AGI credentials\n\n"
        f"{env_block}\n\n"
        "### 2. Enable zero-code tracing for your runtime\n\n"
        f"- **Python (3.10+):** `pip install -U {_TRACEAI_PYTHON_REQ_ARG}` then"
        " `fi-instrument python app.py`\n"
        f"- **Node.js (20.6+):** `npm install {_TRACEAI_NODE_PKG}` then"
        f' `NODE_OPTIONS="--require {_TRACEAI_NODE_PKG}/register" npm start`\n'
        f"- **Go (1.26+):** `go get {_TRACEAI_GO_MODULE}@{_TRACEAI_GO_VERSION}`"
        f' and `import _ "{_TRACEAI_GO_MODULE}"`\n'
        f"- **Java (17+):** `java -javaagent:traceai-javaagent-{_TRACEAI_JAVA_VERSION}.jar"
        " -jar app.jar`\n"
    )


def _setup_guide_content(
    *,
    language: TracingLanguage,
    project_name: str,
    agent_name: str,
    entry: str,
    node_pm: str,
    python_pm: str,
    python_sdks: list[str],
) -> str:
    instructions = _run_instructions_markdown(
        language=language,
        project_name=project_name,
        entry=entry,
        node_pm=node_pm,
        python_pm=python_pm,
        python_sdks=python_sdks,
        manifest_edited=None,
    )
    return (
        f"# Future AGI Tracing Setup ({_md_escape(project_name)})\n\n"
        f"This guide enables zero-code `traceAI` tracing for"
        f" **{_md_escape(agent_name)}**, routing production spans to the Future AGI"
        f" tracing project **{_md_escape(project_name)}**.\n\n"
        f"See `{_ENV_EXAMPLE_NAME}` for the required environment variables."
        " Never commit real API keys to git.\n\n"
        f"{instructions}\n"
    )


def _pr_body(
    *,
    language: TracingLanguage,
    project_name: str,
    agent_name: str,
    entry: str,
    files: list[str],
    manifest_edited: str | None,
    node_pm: str,
    python_pm: str,
    python_sdks: list[str],
    notes: list[str],
) -> str:
    file_bullets = "\n".join(f"- {_md_code(path)}" for path in files)
    notes_block = ("\n\n" + "\n".join(f"- {note}" for note in notes)) if notes else ""
    instructions = _run_instructions_markdown(
        language=language,
        project_name=project_name,
        entry=entry,
        node_pm=node_pm,
        python_pm=python_pm,
        python_sdks=python_sdks,
        manifest_edited=manifest_edited,
    )
    return (
        f"## Enable Future AGI tracing for {_md_escape(agent_name)}\n\n"
        "This draft pull request prepares `traceAI` zero-code auto-tracing so"
        f" production traces land in **{_md_escape(project_name)}**.\n\n"
        f"### Files changed\n\n{file_bullets}{notes_block}\n\n"
        "No secrets were committed. Add your real `FI_API_KEY` and `FI_SECRET_KEY`"
        " from Future AGI Settings to your local `.env` or deployment secret"
        " manager before running.\n\n"
        f"{instructions}\n\n"
        "---\n"
        "Opened as a draft pull request by Future AGI."
    )


def _json_dict(response: requests.Response, *, action: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise HostedHarnessError(
            "tracing_pr_github_error",
            f"GitHub returned invalid JSON during {action}.",
            status_code=502,
            retryable=True,
        ) from exc
    if not isinstance(data, dict):
        raise HostedHarnessError(
            "tracing_pr_github_error",
            f"GitHub returned an unexpected payload during {action}.",
            status_code=502,
        )
    return data


def _json_list(response: requests.Response, *, action: str) -> list[dict[str, Any]]:
    try:
        data = response.json()
    except ValueError as exc:
        raise HostedHarnessError(
            "tracing_pr_github_error",
            f"GitHub returned invalid JSON during {action}.",
            status_code=502,
            retryable=True,
        ) from exc
    if not isinstance(data, list):
        raise HostedHarnessError(
            "tracing_pr_github_error",
            f"GitHub returned an unexpected list payload during {action}.",
            status_code=502,
        )
    return [item for item in data if isinstance(item, dict)]


def _github_error_message(raw_text: str) -> str:
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return raw_text[:300] or "validation failed"
    if isinstance(parsed, dict):
        message = str(parsed.get("message") or "").strip()
        if message:
            return message[:300]
    return raw_text[:300] or "validation failed"
