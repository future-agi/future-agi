from __future__ import annotations

import base64
import hashlib
import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import requests
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.services import agent_tracing_pr
from simulate.services.agent_tracing_pr import (
    _MAX_MANIFEST_BYTES,
    _add_node_dependency,
    _add_python_requirement,
    _branch_name,
    _entry_language,
    _env_example_content,
    _format_dotenv_value,
    _run_instructions_markdown,
    resolve_agent_for_tracing_pr,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _reply(
    status_code: int,
    payload: Any = None,
    *,
    headers: dict[str, str] | None = None,
    text: str | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    if text is not None:
        response._content = text.encode("utf-8")
    elif payload is not None:
        response._content = json.dumps(payload).encode("utf-8")
        response.headers.setdefault("Content-Type", "application/json")
    else:
        response._content = b""
    return response


class _FakeGitHubRepo:
    """In-memory GitHub REST + Git Data API double for a single repository."""

    def __init__(
        self,
        repository: str = "acme/support-agent",
        *,
        default_branch: str = "main",
        files: dict[str, bytes] | None = None,
        file_modes: dict[str, str] | None = None,
        oversized_files: dict[str, int] | None = None,
        extra_root_entries: list[dict[str, Any]] | None = None,
        truncated_tree: bool = False,
        archived: bool = False,
        drafts_supported: bool = True,
    ) -> None:
        self.repository = repository
        self.default_branch = default_branch
        self.archived = archived
        self.drafts_supported = drafts_supported
        self.truncated_tree = truncated_tree
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.write_calls: list[tuple[str, str]] = []
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, list[dict[str, Any]]] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict[str, Any]] = []
        self.pr_files_by_number: dict[int, list[str]] = {}
        self.overrides: list[tuple[str, str, requests.Response | Exception]] = []

        root_entries = self._build_initial_trees(
            files or {}, file_modes or {}, oversized_files or {}
        )
        if extra_root_entries:
            root_entries.extend(extra_root_entries)
        self.base_tree_sha = self._store_tree(root_entries)
        self.base_commit_sha = self._sha("commit:base")
        self.commits[self.base_commit_sha] = {
            "sha": self.base_commit_sha,
            "tree": {"sha": self.base_tree_sha},
            "parents": [],
        }
        self.refs[default_branch] = self.base_commit_sha

    @staticmethod
    def _sha(seed: str) -> str:
        return hashlib.sha1(seed.encode("utf-8")).hexdigest()

    def _store_blob(self, content: bytes) -> str:
        sha = hashlib.sha1(content).hexdigest()
        self.blobs[sha] = content
        return sha

    def _store_tree(self, entries: list[dict[str, Any]]) -> str:
        sha = self._sha("tree:" + json.dumps(entries, sort_keys=True))
        self.trees[sha] = entries
        return sha

    def _build_initial_trees(
        self,
        files: dict[str, bytes],
        file_modes: dict[str, str],
        oversized_files: dict[str, int],
    ) -> list[dict[str, Any]]:
        nested: dict[str, Any] = {}
        for path, content in files.items():
            parts = path.split("/")
            cursor = nested
            for part in parts[:-1]:
                cursor = cursor.setdefault(part, {})
            cursor[parts[-1]] = (
                "blob",
                content,
                len(content),
                file_modes.get(path, "100644"),
            )
        for path, fake_size in oversized_files.items():
            parts = path.split("/")
            cursor = nested
            for part in parts[:-1]:
                cursor = cursor.setdefault(part, {})
            cursor[parts[-1]] = ("oversized", b"x", fake_size, "100644")

        def materialize(node: dict[str, Any]) -> list[dict[str, Any]]:
            entries: list[dict[str, Any]] = []
            for name, value in sorted(node.items()):
                if isinstance(value, dict):
                    child_sha = self._store_tree(materialize(value))
                    entries.append(
                        {
                            "path": name,
                            "type": "tree",
                            "mode": "040000",
                            "sha": child_sha,
                            "size": 0,
                        }
                    )
                else:
                    _kind, content, size, mode = value
                    sha = self._store_blob(content)
                    entries.append(
                        {
                            "path": name,
                            "type": "blob",
                            "mode": mode,
                            "sha": sha,
                            "size": size,
                        }
                    )
            return entries

        return materialize(nested)

    def add_open_pr(
        self, branch: str, *, number: int = 17, files: list[str] | None = None
    ) -> dict[str, Any]:
        owner = self.repository.split("/", 1)[0]
        pr = {
            "number": number,
            "html_url": f"https://github.com/{self.repository}/pull/{number}",
            "state": "open",
            "draft": True,
            "head": {"ref": branch, "label": f"{owner}:{branch}"},
            "base": {"ref": self.default_branch},
            "title": "chore(tracing): enable Future AGI traceAI",
            "body": "existing",
        }
        self.pulls.append(pr)
        self.pr_files_by_number[number] = list(
            files or [".env.futureagi.example", "requirements.txt"]
        )
        return pr

    def fail_on(
        self, method: str, path_fragment: str, outcome: requests.Response | Exception
    ) -> None:
        self.overrides.append((method.upper(), path_fragment, outcome))

    def committed_files_for_branch(self, branch: str) -> dict[str, bytes]:
        commit_sha = self.refs[branch]
        tree_sha = self.commits[commit_sha]["tree"]["sha"]
        return {
            entry["path"]: self.blobs[entry["sha"]]
            for entry in self.trees[tree_sha]
            if entry["type"] == "blob" and entry["sha"] in self.blobs
        }

    def committed_modes_for_branch(self, branch: str) -> dict[str, str]:
        commit_sha = self.refs[branch]
        tree_sha = self.commits[commit_sha]["tree"]["sha"]
        return {entry["path"]: entry["mode"] for entry in self.trees[tree_sha]}

    def __call__(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        verb = method.upper()
        prefix = f"https://api.github.com/repos/{self.repository}"
        assert url.startswith(prefix), f"unexpected GitHub URL: {url}"
        assert kwargs.get("allow_redirects") is False
        path = url[len(prefix) :]
        self.calls.append((verb, path, kwargs))
        if verb != "GET":
            self.write_calls.append((verb, path))

        for idx, (m, frag, outcome) in enumerate(self.overrides):
            if m == verb and frag in path:
                self.overrides.pop(idx)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        if verb == "GET" and path == "":
            return _reply(
                200,
                {
                    "full_name": self.repository,
                    "default_branch": self.default_branch,
                    "archived": self.archived,
                },
            )
        if verb == "GET" and path.startswith("/git/ref/heads/"):
            branch = path[len("/git/ref/heads/") :]
            if branch not in self.refs:
                return _reply(404, {"message": "Not Found"})
            return _reply(200, {"object": {"sha": self.refs[branch]}})
        if verb == "GET" and path.startswith("/git/commits/"):
            sha = path[len("/git/commits/") :]
            if sha not in self.commits:
                return _reply(404, {"message": "Not Found"})
            return _reply(200, self.commits[sha])
        if verb == "GET" and path.startswith("/git/trees/"):
            sha = path[len("/git/trees/") :]
            if sha not in self.trees:
                return _reply(404, {"message": "Not Found"})
            return _reply(
                200,
                {
                    "sha": sha,
                    "tree": self.trees[sha],
                    "truncated": self.truncated_tree,
                },
            )
        if verb == "GET" and path.startswith("/git/blobs/"):
            sha = path[len("/git/blobs/") :]
            if sha not in self.blobs:
                return _reply(404, {"message": "Not Found"})
            encoded = base64.b64encode(self.blobs[sha]).decode("ascii")
            return _reply(
                200,
                {"sha": sha, "encoding": "base64", "content": encoded},
            )
        if verb == "POST" and path == "/git/blobs":
            body = kwargs["json"]
            content = base64.b64decode(body["content"])
            sha = self._store_blob(content)
            return _reply(201, {"sha": sha})
        if verb == "POST" and path == "/git/trees":
            body = kwargs["json"]
            entries = list(body["tree"])
            sha = self._store_tree(entries)
            return _reply(201, {"sha": sha})
        if verb == "POST" and path == "/git/commits":
            body = kwargs["json"]
            sha = self._sha(
                f"commit:{body['tree']}:{body['parents']}:{body['message']}"
            )
            self.commits[sha] = {
                "sha": sha,
                "tree": {"sha": body["tree"]},
                "parents": [{"sha": p} for p in body["parents"]],
                "message": body["message"],
            }
            return _reply(201, {"sha": sha, "verification": {"verified": True}})
        if verb == "POST" and path == "/git/refs":
            body = kwargs["json"]
            ref = body["ref"]
            assert ref.startswith("refs/heads/")
            branch = ref[len("refs/heads/") :]
            if branch in self.refs:
                return _reply(422, {"message": "Reference already exists"})
            self.refs[branch] = body["sha"]
            return _reply(201, {"ref": ref, "object": {"sha": body["sha"]}})
        if verb == "GET" and path == "/pulls":
            params = kwargs.get("params") or {}
            head = params.get("head")
            state = params.get("state", "open")
            matched = [
                pr
                for pr in self.pulls
                if (state == "all" or pr["state"] == state)
                and (head is None or pr["head"]["label"] == head)
            ]
            return _reply(200, matched)
        if verb == "GET" and path.startswith("/pulls/") and path.endswith("/files"):
            number = int(path.split("/")[2])
            return _reply(
                200,
                [
                    {"filename": name}
                    for name in self.pr_files_by_number.get(number, [])
                ],
            )
        if verb == "POST" and path == "/pulls":
            body = kwargs["json"]
            if body.get("draft") and not self.drafts_supported:
                return _reply(
                    422,
                    {"message": "Draft pull requests are not supported in this repo"},
                )
            owner = self.repository.split("/", 1)[0]
            existing = next(
                (
                    pr
                    for pr in self.pulls
                    if pr["state"] == "open"
                    and pr["head"]["label"] == f"{owner}:{body['head']}"
                ),
                None,
            )
            if existing is not None:
                return _reply(
                    422,
                    {"message": "A pull request already exists for this branch"},
                )
            number = len(self.pulls) + 1
            pr = {
                "number": number,
                "html_url": f"https://github.com/{self.repository}/pull/{number}",
                "state": "open",
                "draft": bool(body.get("draft")),
                "head": {"ref": body["head"], "label": f"{owner}:{body['head']}"},
                "base": {"ref": body["base"]},
                "title": body["title"],
                "body": body["body"],
            }
            self.pulls.append(pr)
            commit_sha = self.refs[body["head"]]
            tree_sha = self.commits[commit_sha]["tree"]["sha"]
            self.pr_files_by_number[number] = sorted(
                e["path"] for e in self.trees[tree_sha]
            )
            return _reply(201, pr)

        raise AssertionError(f"Unhandled fake GitHub call: {verb} {path}")


def _create_project(
    organization, workspace, user, *, name: str = "Support Bot", deleted: bool = False
) -> Project:
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        user=user,
        deleted=deleted,
    )


def _connect_github_installation(
    organization,
    workspace,
    user,
    *,
    installation_id: str = "42",
    status: str = ConnectionStatus.ACTIVE,
) -> IntegrationConnection:
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url="https://github.com",
        encrypted_credentials=CredentialManager.encrypt(
            {"installation_id": installation_id}
        ),
        external_project_name=installation_id,
        status=status,
        backfill_completed=True,
    )


def _create_code_agent(
    organization,
    workspace,
    *,
    name: str = "Support Agent",
    production_project: Project | None = None,
    source_kind: str = HarnessAgentVersionRuntime.SourceKind.GITHUB,
    repository: str = "acme/support-agent",
    subfolder: str = "",
    installation_id: str | None = "42",
    entry: str = "",
    version_status: str = AgentVersion.StatusChoices.ACTIVE,
) -> AgentDefinition:
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Code agent",
        organization=organization,
        workspace=workspace,
        production_project=production_project,
    )
    version = agent.create_version(
        description="v1",
        commit_message="initial",
        status=version_status,
    )
    source: dict[str, Any] = {}
    payload: dict[str, Any] = {}
    if source_kind == HarnessAgentVersionRuntime.SourceKind.GITHUB:
        source = {"repository": repository, "ref": "refs/heads/main"}
        if subfolder:
            source["subfolder"] = subfolder
        access: dict[str, Any] = {
            "visibility": "private" if installation_id else "public"
        }
        if installation_id:
            access["installation_id"] = installation_id
        payload["source_access"] = access
    elif source_kind == HarnessAgentVersionRuntime.SourceKind.ARCHIVE:
        source = {"archive_artifact_id": str(uuid.uuid4())}
    if entry:
        payload["entry"] = entry
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        source_kind=source_kind,
        source=source,
        agent_payload=payload,
    )
    return agent


def _post_tracing_pr(
    client: APIClient,
    agent_id: uuid.UUID,
    repo: _FakeGitHubRepo | None = None,
    *,
    token: str = "ghs_test_secret_token_do_not_leak",
    headers: dict[str, str] | None = None,
):
    url = f"/simulate/agent-definitions/{agent_id}/tracing-pr/"
    if repo is None:
        return client.post(url, {}, format="json", **(headers or {}))
    with (
        patch.object(
            agent_tracing_pr.GitHubAppTokenProvider,
            "from_settings",
            return_value=SimpleNamespace(credential=lambda _inst: nullcontext(token)),
        ),
        patch.object(agent_tracing_pr.requests, "request", side_effect=repo),
    ):
        return client.post(url, {}, format="json", **(headers or {}))


class TestPureHelpers:
    def test_branch_name_is_deterministic_and_git_safe(self):
        assert (
            _branch_name("Invoice Copies #2!", "12345678-0000-0000-0000-000000000000")
            == "futureagi/enable-tracing-invoice-copies-2-12345678"
        )
        assert (
            _branch_name("!!!", "abcdef12-0000-0000-0000-000000000000")
            == "futureagi/enable-tracing-project-abcdef12"
        )

    def test_branch_name_differs_for_colliding_project_names_and_subfolders(self):
        id1 = "11111111-0000-0000-0000-000000000000"
        id2 = "22222222-0000-0000-0000-000000000000"
        assert _branch_name("Support Bot", id1) != _branch_name("support-bot", id2)
        long_a = "a" * 59 + "x"
        long_b = "a" * 59 + "y"
        assert _branch_name(long_a, id1) != _branch_name(long_b, id2)
        in_a = _branch_name("Support Bot", id1, "svc/a")
        assert in_a != _branch_name("Support Bot", id1, "svc/b")
        assert in_a.startswith("futureagi/enable-tracing-support-bot-11111111-")

    def test_dotenv_formatting_escapes_special_characters_and_newlines(self, settings):
        settings.CLOUD_DEPLOYMENT = "US"
        assert _format_dotenv_value("invoice-copies") == "invoice-copies"
        assert _format_dotenv_value("Customer Support #1") == '"Customer Support #1"'
        formatted = _format_dotenv_value('bot\nEVIL="1"$HOME`id`')
        assert "\n" not in formatted
        assert formatted == '"bot EVIL=\\"1\\"\\$HOME\\`id\\`"'
        env_file = _env_example_content("bot\nEVIL=1")
        assignments = [
            line
            for line in env_file.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert assignments == [
            "FI_API_KEY=your-future-agi-api-key",
            "FI_SECRET_KEY=your-future-agi-secret-key",
            'FI_PROJECT_NAME="bot EVIL=1"',
        ]

    def test_self_hosted_env_example_points_traceai_at_the_install(self, settings):
        """traceAI defaults to Future AGI Cloud: off it, the env file names this
        install's API and collector instead of a commented cloud default."""
        settings.CLOUD_DEPLOYMENT = ""
        settings.FI_API_PUBLIC_URL = "http://localhost:8001/"
        settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4319"

        env_file = _env_example_content("bot")

        assignments = [
            line
            for line in env_file.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert assignments[-2:] == [
            "FI_BASE_URL=http://localhost:8001",
            "FI_TRACES_URL=http://localhost:4319",
        ]
        assert "api.futureagi.com" not in env_file

    def test_dev_cloud_env_and_instructions_omit_blank_traces_url(self, settings):
        settings.CLOUD_DEPLOYMENT = "DEV"
        settings.FI_API_PUBLIC_URL = "https://dev.api.futureagi.com"
        settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

        env_file = _env_example_content("bot")
        instructions = _run_instructions_markdown(
            language="python",
            project_name="bot",
            entry="agent.py",
            node_pm="npm",
            python_pm="pip",
            python_sdks=["traceai-anthropic"],
            manifest_edited=None,
        )

        assert "FI_BASE_URL=https://dev.api.futureagi.com" in env_file
        assert "FI_TRACES_URL" not in env_file
        assert "export FI_BASE_URL=https://dev.api.futureagi.com" in instructions
        assert "FI_TRACES_URL" not in instructions
        assert "fi-instrument python agent.py" in instructions

    def test_entry_language_handles_module_colon_callable(self):
        assert _entry_language("src/main.py:app") == "python"
        assert _entry_language("src/server.ts:handler") == "node"

    def test_add_python_requirement_skips_hashed_continuation_or_duplicate_files(self):
        assert (
            _add_python_requirement("openai==1.50.0\n")
            == "openai==1.50.0\nfi-instrumentation-otel>=1.5.0\n"
        )
        assert _add_python_requirement("fi-instrumentation-otel>=1.5\n") is None
        assert _add_python_requirement("fi_instrumentation_otel\n") is None
        hashed = "openai==1.50.0 \\\n    --hash=sha256:abc123\n"
        assert _add_python_requirement(hashed) is None
        assert _add_python_requirement("openai==1.50.0 \\\n") is None

    def test_add_node_dependency_preserves_indent_and_guards_malformed_or_workspaces(
        self,
    ):
        raw = '{\n    "name": "bot",\n    "dependencies": {\n        "openai": "^4.0.0"\n    }\n}\n'
        updated, present = _add_node_dependency(raw)
        assert present is False
        assert updated is not None
        parsed = json.loads(updated)
        assert parsed["dependencies"]["@traceai/auto"] == "^0.4.1"
        assert '    "dependencies"' in updated

        already = '{"dependencies": {"@traceai/auto": "^0.4.1"}}\n'
        assert _add_node_dependency(already) == (None, True)

        assert _add_node_dependency("{not valid json") == (None, False)
        monorepo = '{"private": true, "workspaces": ["packages/*"]}\n'
        assert _add_node_dependency(monorepo) == (None, False)


class TestAgentTracingPullRequestHappyPaths:
    def test_python_requirements_repo_opens_draft_pr_with_env_and_dep(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="Invoice Copies")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            name="Invoice Bot",
            production_project=project,
            entry="agent.py",
        )
        repo = _FakeGitHubRepo(
            files={
                "requirements.txt": b"openai==1.50.0\nfastapi==0.115.0\n",
                "agent.py": b"print('hi')\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data == {
            "pr_url": "https://github.com/acme/support-agent/pull/1",
            "pr_number": 1,
            "branch": _branch_name(project.name, str(project.id)),
            "created": True,
            "language": "python",
            "files_changed": [".env.futureagi.example", "requirements.txt"],
        }
        assert len(repo.pulls) == 1
        pr = repo.pulls[0]
        assert pr["draft"] is True
        assert pr["base"]["ref"] == "main"
        assert "fi-instrument python agent.py" in pr["body"]
        assert "fi-instrument bootstrap --install" in pr["body"]
        assert "Invoice Copies" in pr["body"]

        committed = repo.committed_files_for_branch(data["branch"])
        env_text = committed[".env.futureagi.example"].decode("utf-8")
        assert 'FI_PROJECT_NAME="Invoice Copies"' in env_text
        assert "FI_API_KEY=your-future-agi-api-key" in env_text
        assert "FI_SECRET_KEY=your-future-agi-secret-key" in env_text
        assert "ghs_test_secret_token_do_not_leak" not in env_text
        assert "ghs_test_secret_token_do_not_leak" not in pr["body"]

        req_text = committed["requirements.txt"].decode("utf-8")
        assert req_text == (
            "openai==1.50.0\nfastapi==0.115.0\nfi-instrumentation-otel>=1.5.0\n"
        )

    def test_python_pyproject_only_repo_never_mutates_toml_and_adds_setup_guide(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="billing-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "pyproject.toml": b'[project]\nname = "billing"\ndependencies = ["openai"]\n',
                "uv.lock": b"version = 1\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "python"
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert "pyproject.toml" not in committed
        guide = committed["TRACING_SETUP.md"].decode("utf-8")
        assert 'uv add "fi-instrumentation-otel>=1.5.0"' in guide
        assert "fi-instrument python app.py" in guide

    def test_python_pyproject_listing_an_old_sdk_gets_the_minimum_version(
        self, auth_client, organization, workspace, user
    ):
        """An SDK older than 1.5.0 ignores FI_TRACES_URL and sends spans to the
        API, where they are dropped: the pull request names the minimum and its
        install command raises an existing pin to it."""
        project = _create_project(organization, workspace, user, name="ledger-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "pyproject.toml": (
                    b'[project]\nname = "ledger"\n'
                    b'dependencies = ["openai", "fi-instrumentation-otel==1.2.0"]\n'
                ),
                "uv.lock": b"version = 1\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["files_changed"] == [".env.futureagi.example"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert "pyproject.toml" not in committed
        body = repo.pulls[0]["body"]
        assert "already listed in `pyproject.toml`" in body
        assert "version 1.5.0 or later" in body
        assert 'uv add "fi-instrumentation-otel>=1.5.0"' in body

    def test_node_package_json_without_lockfile_adds_traceai_auto_dependency(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="node-concierge")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=project, entry="src/index.mjs"
        )
        repo = _FakeGitHubRepo(
            files={
                "package.json": json.dumps(
                    {
                        "name": "concierge",
                        "scripts": {"start": "node src/index.mjs"},
                        "dependencies": {"openai": "^4.0.0"},
                    },
                    indent=2,
                ).encode("utf-8")
                + b"\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "node"
        assert data["created"] is True
        assert data["files_changed"] == [".env.futureagi.example", "package.json"]

        committed = repo.committed_files_for_branch(data["branch"])
        pkg = json.loads(committed["package.json"].decode("utf-8"))
        assert pkg["dependencies"]["openai"] == "^4.0.0"
        assert pkg["dependencies"]["@traceai/auto"] == "^0.4.1"
        pr_body = repo.pulls[0]["body"]
        assert 'NODE_OPTIONS="--require @traceai/auto/register" npm start' in pr_body
        assert "npm install" in pr_body

    def test_node_repo_with_lockfile_skips_package_json_mutation_to_preserve_frozen_ci(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="node-locked")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=project, entry="src/index.mjs"
        )
        repo = _FakeGitHubRepo(
            files={
                "package.json": b'{"name": "locked", "dependencies": {"openai": "^4.0.0"}}\n',
                "yarn.lock": b"# yarn lockfile v1\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "node"
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert "package.json" not in committed
        guide = committed["TRACING_SETUP.md"].decode("utf-8")
        assert "yarn add @traceai/auto" in guide
        assert 'NODE_OPTIONS="--require @traceai/auto/register" yarn start' in guide

    def test_go_repo_adds_env_and_setup_guide_without_touching_go_mod(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="go-router")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={"go.mod": b"module example.com/router\n\ngo 1.26\n"}
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "go"
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        guide = repo.committed_files_for_branch(data["branch"])[
            "TRACING_SETUP.md"
        ].decode("utf-8")
        assert "go get github.com/future-agi/traceAI/go/auto@v0.2.0" in guide
        assert 'import _ "github.com/future-agi/traceAI/go/auto"' in guide

    def test_ambiguous_multi_language_repo_falls_back_safely_to_setup_guide(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="polyglot-agent")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "requirements.txt": b"openai==1.50.0\n",
                "package.json": b'{"name": "ui", "dependencies": {}}\n',
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "unknown"
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert "requirements.txt" not in committed
        assert "package.json" not in committed

    def test_oversized_manifest_is_not_downloaded_or_mutated(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="big-manifest")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            oversized_files={"package.json": _MAX_MANIFEST_BYTES + 1024}
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "node"
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        assert not any(m == "GET" and "/git/blobs/" in p for m, p, _ in repo.calls)

    def test_public_github_agent_uses_workspace_github_app_installation(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="public-agent")
        _connect_github_installation(
            organization, workspace, user, installation_id="77"
        )
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            installation_id=None,
        )
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        assert response.json()["created"] is True

    def test_freshly_connected_draft_version_code_agent_opens_draft_pr(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="fresh-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            version_status=AgentVersion.StatusChoices.DRAFT,
        )
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        assert response.json()["created"] is True

    def test_repo_without_draft_pr_support_falls_back_to_regular_pr(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="free-private")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={"requirements.txt": b"openai\n"}, drafts_supported=False
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        assert repo.pulls[0]["draft"] is False

    @pytest.mark.parametrize(
        ("manifest", "expected_lang", "expected_snippets"),
        [
            (
                "pom.xml",
                "java",
                ("traceai-javaagent-1.4.1.jar",),
            ),
            (
                "Agent.csproj",
                "dotnet",
                (
                    "https://github.com/future-agi/traceAI.git",
                    "DOTNET_STARTUP_HOOKS=",
                ),
            ),
            (
                "Gemfile",
                "ruby",
                (
                    "https://github.com/future-agi/traceAI.git",
                    "RUBYOPT=",
                ),
            ),
            (
                "README.md",
                "unknown",
                ("fi-instrument python app.py",),
            ),
        ],
    )
    def test_java_dotnet_ruby_and_custom_repos_generate_tailored_setup_guide(
        self,
        auth_client,
        organization,
        workspace,
        user,
        manifest,
        expected_lang,
        expected_snippets,
    ):
        project = _create_project(
            organization, workspace, user, name=f"proj-{expected_lang}"
        )
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={manifest: b"# repo file\n"})

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == expected_lang
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        guide = repo.committed_files_for_branch(data["branch"])[
            "TRACING_SETUP.md"
        ].decode("utf-8")
        for snippet in expected_snippets:
            assert snippet in guide

    def test_subfolder_code_agent_inspects_and_writes_under_subfolder(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="mono-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            subfolder="services/bot",
            entry="main.py",
        )
        repo = _FakeGitHubRepo(
            files={
                "package.json": b'{"name": "root-ui"}\n',
                "services/bot/requirements.txt": b"anthropic==0.40.0\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["language"] == "python"
        assert data["files_changed"] == [
            "services/bot/.env.futureagi.example",
            "services/bot/requirements.txt",
        ]

    def test_malicious_entry_is_sanitized_against_markdown_fence_injection(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="safe-entry")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            entry="app.py\n```\n<script>alert(1)</script>",
        )
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        pr_body = repo.pulls[0]["body"]
        assert "<script>" not in pr_body
        assert "fi-instrument python app.py" in pr_body

    def test_symlink_requirements_txt_is_never_read_or_clobbered(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="symlink-safe")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={"requirements.txt": b"../shared/requirements.txt"},
            file_modes={"requirements.txt": "120000"},
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert "requirements.txt" not in committed


class TestAgentTracingPullRequestIdempotencyAndConflicts:
    def test_existing_open_pr_is_returned_idempotently_with_zero_writes(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="Invoice Copies")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        branch = _branch_name(project.name, str(project.id))
        repo.add_open_pr(
            branch, number=42, files=[".env.futureagi.example", "requirements.txt"]
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 200, response.content
        assert response.json() == {
            "pr_url": "https://github.com/acme/support-agent/pull/42",
            "pr_number": 42,
            "branch": branch,
            "created": False,
            "language": "python",
            "files_changed": [".env.futureagi.example", "requirements.txt"],
        }
        assert repo.write_calls == []

    def test_second_request_returns_created_pr_without_duplicating(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="Support Bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})

        first = _post_tracing_pr(auth_client, agent.id, repo)
        assert first.status_code == 201, first.content
        writes_after_first = len(repo.write_calls)

        second = _post_tracing_pr(auth_client, agent.id, repo)
        assert second.status_code == 200, second.content
        assert second.json()["created"] is False
        assert second.json()["pr_url"] == first.json()["pr_url"]
        assert second.json()["pr_number"] == first.json()["pr_number"]
        assert len(repo.write_calls) == writes_after_first

    def test_existing_diverged_branch_without_open_pr_returns_409_never_overwrites(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="Support Bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        branch = _branch_name(project.name, str(project.id))
        other_sha = repo._sha("commit:human")
        repo.commits[other_sha] = {
            "sha": other_sha,
            "tree": {"sha": repo._sha("tree:human")},
            "parents": [{"sha": repo.base_commit_sha}],
        }
        repo.refs[branch] = other_sha

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_branch_exists"
        assert repo.refs[branch] == other_sha

    def test_post_merge_python_retry_returns_409_already_configured_no_redundant_guide(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="support-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "requirements.txt": b"openai==1.50.0\nfi-instrumentation-otel\n",
                ".env.futureagi.example": _env_example_content("support-bot").encode(
                    "utf-8"
                ),
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_already_configured"
        assert repo.write_calls == []

    @pytest.mark.parametrize(
        "pyproject",
        [
            (
                b'[tool.poetry.dependencies]\npython = "^3.11"\n'
                b'fi-instrumentation-otel = "^0.1"\n'
            ),
            (
                b"[tool.poetry.group.tracing.dependencies]\n"
                b'fi_instrumentation_otel = { version = "^0.1" }\n'
            ),
            (
                b'[tool.poetry]\nname = "bot"\n\n[tool.poetry.dependencies]\n'
                b'  "fi-instrumentation-otel" = "^0.1"\n'
            ),
            (
                b'[project]\nname = "bot"\n'
                b'dependencies = ["openai", "fi-instrumentation-otel>=0.1"]\n'
            ),
            (
                b'[tool.poetry.dependencies]\npython = "^3.11"\n'
                b'fi-instrumentation-otel.version = "^0.1"\n'
            ),
            (
                b'[tool.poetry.dependencies]\npython = "^3.11"\n'
                b'fi-instrumentation-otel . extras = ["all"]\n'
            ),
            (
                b'[tool.poetry.dependencies]\npython = "^3.11"\n'
                b'"fi-instrumentation-otel".version = "^0.1"\n'
            ),
            (
                b'[tool.poetry]\nname = "bot"\n'
                b'dependencies.fi-instrumentation-otel = "^0.1"\n'
            ),
            (
                b'[tool.poetry.dependencies]\npython = "^3.11"\n\n'
                b"[tool.poetry.dependencies.fi-instrumentation-otel]\n"
                b'version = "^0.1"\n'
            ),
            (
                b"[tool.poetry.group.tracing.dependencies.fi_instrumentation_otel]\n"
                b'version = "^0.1"\n'
            ),
            (
                b'[tool.poetry.group."my grp".dependencies.fi-instrumentation-otel]\n'
                b'version = "^0.1"\n'
            ),
            (
                b'[tool.poetry.dependencies."fi-instrumentation-otel"]\n'
                b'version = "^0.1"\noptional = false\n'
            ),
            (
                b"[tool.poetry.dev-dependencies.fi-instrumentation-otel]\n"
                b'version = "^0.1"\n'
            ),
        ],
        ids=[
            "bare-key",
            "group-underscore-key",
            "quoted-key",
            "pep621-string",
            "dotted-version-key",
            "dotted-extras-key-spaced",
            "quoted-dotted-key",
            "parent-dotted-key",
            "sub-table",
            "group-sub-table",
            "quoted-group-sub-table",
            "quoted-name-sub-table",
            "dev-dependencies-sub-table",
        ],
    )
    def test_post_merge_poetry_table_retry_returns_409_already_configured(
        self, auth_client, organization, workspace, user, pyproject
    ):
        project = _create_project(organization, workspace, user, name="poetry-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "pyproject.toml": pyproject,
                "poetry.lock": b"# poetry lock\n",
                ".env.futureagi.example": _env_example_content("poetry-bot").encode(
                    "utf-8"
                ),
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_already_configured"
        assert repo.write_calls == []

    def test_poetry_repo_with_similarly_named_key_still_gets_setup_guide(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="poetry-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        pyproject = (
            b"[tool.poetry.dependencies]\n"
            b'fi-instrumentation-otel-extra = "^1.0"\n'
            b'# fi-instrumentation-otel = "^0.1"\n'
        )
        repo = _FakeGitHubRepo(
            files={"pyproject.toml": pyproject, "poetry.lock": b"# poetry lock\n"}
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        guide = committed["TRACING_SETUP.md"].decode("utf-8")
        assert 'poetry add "fi-instrumentation-otel' in guide

    @pytest.mark.parametrize(
        "pyproject",
        [
            (
                b"[tool.poetry.dependencies]\n"
                b'fi-instrumentation-otel-extra.version = "^1.0"\n'
            ),
            (
                b"[tool.poetry.dependencies]\n"
                b'"fi-instrumentation-otel-extra".version = "^1.0"\n'
            ),
            (
                b"[tool.poetry.dependencies.fi-instrumentation-otel-extra]\n"
                b'version = "^1.0"\n'
            ),
            (
                b"[tool.poetry.group.tracing.dependencies.fi-instrumentation-otel-x]\n"
                b'version = "^1.0"\n'
            ),
            (
                b'[project]\nname = "bot"\n'
                b'dependencies = ["fi-instrumentation-otel-extra>=1.0"]\n'
            ),
        ],
        ids=[
            "dotted-key",
            "quoted-dotted-key",
            "sub-table",
            "group-sub-table",
            "pep621-string",
        ],
    )
    def test_poetry_repo_with_similarly_named_package_forms_still_gets_setup_guide(
        self, auth_client, organization, workspace, user, pyproject
    ):
        project = _create_project(organization, workspace, user, name="poetry-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={"pyproject.toml": pyproject, "poetry.lock": b"# poetry lock\n"}
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["files_changed"] == [".env.futureagi.example", "TRACING_SETUP.md"]
        committed = repo.committed_files_for_branch(data["branch"])
        guide = committed["TRACING_SETUP.md"].decode("utf-8")
        assert 'poetry add "fi-instrumentation-otel' in guide

    def test_post_merge_node_retry_returns_409_already_configured_no_redundant_guide(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="node-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "package.json": b'{"dependencies": {"@traceai/auto": "^0.4.1"}}\n',
                ".env.futureagi.example": _env_example_content("node-bot").encode(
                    "utf-8"
                ),
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_already_configured"
        assert repo.write_calls == []

    def test_existing_custom_env_example_is_never_overwritten(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="custom-env")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "requirements.txt": b"openai==1.50.0\n",
                ".env.futureagi.example": b"# team customized\nFI_PROJECT_NAME=custom-env\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 201, response.content
        data = response.json()
        assert data["files_changed"] == ["requirements.txt"]
        committed = repo.committed_files_for_branch(data["branch"])
        assert ".env.futureagi.example" not in committed
        assert (
            "Kept existing `.env.futureagi.example` unchanged." in repo.pulls[0]["body"]
        )

    def test_directory_collision_at_env_example_path_returns_409_never_overwrites(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="dir-clash")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={
                "requirements.txt": b"openai\n",
                ".env.futureagi.example/notes.txt": b"nested\n",
            }
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_path_conflict"
        assert repo.write_calls == []

    def test_truncated_github_tree_returns_422(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="huge-repo")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(
            files={"requirements.txt": b"openai\n"}, truncated_tree=True
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 422, response.content
        assert response.json()["code"] == "tracing_pr_tree_truncated"
        assert repo.write_calls == []

    def test_concurrent_pull_request_race_returns_existing_pr(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="race-bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        branch = _branch_name(project.name, str(project.id))

        orig_call = repo.__call__

        def raced_call(method, url, **kwargs):
            if method.upper() == "POST" and url.endswith("/pulls"):
                repo.add_open_pr(
                    branch,
                    number=99,
                    files=[".env.futureagi.example", "requirements.txt"],
                )
            return orig_call(method, url, **kwargs)

        with (
            patch.object(
                agent_tracing_pr.GitHubAppTokenProvider,
                "from_settings",
                return_value=SimpleNamespace(
                    credential=lambda _inst: nullcontext("tok")
                ),
            ),
            patch.object(agent_tracing_pr.requests, "request", side_effect=raced_call),
        ):
            response = auth_client.post(
                f"/simulate/agent-definitions/{agent.id}/tracing-pr/",
                {},
                format="json",
            )

        assert response.status_code == 200, response.content
        assert response.json()["created"] is False
        assert response.json()["pr_number"] == 99

    def test_colliding_project_name_in_other_subfolder_gets_its_own_pr(
        self, auth_client, organization, workspace, user
    ):
        _connect_github_installation(organization, workspace, user)
        project_a = _create_project(organization, workspace, user, name="Support Bot")
        project_b = _create_project(organization, workspace, user, name="support-bot")
        agent_a = _create_code_agent(
            organization, workspace, production_project=project_a, subfolder="svc/a"
        )
        agent_b = _create_code_agent(
            organization, workspace, production_project=project_b, subfolder="svc/b"
        )
        repo = _FakeGitHubRepo(
            files={
                "svc/a/requirements.txt": b"openai\n",
                "svc/b/requirements.txt": b"openai\n",
            }
        )

        first = _post_tracing_pr(auth_client, agent_a.id, repo)
        assert first.status_code == 201, first.content

        second = _post_tracing_pr(auth_client, agent_b.id, repo)

        assert second.status_code == 201, second.content
        data = second.json()
        assert data["created"] is True
        assert data["pr_number"] != first.json()["pr_number"]
        assert data["branch"] != first.json()["branch"]
        assert data["files_changed"]
        assert all(path.startswith("svc/b/") for path in data["files_changed"])

    def test_open_pr_for_other_subfolder_on_branch_returns_409(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user, name="Support Bot")
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=project, subfolder="svc/b"
        )
        repo = _FakeGitHubRepo(files={"svc/b/requirements.txt": b"openai\n"})
        branch = _branch_name(project.name, str(project.id), "svc/b")
        repo.add_open_pr(branch, number=7, files=["svc/a/.env.futureagi.example"])

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "tracing_pr_branch_exists"
        assert repo.write_calls == []


class TestAgentTracingPullRequestValidationAndErrors:
    def test_unlinked_production_project_returns_400(
        self, auth_client, organization, workspace, user
    ):
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=None)

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_project_unlinked"

    def test_deleted_production_project_returns_400(
        self, auth_client, organization, workspace, user
    ):
        deleted_project = _create_project(
            organization, workspace, user, name="Old", deleted=True
        )
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=deleted_project
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_project_unlinked"

    def test_cross_workspace_production_project_is_refused_with_400(
        self, auth_client, organization, workspace, user
    ):
        other_ws = Workspace.no_workspace_objects.create(
            name="Other WS",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_project = _create_project(
            organization, other_ws, user, name="other-ws-secret-project"
        )
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=other_project
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_project_unlinked"

    def test_non_github_archive_agent_returns_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_github_required"

    def test_active_non_github_version_never_falls_back_to_archived_github_runtime(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            version_status=AgentVersion.StatusChoices.ARCHIVED,
        )
        v2 = agent.create_version(
            description="v2 archive",
            commit_message="switch to archive",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=v2,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            source={"archive_artifact_id": str(uuid.uuid4())},
            agent_payload={},
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_github_required"

    def test_hosted_vapi_agent_without_github_runtime_returns_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Vapi Voice Bot",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            provider="vapi",
            description="Hosted voice agent",
            organization=organization,
            workspace=workspace,
            production_project=project,
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_github_required"

    def test_invalid_subfolder_with_control_chars_or_backticks_returns_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(
            organization,
            workspace,
            production_project=project,
            subfolder="bad`dir\nline",
        )

        response = _post_tracing_pr(auth_client, agent.id)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == "tracing_pr_repository_invalid"

    def test_missing_or_suspended_github_installation_returns_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        agent = _create_code_agent(
            organization, workspace, production_project=project, installation_id="42"
        )

        missing = _post_tracing_pr(auth_client, agent.id)
        assert missing.status_code == 400, missing.content
        assert missing.json()["code"] == "tracing_pr_github_not_connected"

        _connect_github_installation(
            organization,
            workspace,
            user,
            installation_id="42",
            status=ConnectionStatus.PAUSED,
        )
        paused = _post_tracing_pr(auth_client, agent.id)
        assert paused.status_code == 400, paused.content
        assert paused.json()["code"] == "tracing_pr_github_not_connected"

    def test_github_missing_write_permission_returns_403(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        repo.fail_on(
            "POST",
            "/git/blobs",
            _reply(403, {"message": "Resource not accessible by integration"}),
        )

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 403, response.content
        assert response.json()["code"] == "tracing_pr_github_no_write_access"

    def test_github_rate_limit_403_and_429_return_429_retryable(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)

        repo_403 = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        repo_403.fail_on(
            "POST",
            "/pulls",
            _reply(
                403,
                {"message": "API rate limit exceeded"},
                headers={"X-RateLimit-Remaining": "0"},
            ),
        )
        resp_403 = _post_tracing_pr(auth_client, agent.id, repo_403)
        assert resp_403.status_code == 429, resp_403.content
        assert resp_403.json()["code"] == "tracing_pr_github_rate_limited"
        assert resp_403.json()["retryable"] is True

        repo_429 = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        repo_429.fail_on("GET", "", _reply(429, {"message": "Too Many Requests"}))
        resp_429 = _post_tracing_pr(auth_client, agent.id, repo_429)
        assert resp_429.status_code == 429, resp_429.content
        assert resp_429.json()["code"] == "tracing_pr_github_rate_limited"
        assert resp_429.json()["retryable"] is True

    def test_github_404_and_422_and_network_error_are_mapped_cleanly(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)

        repo_404 = _FakeGitHubRepo()
        repo_404.fail_on("GET", "", _reply(404, {"message": "Not Found"}))
        r404 = _post_tracing_pr(auth_client, agent.id, repo_404)
        assert r404.status_code == 404
        assert r404.json()["code"] == "tracing_pr_repository_not_found"

        repo_422 = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        repo_422.fail_on(
            "POST",
            "/pulls",
            _reply(422, {"message": "Validation Failed: head is invalid"}),
        )
        r422 = _post_tracing_pr(auth_client, agent.id, repo_422)
        assert r422.status_code == 422
        assert r422.json()["code"] == "tracing_pr_github_validation_failed"

        repo_net = _FakeGitHubRepo()
        repo_net.fail_on("GET", "", requests.ConnectionError("dns failed"))
        r502 = _post_tracing_pr(auth_client, agent.id, repo_net)
        assert r502.status_code == 502
        assert r502.json()["code"] == "tracing_pr_github_unreachable"
        assert r502.json()["retryable"] is True

    def test_archived_repository_returns_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        repo = _FakeGitHubRepo(archived=True)

        response = _post_tracing_pr(auth_client, agent.id, repo)

        assert response.status_code == 400
        assert response.json()["code"] == "tracing_pr_repository_archived"

    def test_github_error_redacts_installation_token(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        secret_tok = "ghs_super_secret_token_12345"
        repo = _FakeGitHubRepo(files={"requirements.txt": b"openai\n"})
        repo.fail_on(
            "POST",
            "/pulls",
            _reply(422, {"message": f"bad token {secret_tok}"}),
        )

        response = _post_tracing_pr(auth_client, agent.id, repo, token=secret_tok)

        assert response.status_code == 422
        assert secret_tok not in response.content.decode("utf-8")

    def test_unknown_request_body_is_rejected_with_400(
        self, auth_client, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)

        response = auth_client.post(
            f"/simulate/agent-definitions/{agent.id}/tracing-pr/",
            {"unexpected": True},
            format="json",
        )

        assert response.status_code == 400, response.content


class TestAgentTracingPullRequestIsolationAndRbac:
    def test_cross_organization_tenant_isolation_returns_404(
        self, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)

        other_org = Organization.objects.create(name="Other Org")
        other_owner = User.objects.create_user(
            email=f"other-owner-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            organization=other_org,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="Default",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_owner,
        )
        other_client = _member_client(other_org, other_ws)
        set_workspace_context(workspace=other_ws, organization=other_org)
        try:
            response = _post_tracing_pr(other_client, agent.id)
        finally:
            clear_workspace_context()

        assert response.status_code == 404, response.content
        assert response.json()["code"] == "agent_not_found"

    def test_cross_workspace_isolation_returns_404(self, organization, workspace, user):
        ws_b = Workspace.no_workspace_objects.create(
            name="Workspace B",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        project_b = _create_project(organization, ws_b, user, name="ws-b-project")
        _connect_github_installation(organization, ws_b, user)
        agent_b = _create_code_agent(organization, ws_b, production_project=project_b)

        member_a = _member_client(organization, workspace)
        set_workspace_context(workspace=workspace, organization=organization)
        try:
            response = _post_tracing_pr(member_a, agent_b.id)
        finally:
            clear_workspace_context()

        assert response.status_code == 404, response.content
        assert response.json()["code"] == "agent_not_found"

    def test_resolve_agent_fails_closed_when_user_lacks_workspace_access_method(
        self, organization, workspace, user
    ):
        project = _create_project(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)

        # Fail closed when caller principal lacks can_access_workspace or returns False.
        assert (
            resolve_agent_for_tracing_pr(
                agent.id,
                organization=organization,
                workspace=workspace,
                user=SimpleNamespace(),
            )
            is None
        )
        assert (
            resolve_agent_for_tracing_pr(
                agent.id,
                organization=organization,
                workspace=None,
                user=user,
            )
            is None
        )

    def test_viewer_role_is_denied_with_403(self, organization, workspace, user):
        project = _create_project(organization, workspace, user)
        _connect_github_installation(organization, workspace, user)
        agent = _create_code_agent(organization, workspace, production_project=project)
        viewer = _viewer_client(organization, workspace)

        response = _post_tracing_pr(viewer, agent.id)

        assert response.status_code == 403, response.content
        assert response.json()["code"] == "viewer_read_only"
        assert response.json()["action"] == "open a tracing pull request"
