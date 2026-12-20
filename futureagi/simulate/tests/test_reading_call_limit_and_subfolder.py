"""Subfolder archive scoping, call-limit & spend diagnostics,
SDK warning filtering in logs, and Sync recovery after a failed v1 code read."""

from __future__ import annotations

import io
import tarfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from structlog.testing import capture_logs

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.serializers.response.agent_version import (
    AgentVersionCheckFailureSerializer,
)
from simulate.services import agent_reading_sandbox, agent_version_steps, agent_versions
from simulate.services.agent_versions import version_at_head
from simulate.services.harness_agent_changes import HeadResult
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.hosted_harness_diagnostics import persist_ephemeral_diagnostics
from simulate.services.reading_archive import (
    _PY_IMPORT_FALLBACK_RE,
    _python_imported_roots,
    scope_archive_to_subfolder,
)
from simulate.services.sandbox_logs import (
    _reading_diagnostic_entries,
    _strip_reading_sdk_noise,
    build_version_preflight_sandbox_logs,
    clear_diagnostics_cache,
)
from simulate.tests.test_harness_connected_versions import _runtime, _source
from simulate.tests.test_sandbox_logs import _FakeMemoryStorage

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
AGENTS = "/simulate/agent-definitions/"


def _make_tar_gz(
    files: dict[str, bytes | str],
    *,
    symlinks: dict[str, str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    seen_dirs: set[str] = set()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, raw in files.items():
            parts = path.split("/")
            for idx in range(1, len(parts)):
                parent = "/".join(parts[:idx])
                if parent not in seen_dirs:
                    seen_dirs.add(parent)
                    dinfo = tarfile.TarInfo(name=parent)
                    dinfo.type = tarfile.DIRTYPE
                    dinfo.mode = 0o755
                    tar.addfile(dinfo)
            data = raw.encode("utf-8") if isinstance(raw, str) else raw
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        for link_path, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=link_path)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


def _tar_member_names(archive: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return {m.name for m in tar.getmembers() if m.isfile() or m.issym()}


class TestScopeArchiveToSubfolder:
    def test_prunes_unrelated_sibling_folders_and_keeps_root_files(self):
        archive = _make_tar_gz(
            {
                "source/pyproject.toml": "[project]\nname = 'quickstarts'\n",
                "source/README.md": "See computer-use-demo and agents.",
                "source/agents/agent.py": "from anthropic import Anthropic\n",
                "source/agents/tools/base.py": "class Tool: pass\n",
                "source/computer-use-demo/loop.py": "import pyautogui\n",
                "source/customer-support-agent/app/page.tsx": "export default function Page() {}",
                "source/autonomous-coding/main.py": "print('hi')\n",
            }
        )

        scoped = scope_archive_to_subfolder(archive, "agents")
        names = _tar_member_names(scoped)

        assert names == {
            "source/pyproject.toml",
            "source/README.md",
            "source/agents/agent.py",
            "source/agents/tools/base.py",
        }

    def test_preserves_referenced_sibling_via_python_import_and_relative_path(self):
        archive = _make_tar_gz(
            {
                "source/pyproject.toml": "[project]\nname = 'mono'\n",
                "source/agents/support/agent.py": (
                    "from shared_lib.db import get_order\n"
                    "HELPER = '../shared_agents/helper.py'\n"
                    "CONFIG = '../../common/settings.json'\n"
                ),
                "source/agents/shared_agents/helper.py": "OK = True\n",
                "source/agents/unused_agent/main.py": "print('nope')\n",
                "source/shared-lib/db.py": "from transitive_pkg import conn\n",
                "source/transitive_pkg/__init__.py": "conn = None\n",
                "source/common/settings.json": '{"ok": true}\n',
                "source/other-demo/server.py": "print('unrelated')\n",
            }
        )

        scoped = scope_archive_to_subfolder(archive, "agents/support")
        names = _tar_member_names(scoped)

        assert "source/agents/support/agent.py" in names
        assert "source/agents/shared_agents/helper.py" in names
        assert "source/shared-lib/db.py" in names
        assert "source/transitive_pkg/__init__.py" in names
        assert "source/common/settings.json" in names
        assert "source/agents/unused_agent/main.py" not in names
        assert "source/other-demo/server.py" not in names

    def test_preserves_symlinked_sibling_and_ignores_invalid_or_missing_subfolder(self):
        archive = _make_tar_gz(
            {
                "source/agents/agent.py": "x = 1\n",
                "source/shared/prompt.txt": "hello\n",
                "source/unrelated/demo.py": "y = 2\n",
            },
            symlinks={"source/agents/prompt.txt": "../shared/prompt.txt"},
        )

        scoped = scope_archive_to_subfolder(archive, "agents")
        names = _tar_member_names(scoped)
        assert "source/shared/prompt.txt" in names
        assert "source/unrelated/demo.py" not in names

        # Missing or invalid subfolder leaves the original archive untouched.
        assert scope_archive_to_subfolder(archive, "does-not-exist") == archive
        assert scope_archive_to_subfolder(archive, "../escape") == archive
        assert scope_archive_to_subfolder(archive, "") == archive
        assert scope_archive_to_subfolder(b"not-a-tar", "agents") == b"not-a-tar"

    def test_reads_only_scanned_and_kept_files(self, monkeypatch):
        archive = _make_tar_gz(
            {
                "source/agents/agent.py": "x = 1\n",
                "source/agents/model.bin": b"\x00" * 1024,
                "source/other/blob.bin": b"\x00" * 1024,
                "source/other/big.py": "y = 2\n" * 60_000,
            }
        )
        read: list[str] = []
        original = tarfile.TarFile.extractfile

        def spy(self, member):
            read.append(getattr(member, "name", member))
            return original(self, member)

        monkeypatch.setattr(tarfile.TarFile, "extractfile", spy)
        names = _tar_member_names(scope_archive_to_subfolder(archive, "agents"))

        assert names == {"source/agents/agent.py", "source/agents/model.bin"}
        assert "source/other/blob.bin" not in read
        assert "source/other/big.py" not in read

    def test_falls_back_with_a_warning_and_logs_pruned_folders(self):
        archive = _make_tar_gz(
            {
                "source/agents/agent.py": "x = 1\n",
                "source/other/a.py": "y = 2\n",
                "source/third/b.py": "z = 3\n",
            }
        )
        with capture_logs() as events:
            assert scope_archive_to_subfolder(b"not-a-tar", "agents") == b"not-a-tar"
            assert scope_archive_to_subfolder(archive, "missing") == archive
            scope_archive_to_subfolder(archive, "agents")

        reasons = [
            e["reason"] for e in events if e["event"] == "reading_archive_not_scoped"
        ]
        assert reasons == ["unreadable_archive", "subfolder_not_in_archive"]
        (scoped,) = [
            e for e in events if e["event"] == "reading_archive_scoped_to_subfolder"
        ]
        assert scoped["pruned_siblings"] == ["other", "third"]

    def test_fallback_import_scan_stays_on_one_line(self):
        source = "def (:\n" + "\n" * 5_000 + "    import shared\n"
        assert all(
            "\n" not in match.group(0)
            for match in _PY_IMPORT_FALLBACK_RE.finditer(source)
        )
        assert _python_imported_roots(source)[0] == {"shared"}

    def test_keeps_uv_workspace_members_the_subfolder_depends_on(self):
        archive = _make_tar_gz(
            {
                "source/pyproject.toml": (
                    "[project]\nname = 'mono'\n"
                    "[tool.uv.workspace]\nmembers = ['apps/*', 'packages/*']\n"
                ),
                "source/apps/agent/pyproject.toml": (
                    "[project]\nname = 'agent'\n"
                    "dependencies = ['anthropic>=0.40', 'Shared_Lib>=0.1']\n"
                    "[tool.uv.sources]\nshared-lib = { workspace = true }\n"
                ),
                "source/apps/agent/main.py": "from shared.tools import lookup\n",
                "source/apps/other/pyproject.toml": "[project]\nname = 'other'\n",
                "source/apps/other/main.py": "print('other')\n",
                "source/packages/shared/pyproject.toml": (
                    "[project]\nname = 'shared.lib'\ndependencies = ['core-utils']\n"
                ),
                "source/packages/shared/shared/tools.py": "def lookup(): pass\n",
                "source/packages/core/pyproject.toml": (
                    "[project]\nname = 'core_utils'\n"
                ),
                "source/packages/core/core_utils/db.py": "CONN = None\n",
                "source/packages/unused/pyproject.toml": "[project]\nname = 'unused'\n",
                "source/packages/unused/unused/main.py": "print('nope')\n",
            }
        )

        names = _tar_member_names(scope_archive_to_subfolder(archive, "apps/agent"))

        assert names == {
            "source/pyproject.toml",
            "source/apps/agent/pyproject.toml",
            "source/apps/agent/main.py",
            "source/packages/shared/pyproject.toml",
            "source/packages/shared/shared/tools.py",
            "source/packages/core/pyproject.toml",
            "source/packages/core/core_utils/db.py",
        }

    def test_keeps_npm_workspace_members_the_subfolder_depends_on(self):
        archive = _make_tar_gz(
            {
                "source/package.json": (
                    '{"name": "mono", "workspaces": ["apps/*", "packages/*"]}'
                ),
                "source/apps/agent/package.json": (
                    '{"name": "agent", "dependencies": {"@acme/core": "workspace:*"}}'
                ),
                "source/apps/agent/index.ts": 'import { tools } from "@acme/core";\n',
                "source/apps/web/package.json": '{"name": "web"}',
                "source/apps/web/index.ts": "export {};\n",
                "source/packages/core/package.json": '{"name": "@acme/core"}',
                "source/packages/core/index.ts": "export const tools = [];\n",
                "source/packages/ui/package.json": '{"name": "@acme/ui"}',
                "source/packages/ui/index.ts": "export {};\n",
            }
        )

        names = _tar_member_names(scope_archive_to_subfolder(archive, "apps/agent"))

        assert names == {
            "source/package.json",
            "source/apps/agent/package.json",
            "source/apps/agent/index.ts",
            "source/packages/core/package.json",
            "source/packages/core/index.ts",
        }

        broken = _make_tar_gz(
            {
                "source/package.json": (
                    '{"name": "mono", "workspaces": {"packages": ["packages/*"]}}'
                ),
                "source/apps/agent/package.json": "{not json",
                "source/apps/agent/index.ts": 'import { tools } from "@acme/core";\n',
                "source/apps/web/index.ts": "export {};\n",
                "source/packages/core/package.json": '{"name": "@acme/core"}',
                "source/packages/core/index.ts": "export const tools = [];\n",
                "source/packages/ui/package.json": '{"name": "@acme/ui"}',
                "source/packages/ui/index.ts": "export {};\n",
            }
        )

        names = _tar_member_names(scope_archive_to_subfolder(broken, "apps/agent"))

        assert names == {
            "source/package.json",
            "source/apps/agent/package.json",
            "source/apps/agent/index.ts",
            "source/packages/core/package.json",
            "source/packages/core/index.ts",
            "source/packages/ui/package.json",
            "source/packages/ui/index.ts",
        }

    def test_keeps_pnpm_workspace_members_the_subfolder_depends_on(self):
        archive = _make_tar_gz(
            {
                "source/package.json": '{"name": "mono", "private": true}',
                "source/pnpm-workspace.yaml": (
                    "packages:\n  - 'apps/*'\n  - 'packages/*'\n  - '!packages/ui'\n"
                ),
                "source/apps/agent/package.json": (
                    '{"name": "agent", "dependencies": {"@acme/core": "workspace:*"}}'
                ),
                "source/apps/agent/index.ts": 'import { tools } from "@acme/core";\n',
                "source/apps/web/package.json": '{"name": "web"}',
                "source/apps/web/index.ts": "export {};\n",
                "source/packages/core/package.json": (
                    '{"name": "@acme/core", "dependencies": {"@acme/utils": "workspace:^"}}'
                ),
                "source/packages/core/index.ts": "export const tools = [];\n",
                "source/packages/utils/package.json": '{"name": "@acme/utils"}',
                "source/packages/utils/index.ts": "export const id = 1;\n",
                "source/packages/ui/package.json": '{"name": "@acme/ui"}',
                "source/packages/ui/index.ts": "export {};\n",
                "source/packages/unused/package.json": '{"name": "@acme/unused"}',
                "source/packages/unused/index.ts": "export {};\n",
            }
        )

        names = _tar_member_names(scope_archive_to_subfolder(archive, "apps/agent"))

        assert names == {
            "source/package.json",
            "source/pnpm-workspace.yaml",
            "source/apps/agent/package.json",
            "source/apps/agent/index.ts",
            "source/packages/core/package.json",
            "source/packages/core/index.ts",
            "source/packages/utils/package.json",
            "source/packages/utils/index.ts",
        }

    def test_keeps_members_of_a_workspace_rooted_below_the_repository_root(self):
        archive = _make_tar_gz(
            {
                "source/README.md": "Python and web apps.\n",
                "source/web/index.ts": "export {};\n",
                "source/py/pyproject.toml": (
                    "[project]\nname = 'mono'\n"
                    "[tool.uv.workspace]\nmembers = ['packages/*', 'apps/*']\n"
                ),
                "source/py/apps/agent/pyproject.toml": (
                    "[project]\nname = 'agent'\ndependencies = ['shared-lib']\n"
                    "[tool.uv.sources]\nshared-lib = { workspace = true }\n"
                ),
                "source/py/apps/agent/main.py": "from shared.tools import lookup\n",
                "source/py/apps/other/pyproject.toml": "[project]\nname = 'other'\n",
                "source/py/apps/other/main.py": "print('other')\n",
                "source/py/packages/shared/pyproject.toml": (
                    "[project]\nname = 'shared-lib'\n"
                ),
                "source/py/packages/shared/shared/tools.py": "def lookup(): pass\n",
                "source/py/packages/unused/pyproject.toml": (
                    "[project]\nname = 'unused'\n"
                ),
                "source/py/packages/unused/unused/main.py": "print('nope')\n",
            }
        )

        names = _tar_member_names(scope_archive_to_subfolder(archive, "py/apps/agent"))

        assert names == {
            "source/README.md",
            "source/py/pyproject.toml",
            "source/py/apps/agent/pyproject.toml",
            "source/py/apps/agent/main.py",
            "source/py/packages/shared/pyproject.toml",
            "source/py/packages/shared/shared/tools.py",
        }


class TestCallLimitDiagnosticsAndRecoveryUnit:
    """DB-free unit tests covering call-limit serialization, SDK log filtering,
    read_version scoping/details, and version_at_head Sync recovery."""

    def test_reading_call_counts_and_check_failure_serializer(self):
        assert agent_version_steps.reading_call_counts(
            {"details": {"calls": 61, "limit": 60}}
        ) == {"calls": 61, "limit": 60}
        # Falls back to spend.stages for failures stored before details persistence.
        assert agent_version_steps.reading_call_counts(
            {
                "spend": {
                    "stages": [
                        {"stage": "understand-agent", "calls": 61, "call_limit": 60}
                    ]
                }
            }
        ) == {"calls": 61, "limit": 60}
        assert agent_version_steps.reading_call_counts(
            {
                "spend": {
                    "stages": [
                        {"stage": "find-agents", "calls": 30, "call_limit": 60},
                        {"stage": "understand-agent", "calls": 61, "call_limit": 60},
                    ]
                }
            }
        ) == {"calls": 61, "limit": 60}
        # Rejects booleans and non-positive integers.
        assert (
            agent_version_steps.reading_call_counts(
                {"details": {"calls": True, "limit": 0}}
            )
            == {}
        )

        runtime = SimpleNamespace(
            preflight_status=Status.FAILED,
            preflight_report={
                "reading": {
                    "status": "failed",
                    "code": "agent_reading_call_limit",
                    "message": "Stopped.",
                    "retryable": False,
                    "details": {"calls": 61, "limit": 60},
                }
            },
        )
        cf = agent_version_steps.check_failure(runtime)
        assert cf == {
            "code": "agent_reading_call_limit",
            "message": "Stopped.",
            "retryable": False,
            "calls": 61,
            "limit": 60,
        }
        assert AgentVersionCheckFailureSerializer(cf).data == cf
        without_counts = {
            "code": "agent_reading_unavailable",
            "message": "Try again.",
            "retryable": True,
        }
        assert AgentVersionCheckFailureSerializer(without_counts).data == without_counts

    def test_sdk_noise_filter_and_diagnostic_entries(self, monkeypatch):
        noisy_entries = [
            {"id": "1", "message": "INFO reading started"},
            {
                "id": "2",
                "message": "/opt/alk/claude_agent_sdk/client.py:114: CanUseToolShadowedWarning: can_use_tool will not be invoked for: Read",
            },
            {"id": "3", "message": "  warnings.warn("},
            {
                "id": "4",
                "message": '[claude-code:unrecognized_model] {"model":"[REDACTED]","query_source":"generate_session_title"}',
            },
            {"id": "5", "message": "INFO reading step 1: Read (agents/agent.py)"},
        ]
        cleaned_msgs = [e["message"] for e in _strip_reading_sdk_noise(noisy_entries)]
        assert cleaned_msgs == [
            "INFO reading started",
            "INFO reading step 1: Read (agents/agent.py)",
        ]

        entries = _reading_diagnostic_entries(
            {
                "details": {"calls": 61, "limit": 60},
                "spend": {
                    "total_usd": 0.97,
                    "stages": [
                        {
                            "stage": "understand-agent",
                            "turns": 18,
                            "calls": 61,
                            "call_limit": 60,
                            "tokens_in": 1_240_000,
                            "tokens_cached": 0,
                            "tokens_out": 14_500,
                            "tools": {
                                "loop:Read": 12,
                                "loop:mcp__contract__submit_contract": 2,
                            },
                            "refusals": {"loop:mcp__contract__submit_contract": 2},
                        }
                    ],
                },
            },
            ts="00:00:00",
            ts_ms=0,
            abs_dt=None,
        )
        by_id = {e["id"]: e["message"] for e in entries}
        assert (
            by_id["pf-reading-metrics"]
            == "Model calls: 61 / 60 · 18 turns · 1,240,000 in (0 cached) / 14,500 out tokens · $0.97"
        )
        assert (
            by_id["pf-reading-tools"]
            == "Tools: Read ×12, submit_contract ×2 · Refusals: submit_contract ×2"
        )

        # End-to-end DB-free check of build_version_preflight_sandbox_logs.
        started = timezone.now() - timedelta(minutes=4, seconds=36)
        finished = timezone.now()
        raw_log = "\n".join(e["message"] for e in noisy_entries)
        monkeypatch.setattr(
            "simulate.services.sandbox_logs.load_sandbox_diagnostics",
            lambda _key: {
                "entrypoint_log": raw_log,
                "exit_code": 78,
                "command_status": "failed",
                "started_at": started.isoformat(),
                "finished_at": finished.isoformat(),
                "sandbox_id": "sbx-call-limit",
            },
        )
        definition = SimpleNamespace(
            id=uuid4(),
            agent_name="quickstarts",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        )
        runtime = SimpleNamespace(
            agent_definition=definition,
            agent_payload={},
            preflight_status=Status.FAILED,
            preflighted_at=finished,
            check_started_at=started,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "anthropics/claude-quickstarts",
                "subfolder": "agents",
                "commit_sha": "a" * 40,
            },
            preflight_report={
                "step": "done",
                "error": "agent_reading_call_limit",
                "reading": {
                    "status": "failed",
                    "code": "agent_reading_call_limit",
                    "message": "Stopped.",
                    "retryable": False,
                    "details": {"calls": 61, "limit": 60},
                    "spend": {
                        "total_usd": 0.97,
                        "stages": [
                            {
                                "stage": "understand-agent",
                                "turns": 18,
                                "calls": 61,
                                "call_limit": 60,
                                "tokens_in": 1_240_000,
                                "tokens_cached": 0,
                                "tokens_out": 14_500,
                                "tools": {"loop:Read": 12},
                                "refusals": {"loop:mcp__contract__submit_contract": 2},
                            }
                        ],
                    },
                },
                "_diagnostics": {
                    "object_key": "diag/key",
                    "sandbox_id": "sbx-call-limit",
                    "started_at": started.isoformat(),
                    "finished_at": finished.isoformat(),
                    "exit_code": 78,
                    "command_status": "failed",
                },
            },
        )

        class _FakeRuntimeQuery:
            def filter(self, *_a, **_kw):
                return self

            def select_related(self, *_a, **_kw):
                return self

            def defer(self, *_a, **_kw):
                return self

            def first(self):
                return runtime

        monkeypatch.setattr(
            HarnessAgentVersionRuntime, "no_workspace_objects", _FakeRuntimeQuery()
        )
        version_stub = SimpleNamespace(
            id=uuid4(),
            version_number=1,
            version_name="v1",
            created_at=started,
            agent_definition=definition,
        )
        payload = build_version_preflight_sandbox_logs(version_stub)
        steps_by_id = {step["id"]: step for step in payload["steps"]}
        assert steps_by_id["fetch-source"]["entries"][0]["message"] == (
            "Prepared anthropics/claude-quickstarts (agents)"
        )
        read_entries = steps_by_id["readiness-check"]["entries"]
        read_msgs = [e["message"] for e in read_entries]
        assert not any("CanUseToolShadowedWarning" in m for m in read_msgs)
        assert not any("unrecognized_model" in m for m in read_msgs)
        assert any("reading step 1: Read (agents/agent.py)" in m for m in read_msgs)
        entries_by_id = {e["id"]: e for e in read_entries}
        assert entries_by_id["pf-reading"]["detail"] == (
            "agent_reading_call_limit (61/60 calls)"
        )
        assert "Model calls: 61 / 60" in entries_by_id["pf-reading-metrics"]["message"]
        assert (
            "Refusals: submit_contract ×2"
            in entries_by_id["pf-reading-tools"]["message"]
        )

    def test_readiness_check_entries_name_the_check_and_say_why_it_failed(
        self, monkeypatch
    ):
        """TH-14773: stored checks carry ``label``/``status``, so every row used to
        read a bare "Check", and skipped checks were drawn as errors."""
        started = timezone.now() - timedelta(minutes=2)
        finished = timezone.now()
        monkeypatch.setattr(
            "simulate.services.sandbox_logs.load_sandbox_diagnostics",
            lambda _key: {
                "entrypoint_log": "reading step 1: Read (hrdesk/domain.py)",
                "exit_code": 1,
                "command_status": "failed",
                "started_at": started.isoformat(),
                "finished_at": finished.isoformat(),
                "sandbox_id": "sbx-checks",
            },
        )
        definition = SimpleNamespace(
            id=uuid4(),
            agent_name="hrdesk",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        )
        runtime = SimpleNamespace(
            agent_definition=definition,
            agent_payload={},
            preflight_status=Status.FAILED,
            preflighted_at=finished,
            check_started_at=started,
            created_at=started,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "acme/hrdesk",
                "commit_sha": "b" * 40,
            },
            preflight_report={
                "step": "done",
                # Report-wide fields must not leak into another check's reason.
                "missing": ["OPENAI_API_KEY"],
                "invalid": ["ANTHROPIC_API_KEY"],
                "reading": {"status": "stored", "message": "Reading stored"},
                "checks": [
                    {
                        "id": "source",
                        "label": "Source reachable",
                        "status": "passed",
                        "missing": [],
                    },
                    {
                        "id": "credentials_present",
                        "label": "Target credentials present",
                        "status": "passed",
                        "missing": [],
                    },
                    {
                        "id": "credential_files",
                        "label": "Credential files",
                        "status": "failed",
                        "missing": ["service-account.json"],
                    },
                    {
                        "id": "credentials_valid",
                        "label": "Credentials accepted by provider",
                        "status": "failed",
                        "missing": [],
                        "reason_code": "unreachable",
                    },
                    {
                        "id": "provider_target",
                        "label": "Provider agent reachable",
                        "status": "skipped",
                        "missing": [],
                    },
                    # Older reports may lack a label: fall back to the id.
                    {"id": "platform_dialer", "status": "skipped", "missing": []},
                ],
                "_diagnostics": {
                    "object_key": "diag/checks",
                    "sandbox_id": "sbx-checks",
                    "started_at": started.isoformat(),
                    "finished_at": finished.isoformat(),
                    "exit_code": 1,
                    "command_status": "failed",
                },
            },
        )

        class _FakeRuntimeQuery:
            def filter(self, *_a, **_kw):
                return self

            def select_related(self, *_a, **_kw):
                return self

            def defer(self, *_a, **_kw):
                return self

            def first(self):
                return runtime

        monkeypatch.setattr(
            HarnessAgentVersionRuntime, "no_workspace_objects", _FakeRuntimeQuery()
        )
        version_stub = SimpleNamespace(
            id=uuid4(),
            version_number=1,
            version_name="v1",
            created_at=started,
            agent_definition=definition,
        )
        payload = build_version_preflight_sandbox_logs(version_stub)
        steps_by_id = {step["id"]: step for step in payload["steps"]}
        rows = {
            e["id"]: (e["level"], e["message"])
            for e in steps_by_id["readiness-check"]["entries"]
            if e["id"].startswith("pf-check-")
        }
        assert rows == {
            "pf-check-1": ("info", "Check passed: Source reachable"),
            "pf-check-2": ("info", "Check passed: Target credentials present"),
            "pf-check-3": (
                "error",
                "Check failed: Credential files. Missing required credential"
                " files: service-account.json",
            ),
            "pf-check-4": (
                "error",
                "Check failed: Credentials accepted by provider. Couldn't reach"
                " the provider to verify credentials (ANTHROPIC_API_KEY)."
                " Retry the check.",
            ),
            "pf-check-5": ("info", "Check skipped: Provider agent reachable"),
            "pf-check-6": ("info", "Check skipped: Platform dialer"),
        }

    def test_read_version_unit_scopes_archive_and_returns_details(self, monkeypatch):
        full_archive = _make_tar_gz(
            {
                "source/pyproject.toml": "[project]\nname = 'quickstarts'\n",
                "source/agents/agent.py": "from anthropic import Anthropic\n",
                "source/computer-use-demo/loop.py": "import pyautogui\n",
            }
        )
        received: dict[str, bytes] = {}
        failure = {
            "code": "agent_reading_call_limit",
            "message": "Too many steps.",
            "retryable": False,
            "details": {"calls": 61, "limit": 60},
        }
        spend = {
            "total_usd": 0.85,
            "stages": [{"stage": "understand-agent", "calls": 61, "call_limit": 60}],
        }
        version_id = uuid4()
        runtime = SimpleNamespace(
            id=uuid4(),
            organization_id=uuid4(),
            workspace_id=uuid4(),
            agent_version_id=version_id,
            preflight_status=Status.PENDING,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "kind": "github",
                "repository": "anthropics/claude-quickstarts",
                "branch": "main",
                "commit_sha": "a" * 40,
                "subfolder": "agents",
            },
            agent_payload={},
            credential_names=[],
            credential_fingerprints={},
            agent_definition=SimpleNamespace(
                id=uuid4(),
                agent_name="claude-quickstarts-agents",
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            ),
            agent_version=SimpleNamespace(id=version_id),
        )

        class _FakeRuntimeQuery:
            def filter(self, *_a, **_kw):
                return self

            def select_related(self, *_a, **_kw):
                return self

            def defer(self, *_a, **_kw):
                return self

            def first(self):
                return runtime

        monkeypatch.setattr(
            HarnessAgentVersionRuntime, "no_workspace_objects", _FakeRuntimeQuery()
        )
        monkeypatch.setattr(
            agent_reading_sandbox, "require_harness_authoring", lambda _org: None
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "acquire_source_archive",
            lambda *_a, **_kw: (full_archive, "a" * 40),
        )
        monkeypatch.setattr(agent_reading_sandbox, "_offered_evals", lambda _rt: [])
        monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_save_runtime_prebuild_gate",
            lambda *_a, **_kw: None,
        )

        def _fake_run_reading(source_archive, _job_doc, **_kwargs):
            received["archive"] = source_archive
            return failure, None, None, spend

        monkeypatch.setattr(agent_reading_sandbox, "run_reading", _fake_run_reading)

        outcome = agent_reading_sandbox.read_version(version_id)
        assert outcome.status == "failed"
        assert outcome.code == "agent_reading_call_limit"
        assert outcome.details == {"calls": 61, "limit": 60}
        assert outcome.spend == spend
        assert _tar_member_names(received["archive"]) == {
            "source/pyproject.toml",
            "source/agents/agent.py",
        }

    @pytest.mark.parametrize(
        ("preflight_status", "trigger", "creates"),
        [
            (Status.FAILED, Trigger.PUSH, False),
            (Status.FAILED, Trigger.SYNC, True),
            (Status.DISCARDED, Trigger.PUSH, False),
            (Status.DISCARDED, Trigger.SYNC, True),
            (Status.PASSED, Trigger.PUSH, False),
            (Status.PASSED, Trigger.SYNC, False),
        ],
    )
    def test_version_at_head_sync_recovers_failed_parent_but_push_stands(
        self, monkeypatch, preflight_status, trigger, creates
    ):
        sha = "a" * 40
        parent = SimpleNamespace(id=uuid4(), version_number=1)
        new_version = SimpleNamespace(id=uuid4(), version_number=2)
        runtime = SimpleNamespace(
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            preflight_status=preflight_status,
            source={"kind": "github", "repository": "acme/agent", "commit_sha": sha},
            agent_payload={},
            credential_fingerprints={},
        )
        definition = SimpleNamespace(id=uuid4())
        restarted: list[object] = []
        created_calls: list[dict[str, object]] = []

        monkeypatch.setattr(agent_versions, "_parent", lambda _d: parent)
        monkeypatch.setattr(agent_versions, "_runtime", lambda _v: runtime)
        monkeypatch.setattr(
            agent_versions, "_restart_stalled_check", lambda v: restarted.append(v)
        )
        monkeypatch.setattr(agent_versions, "live_version_at", lambda *_a, **_kw: None)
        monkeypatch.setattr(agent_versions, "next_version_number", lambda _id: 2)
        monkeypatch.setattr(agent_versions, "_code_digest", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            agent_versions, "_record_code_digest", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            "simulate.services.harness_versioning.backfill.source_access",
            lambda _payload: "public",
        )

        def _fake_create(defn, **kwargs):
            created_calls.append(kwargs)
            return new_version

        monkeypatch.setattr(agent_versions, "create_agent_version", _fake_create)

        version, created = version_at_head(definition, sha, trigger=trigger)

        if creates:
            assert version is new_version
            assert created is True
            assert len(created_calls) == 1
            assert created_calls[0]["trigger"] == trigger
        else:
            assert version is parent
            assert created is False
            assert created_calls == []


def _connect_subfolder(agent, subfolder):
    return create_agent_version(
        agent,
        parent=None,
        env=None,
        source={**_source(), "subfolder": subfolder},
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=Trigger.CONNECT,
    )


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="claude-quickstarts-agents",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db
def test_read_version_scopes_archive_and_preserves_call_limit_details(
    agent, monkeypatch
):
    version = _connect_subfolder(agent, "agents")
    full_archive = _make_tar_gz(
        {
            "source/pyproject.toml": "[project]\nname = 'quickstarts'\n",
            "source/agents/agent.py": "from anthropic import Anthropic\n",
            "source/computer-use-demo/loop.py": "import pyautogui\n",
        }
    )
    received: dict[str, bytes] = {}
    spend = {
        "schema": "futureagi.harness-spend.v1",
        "total_usd": 0.85,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "understand-agent",
                "usd": 0.85,
                "turns": 18,
                "calls": 61,
                "call_limit": 60,
                "tokens_in": 1_250_000,
                "tokens_out": 14_500,
                "tokens_cached": 0,
                "tools": {
                    "loop:Read": 12,
                    "agent_reader:Grep": 8,
                    "loop:mcp__contract__submit_contract": 2,
                },
                "refusals": {"loop:mcp__contract__submit_contract": 2},
            }
        ],
    }
    failure = {
        "domain": "infrastructure",
        "stage": "understanding_agent",
        "code": "agent_reading_call_limit",
        "message": "We stopped reading this agent because it was taking too many steps. Nothing was saved.",
        "retryable": False,
        "details": {"calls": 61, "limit": 60},
    }

    monkeypatch.setattr(
        agent_reading_sandbox, "require_harness_authoring", lambda _org: None
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "acquire_source_archive",
        lambda *_a, **_kw: (full_archive, "a" * 40),
    )

    def _fake_run_reading(source_archive, _job_doc, **_kwargs):
        received["archive"] = source_archive
        return failure, None, None, spend

    monkeypatch.setattr(agent_reading_sandbox, "run_reading", _fake_run_reading)
    monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)

    step = agent_version_steps.read(version.id)

    assert step.status == "failed"
    assert step.code == "agent_reading_call_limit"
    assert step.retryable is False
    # Sandbox received only the selected subfolder + root files.
    assert _tar_member_names(received["archive"]) == {
        "source/pyproject.toml",
        "source/agents/agent.py",
    }

    agent_version_steps.fail(
        version.id,
        code=step.code,
        message=step.message,
        retryable=step.retryable,
    )
    runtime = _runtime(version)
    assert runtime.preflight_report["reading"]["details"] == {"calls": 61, "limit": 60}
    cf = agent_version_steps.check_failure(runtime)
    assert cf == {
        "code": "agent_reading_call_limit",
        "message": failure["message"],
        "retryable": False,
        "calls": 61,
        "limit": 60,
    }


@pytest.mark.django_db
def test_version_preflight_logs_filter_sdk_warnings_and_surface_call_metrics(
    agent, organization, workspace, monkeypatch
):
    clear_diagnostics_cache()
    fake_storage = _FakeMemoryStorage()
    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: fake_storage,
    )
    monkeypatch.setattr(
        "simulate.services.sandbox_logs.load_sandbox_diagnostics",
        lambda key: __import__(
            "simulate.services.hosted_harness_diagnostics",
            fromlist=["load_sandbox_diagnostics"],
        ).load_sandbox_diagnostics(key),
    )

    version = _connect_subfolder(agent, "agents")
    runtime = _runtime(version)
    started = timezone.now() - timedelta(minutes=4, seconds=36)
    finished = timezone.now()
    noisy_log = "\n".join(
        [
            "INFO reading started at 2026-12-07T17:35:27+00:00",
            "/opt/alk/claude_agent_sdk/client.py:114: CanUseToolShadowedWarning: can_use_tool will not be invoked for: Read, Glob, Grep",
            "  warnings.warn(",
            '[claude-code:unrecognized_model] {"model":"[REDACTED]","query_source":"generate_session_title"}',
            "INFO reading step 1: Read (agents/agent.py)",
        ]
    )
    meta = persist_ephemeral_diagnostics(
        scope="connect",
        organization_id=organization.id,
        resource_id=version.id,
        sandbox_id="sbx-call-limit",
        entrypoint_log=noisy_log,
        exit_code=78,
        command_status="failed",
        started_at=started,
        finished_at=finished,
    )
    runtime.preflight_status = Status.FAILED
    runtime.preflighted_at = finished
    runtime.preflight_report = {
        "step": "done",
        "error": "agent_reading_call_limit",
        "reading": {
            "status": "failed",
            "code": "agent_reading_call_limit",
            "message": "We stopped reading this agent because it was taking too many steps. Nothing was saved.",
            "retryable": False,
            "details": {"calls": 61, "limit": 60},
            "spend": {
                "total_usd": 0.97,
                "stages": [
                    {
                        "stage": "understand-agent",
                        "turns": 18,
                        "calls": 61,
                        "call_limit": 60,
                        "tokens_in": 1_240_000,
                        "tokens_cached": 0,
                        "tokens_out": 14_500,
                        "tools": {
                            "loop:Read": 12,
                            "loop:mcp__contract__submit_contract": 2,
                        },
                        "refusals": {"loop:mcp__contract__submit_contract": 2},
                    }
                ],
            },
        },
        "_diagnostics": meta,
    }
    runtime.save(
        update_fields=["preflight_status", "preflighted_at", "preflight_report"]
    )

    payload = build_version_preflight_sandbox_logs(version)
    steps_by_id = {step["id"]: step for step in payload["steps"]}

    assert steps_by_id["fetch-source"]["entries"][0]["message"] == (
        "Prepared acme/agent (agents)"
    )

    read_entries = steps_by_id["readiness-check"]["entries"]
    messages = [entry["message"] for entry in read_entries]
    assert not any("CanUseToolShadowedWarning" in m for m in messages)
    assert not any("warnings.warn(" in m for m in messages)
    assert not any("unrecognized_model" in m for m in messages)
    assert any("reading step 1: Read (agents/agent.py)" in m for m in messages)

    by_id = {entry["id"]: entry for entry in read_entries}
    assert "Model calls: 61 / 60" in by_id["pf-reading-metrics"]["message"]
    assert "18 turns" in by_id["pf-reading-metrics"]["message"]
    assert "$0.97" in by_id["pf-reading-metrics"]["message"]
    assert "Read ×12" in by_id["pf-reading-tools"]["message"]
    assert "submit_contract ×2" in by_id["pf-reading-tools"]["message"]
    assert "Refusals: submit_contract ×2" in by_id["pf-reading-tools"]["message"]
    assert by_id["pf-reading"]["detail"] == "agent_reading_call_limit (61/60 calls)"


@pytest.mark.django_db
def test_sync_creates_fresh_version_when_v1_failed_at_head(
    auth_client, agent, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    v1 = _connect_subfolder(agent, "agents")
    rt1 = _runtime(v1)
    rt1.preflight_status = Status.FAILED
    rt1.preflight_report = {
        "reading": {
            "status": "failed",
            "code": "agent_reading_call_limit",
            "message": "Stopped.",
            "retryable": False,
        }
    }
    rt1.save(update_fields=["preflight_status", "preflight_report"])

    # Poller (PUSH) leaves the failed v1 alone so it doesn't loop.
    polled, polled_created = version_at_head(agent, "a" * 40, trigger=Trigger.PUSH)
    assert polled.id == v1.id
    assert polled_created is False

    # User clicking Sync (SYNC) creates a fresh v2 at HEAD instead of saying up_to_date.
    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "a" * 40),
    ):
        response = auth_client.post(
            f"{AGENTS}{agent.id}/versions/change/", {"kind": "sync"}, format="json"
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["up_to_date"] is False
    assert body["version"]["version_number"] == 2
    assert body["version"]["preflight_status"] == "pending"
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 2
