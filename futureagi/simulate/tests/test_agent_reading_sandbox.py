from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from simulate.models import AgentDefinition, AgentScan, HarnessAgentVersionRuntime
from simulate.serializers.agent_reading import AgentScanSerializer
from simulate.services import agent_reading_sandbox, harness_agent_versions
from simulate.services.harness_agent_versions import (
    CredentialSet,
    SubmittedCredentials,
    check_creation_credentials,
)
from simulate.services.harness_provider import _SourceAnalysis
from simulate.services.hosted_harness import HostedHarnessError

Status = HarnessAgentVersionRuntime.PreflightStatus


def _make_tar_gz(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in files.items():
            raw = body.encode("utf-8")
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class _FakeRuntimeManager:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.updates: list[dict[str, Any]] = []

    def select_related(self, *_a: Any, **_kw: Any) -> _FakeRuntimeManager:
        return self

    def select_for_update(self, *_a: Any, **_kw: Any) -> _FakeRuntimeManager:
        return self

    def defer(self, *_a: Any, **_kw: Any) -> _FakeRuntimeManager:
        return self

    def only(self, *_a: Any, **_kw: Any) -> _FakeRuntimeManager:
        return self

    def filter(self, *_a: Any, **_kw: Any) -> _FakeRuntimeManager:
        return self

    def first(self) -> Any:
        return self.runtime

    def update(self, **kwargs: Any) -> int:
        self.updates.append(kwargs)
        for key, value in kwargs.items():
            setattr(self.runtime, key, value)
        return 1


def _runtime(
    *,
    subfolder: str = "",
    payload_entry: str | None = None,
    source_entry: str | None = None,
    source_kind: str = HarnessAgentVersionRuntime.SourceKind.GITHUB,
) -> Any:
    definition_id = uuid4()
    version_id = uuid4()
    source: dict[str, Any] = {
        "kind": str(source_kind),
        "repository": "acme/demo-agent",
        "branch": "main",
        "commit_sha": "a" * 40,
    }
    if subfolder:
        source["subfolder"] = subfolder
    if source_entry:
        source["entry"] = source_entry
    agent_payload: dict[str, Any] = {}
    if payload_entry:
        agent_payload["entry"] = payload_entry
    return SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        agent_definition_id=definition_id,
        agent_version_id=version_id,
        preflight_status=Status.PENDING,
        preflight_report={"step": "reading"},
        source_kind=source_kind,
        source=source,
        agent_payload=agent_payload,
        credential_names=[],
        credential_fingerprints={},
        agent_definition=SimpleNamespace(
            id=definition_id,
            agent_name="demo-agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        ),
        agent_version=SimpleNamespace(id=version_id),
    )


def _wire_read_version(
    monkeypatch: pytest.MonkeyPatch,
    runtime: Any,
    archive: bytes,
    *,
    run_reading_result: tuple[Any, Any, Any, Any] | None = None,
) -> tuple[_FakeRuntimeManager, list[dict[str, Any]]]:
    manager = _FakeRuntimeManager(runtime)
    sandbox_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(HarnessAgentVersionRuntime, "no_workspace_objects", manager)
    monkeypatch.setattr(
        agent_reading_sandbox.transaction, "atomic", lambda: nullcontext()
    )
    monkeypatch.setattr(
        agent_reading_sandbox, "require_harness_authoring", lambda _org: None
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "acquire_source_archive",
        lambda *_a, **_kw: (archive, "a" * 40),
    )
    monkeypatch.setattr(agent_reading_sandbox, "_offered_evals", lambda _rt: [])
    monkeypatch.setattr(agent_reading_sandbox, "_bill", lambda *_a, **_kw: None)

    def _fake_run_reading(source_archive: bytes, job_document: dict[str, Any], **kw):
        sandbox_calls.append({"archive": source_archive, "job": job_document, **kw})
        if run_reading_result is not None:
            return run_reading_result
        return (
            None,
            {"agent": {"type": "text"}, "sdk_version": "0.2.3"},
            {"runtime": {}},
            None,
        )

    monkeypatch.setattr(agent_reading_sandbox, "run_reading", _fake_run_reading)
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_store_reading",
        lambda *_a, **_kw: agent_reading_sandbox.ReadOutcome("stored"),
    )
    return manager, sandbox_calls


def _no_agent_gate(*, confidence: str = "high") -> dict[str, Any]:
    return {
        "verdict": "block",
        "should_start_sandbox": False,
        "archive_inspected": True,
        "agent_found": False,
        "agent_confidence": confidence,
        "confidence": {"overall": confidence},
        "framework": "none",
        "framework_version": None,
        "entrypoints": [],
        "run_mode": "none",
        "install_command": "",
        "install_family": "none",
        "start_command": "",
        "blocks": [
            {
                "code": "no_agent",
                "message": "No runnable AI agent entrypoint or agent framework was detected in this source.",
                "fix_suggestion": "Point to a repository or subfolder containing a runnable AI agent.",
                "evidence": [],
            }
        ],
        "warnings": [],
        "info_notes": [],
        "missing_env_prompt": {
            "required": [],
            "either_or_groups": [],
            "optional": [],
            "missing_required": [],
            "unsatisfied_groups": [],
        },
        "estimated_compute_saved": {
            "sandbox_skipped": True,
            "sandbox_seconds": 45.0,
            "estimated_credits": 0.05,
        },
        "elapsed_ms": 12.5,
    }


def test_read_version_passes_picked_entry_and_never_short_circuits_no_agent(
    monkeypatch,
):
    archive = _make_tar_gz({"source/custom/bot.py": "def run_agent(msg): return msg\n"})
    runtime = _runtime(subfolder="custom", payload_entry="custom/bot.py")
    manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    gate_calls: list[dict[str, Any]] = []

    def _fake_gate(src: bytes, *, subfolder: str = "", entry: str | None = None):
        gate_calls.append({"size": len(src), "subfolder": subfolder, "entry": entry})
        return _no_agent_gate(confidence="high")

    monkeypatch.setattr(
        agent_reading_sandbox, "detect_source_prebuild_gate", _fake_gate
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "stored"
    assert gate_calls == [
        {"size": len(archive), "subfolder": "custom", "entry": "custom/bot.py"}
    ]
    assert len(sandbox_calls) == 1
    assert manager.updates
    stored = runtime.preflight_report
    assert stored["verdict"] == "pass"
    assert stored["blocks"] == []
    assert stored["prebuild_gate"]["picked_entry"] == "custom/bot.py"
    assert stored["prebuild_gate"]["bypassed_no_agent"] is True
    assert stored["prebuild_gate"]["should_start_sandbox"] is True


def test_read_version_reads_picked_entry_from_source_when_payload_has_none(
    monkeypatch,
):
    archive = _make_tar_gz({"source/agent.py": "print('custom')\n"})
    runtime = _runtime(source_entry="agent.py")
    _manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    seen_entries: list[str | None] = []

    def _fake_gate(_src: bytes, *, subfolder: str = "", entry: str | None = None):
        seen_entries.append(entry)
        return {
            **_no_agent_gate(confidence="high"),
            "verdict": "warn",
            "should_start_sandbox": True,
            "agent_found": True,
            "picked_entry_exists": True,
            "entrypoints": ["agent.py"],
            "blocks": [],
            "warnings": [
                {
                    "code": "unknown_framework",
                    "message": "Agent framework could not be matched.",
                    "fix_suggestion": "Review entrypoint.",
                    "evidence": ["agent.py"],
                }
            ],
            "missing_env_prompt": {
                "required": ["OPENAI_API_KEY"],
                "either_or_groups": [],
                "optional": ["LOG_LEVEL"],
                "missing_required": ["OPENAI_API_KEY"],
                "unsatisfied_groups": [],
            },
        }

    monkeypatch.setattr(
        agent_reading_sandbox, "detect_source_prebuild_gate", _fake_gate
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "stored"
    assert seen_entries == ["agent.py"]
    assert len(sandbox_calls) == 1
    assert runtime.preflight_report["verdict"] == "warn"
    assert runtime.preflight_report["warnings"][0]["code"] == "unknown_framework"
    assert runtime.preflight_report["missing_env_prompt"]["required"] == [
        "OPENAI_API_KEY"
    ]
    assert runtime.preflight_report["prebuild_gate"]["picked_entry_exists"] is True


def test_read_version_high_confidence_no_agent_without_entry_stops_cleanly_non_retryably(
    monkeypatch,
):
    archive = _make_tar_gz(
        {"source/README.md": "# Static docs\n", "source/app.css": ""}
    )
    runtime = _runtime()
    manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    gate_calls: list[dict[str, Any]] = []

    def _fake_gate(_src: bytes, *, subfolder: str = "", entry: str | None = None):
        gate_calls.append({"subfolder": subfolder, "entry": entry})
        return _no_agent_gate(confidence="high")

    monkeypatch.setattr(
        agent_reading_sandbox, "detect_source_prebuild_gate", _fake_gate
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "failed"
    assert outcome.code == "no_agent"
    assert outcome.retryable is False
    assert outcome.details["prebuild_gate_skipped_sandbox"] is True
    assert outcome.details["estimated_compute_saved"]["sandbox_skipped"] is True
    assert sandbox_calls == []
    assert gate_calls == [{"subfolder": "", "entry": None}]
    assert manager.updates
    stored = runtime.preflight_report
    assert stored["step"] == "reading"
    assert stored["verdict"] == "block"
    assert stored["blocks"][0]["code"] == "no_agent"
    assert stored["prebuild_gate"]["verdict"] == "block"
    assert stored["prebuild_gate"]["estimated_compute_saved"]["sandbox_skipped"] is True


def test_read_version_low_confidence_no_agent_proceeds_to_sandbox(monkeypatch):
    archive = _make_tar_gz({"source/main.py": "print('maybe agent')\n"})
    runtime = _runtime()
    _manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    monkeypatch.setattr(
        agent_reading_sandbox,
        "detect_source_prebuild_gate",
        lambda *_a, **_kw: _no_agent_gate(confidence="low"),
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "stored"
    assert len(sandbox_calls) == 1
    assert runtime.preflight_report["prebuild_gate"]["bypassed_no_agent"] is True


def test_read_version_structural_block_remains_non_retryable_even_with_entry(
    monkeypatch,
):
    archive = _make_tar_gz({"source/agent.py": "print('x')\n"})
    runtime = _runtime(payload_entry="agent.py")
    _manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    monkeypatch.setattr(
        agent_reading_sandbox,
        "detect_source_prebuild_gate",
        lambda *_a, **_kw: {
            **_no_agent_gate(confidence="high"),
            "blocks": [
                {
                    "code": "security_violation",
                    "message": "Archive contains unsafe path.",
                    "fix_suggestion": "Remove parent-directory paths.",
                    "evidence": [],
                }
            ],
        },
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "failed"
    assert outcome.code == "security_violation"
    assert outcome.retryable is False
    assert sandbox_calls == []
    assert runtime.preflight_report["blocks"][0]["code"] == "security_violation"


@pytest.mark.parametrize(
    "fault",
    [
        RuntimeError("static analyzer crashed"),
        OSError("disk error"),
        subprocess.TimeoutExpired(cmd=["python"], timeout=10),
        tarfile.ReadError("corrupt tar"),
        ValueError("invalid json from runner"),
    ],
)
def test_read_version_analyzer_fault_does_not_crash_reading(monkeypatch, fault):
    archive = _make_tar_gz({"source/agent.py": "print('ok')\n"})
    runtime = _runtime()
    _manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)

    def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise fault

    monkeypatch.setattr(agent_reading_sandbox, "detect_source_prebuild_gate", _boom)

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "stored"
    assert len(sandbox_calls) == 1


def test_run_preflight_real_checks_persist_gate_tiers_and_scrub_secrets(monkeypatch):
    gate = {
        "verdict": "warn",
        "should_start_sandbox": True,
        "archive_inspected": True,
        "agent_found": True,
        "framework": "langgraph",
        "framework_version": "0.3.0",
        "entrypoints": ["src/graph.py?token=sk-submitted-secret-123"],
        "run_mode": "http",
        "install_command": "pip install --extra-index-url https://u:sk-submitted-secret-123@example.com",
        "install_family": "pip",
        "start_command": "uvicorn app:app --api-key sk-submitted-secret-123",
        "blocks": [],
        "warnings": [
            {
                "code": "external_database_dependency",
                "message": "External database detected (DATABASE_URL).",
                "fix_suggestion": "Provide DATABASE_URL.",
                "evidence": ["DATABASE_URL"],
            }
        ],
        "info_notes": [
            {
                "code": "dynamic_tools_or_prompt",
                "message": "Some tools were not found statically.",
                "fix_suggestion": "Edit below if needed.",
                "evidence": [],
            }
        ],
        "env_vars": {
            "required": ["DATABASE_URL"],
            "optional": ["LOG_LEVEL"],
            "either_or_groups": [["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
            "all_names": [
                "DATABASE_URL",
                "LOG_LEVEL",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
            ],
        },
        "missing_env_prompt": {
            "required": ["DATABASE_URL"],
            "either_or_groups": [["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
            "optional": ["LOG_LEVEL"],
            "missing_required": [],
            "unsatisfied_groups": [],
        },
    }
    source_analysis = _SourceAnalysis(
        ([], [], 4, ["DATABASE_URL"], [], []),
        prebuild_gate=gate,
        gate_required_envs=["DATABASE_URL"],
        gate_optional_envs=["LOG_LEVEL"],
        gate_either_or_groups=[["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_source_connectors",
        lambda *_a, **_kw: source_analysis,
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._scan_required_env_spec",
        lambda *_a, **_kw: ([], []),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_credential_probe",
        lambda *_a, **_kw: [
            {
                "provider": "openai",
                "label": "OpenAI",
                "aliases": ["OPENAI_API_KEY"],
                "ok": False,
                "unverified": True,
                "message": "Provider failed with sk-raw-secret-token-value",
            }
        ],
    )

    passed, report = harness_agent_versions._run_preflight(
        SimpleNamespace(id="org-1"),
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "DATABASE_URL": "agent_version:DATABASE_URL",
                    "OPENAI_API_KEY": "agent_version:OPENAI_API_KEY",
                },
            },
            "credential_values": {
                "DATABASE_URL": "postgres://db.example/app",
                "OPENAI_API_KEY": "sk-submitted-secret-123",
            },
        },
        workspace_id="ws-1",
        allow_unchecked_keys=True,
    )

    assert passed is True
    serialized = json.dumps(report)
    assert "sk-raw-secret-token-value" not in serialized
    assert "sk-submitted-secret-123" not in serialized
    assert report["verdict"] in ("warn", "block")
    warning_codes = [w["code"] for w in report["warnings"]]
    assert "external_database_dependency" in warning_codes
    assert "credentials_unverified" in warning_codes
    unverified_warn = next(
        w for w in report["warnings"] if w["code"] == "credentials_unverified"
    )
    assert "OPENAI_API_KEY" in unverified_warn["message"]
    assert report["info_notes"][0]["code"] == "dynamic_tools_or_prompt"
    assert report["prebuild_gate"]["framework"] == "langgraph"
    assert "[REDACTED]" in report["prebuild_gate"]["entrypoints"][0]
    assert "[REDACTED]" in report["prebuild_gate"]["install_command"]
    assert "[REDACTED]" in report["prebuild_gate"]["start_command"]
    assert report["source_scan"]["gate_required_envs"] == ["DATABASE_URL"]
    assert report["source_scan"]["gate_either_or_groups"] == [
        ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    ]
    public = harness_agent_versions.public_preflight_report(report)
    assert public is not None
    assert public["prebuild_gate"]["run_mode"] == "http"


def test_read_version_end_to_end_real_gate_with_picked_entry_proceeds_and_persists(
    monkeypatch,
):
    archive = _make_tar_gz(
        {
            "source/pyproject.toml": "[project]\nname = 'custom-bot'\n",
            "source/custom/bot.py": "def run_agent(prompt):\n    return prompt\n",
        }
    )
    runtime = _runtime(subfolder="custom", payload_entry="custom/bot.py")
    manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "stored"
    assert len(sandbox_calls) == 1
    assert manager.updates
    stored = runtime.preflight_report
    assert stored["verdict"] in ("pass", "warn")
    assert stored["blocks"] == []
    assert stored["prebuild_gate"]["archive_inspected"] is True
    assert stored["prebuild_gate"]["agent_found"] is True
    assert stored["prebuild_gate"]["picked_entry"] == "custom/bot.py"
    assert stored["prebuild_gate"]["picked_entry_exists"] is True


def test_safe_prebuild_gate_catches_fault_without_crashing(monkeypatch):
    def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("runner failed")

    monkeypatch.setattr(agent_reading_sandbox, "detect_source_prebuild_gate", _boom)

    assert (
        agent_reading_sandbox._safe_prebuild_gate(
            b"not-used", subfolder="sub", entry="sub/app.py", log_context="scan:1"
        )
        is None
    )


def test_write_preflight_pass_preserves_reading_prebuild_gate(monkeypatch):
    runtime = _runtime()
    runtime.preflight_report = {
        "reading": {"status": "stored"},
        "step": "check",
        "_diagnostics": {"sandbox_id": "sb-1"},
        "prebuild_gate": {"verdict": "warn", "framework": "langgraph"},
        "stale_key": "dropped",
    }
    manager = _FakeRuntimeManager(runtime)
    monkeypatch.setattr(HarnessAgentVersionRuntime, "no_workspace_objects", manager)

    with patch(
        "simulate.utils.websocket_notifications.schedule_environment_update"
    ) as send:
        updated = harness_agent_versions._write_preflight_pass(
            runtime,
            report=harness_agent_versions._report([], [], [], None),
            only_if_pending=True,
        )

    send.assert_called_once()
    assert send.call_args.kwargs["agent_definition_id"] == runtime.agent_definition.id
    assert updated is True
    assert manager.updates
    stored = runtime.preflight_report
    assert "stale_key" not in stored
    assert stored["reading"] == {"status": "stored"}
    assert stored["prebuild_gate"] == {"verdict": "warn", "framework": "langgraph"}
    public = harness_agent_versions.public_preflight_report(stored)
    assert public is not None
    assert "_diagnostics" not in public
    assert public["prebuild_gate"] == {"verdict": "warn", "framework": "langgraph"}


def test_read_version_multi_block_with_picked_entry_bypasses_no_agent_but_keeps_structural_block(
    monkeypatch,
):
    archive = _make_tar_gz({"source/bot.py": "print('x')\n"})
    runtime = _runtime(payload_entry="bot.py")
    _manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)
    monkeypatch.setattr(
        agent_reading_sandbox,
        "detect_source_prebuild_gate",
        lambda *_a, **_kw: {
            **_no_agent_gate(confidence="high"),
            "blocks": [
                _no_agent_gate()["blocks"][0],
                {
                    "code": "security_violation",
                    "message": "Archive contains unsafe path.",
                    "fix_suggestion": "Remove parent-directory paths.",
                    "evidence": [],
                },
            ],
        },
    )

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "failed"
    assert outcome.code == "security_violation"
    assert outcome.retryable is False
    assert [b["code"] for b in outcome.details["blocks"]] == ["security_violation"]
    assert sandbox_calls == []
    assert [b["code"] for b in runtime.preflight_report["blocks"]] == [
        "security_violation"
    ]
    assert runtime.preflight_report["prebuild_gate"]["bypassed_no_agent"] is True


def test_picked_entry_reads_config_and_metadata():
    rt_config = _runtime()
    rt_config.agent_payload = {"config": {"entry": "src/custom_agent.py"}}
    assert agent_reading_sandbox._picked_entry(rt_config) == "src/custom_agent.py"

    rt_meta = _runtime()
    assert (
        agent_reading_sandbox._picked_entry(
            rt_meta, {"metadata": {"agent_entry": "bots/runner.py"}}
        )
        == "bots/runner.py"
    )


def test_read_version_end_to_end_real_gate_non_agent_without_entry_blocks_and_recovers_with_entry(
    monkeypatch,
):
    class _NoAgentMod:
        @staticmethod
        def analyze_target(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "agent_found": False,
                "entrypoints": [],
                "framework": "none",
                "env_vars": {
                    "required": [],
                    "optional": [],
                    "either_or_groups": [],
                    "all_names": [],
                },
                "run_mode": {
                    "mode": "none",
                    "language": "python",
                    "runtime_supported": True,
                },
                "confidence": {"overall": "high"},
            }

    monkeypatch.setitem(sys.modules, "fi.alk.harness.static_analyzer", _NoAgentMod())
    archive = _make_tar_gz(
        {
            "source/pyproject.toml": "[project]\nname = 'plain-utils'\n",
            "source/math_utils.py": "def add(a, b):\n    return a + b\n",
        }
    )
    runtime = _runtime()
    manager, sandbox_calls = _wire_read_version(monkeypatch, runtime, archive)

    outcome = agent_reading_sandbox.read_version(runtime.agent_version_id)

    assert outcome.status == "failed"
    assert outcome.code == "no_agent"
    assert outcome.retryable is False
    assert outcome.details["prebuild_gate_skipped_sandbox"] is True
    assert sandbox_calls == []
    assert manager.updates
    stored = runtime.preflight_report
    assert stored["verdict"] == "block"
    assert stored["blocks"][0]["code"] == "no_agent"
    assert stored["prebuild_gate"]["archive_inspected"] is True
    assert stored["prebuild_gate"]["verdict"] == "block"

    override_runtime = _runtime(payload_entry="math_utils.py")
    _override_mgr, override_sandbox_calls = _wire_read_version(
        monkeypatch, override_runtime, archive
    )
    recovered = agent_reading_sandbox.read_version(override_runtime.agent_version_id)
    assert recovered.status == "stored"
    assert len(override_sandbox_calls) == 1


def test_run_preflight_scrubs_probe_blocks_and_submitted_secret_values(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_source_connectors",
        lambda *_a, **_kw: ([], [], 3, [], [], []),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._scan_required_env_spec",
        lambda *_a, **_kw: ([], []),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_credential_probe",
        lambda *_a, **_kw: [
            {
                "provider": "livekit",
                "label": "LiveKit",
                "aliases": ["LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"],
                "ok": False,
                "message": "rejected val-lk-key-old with sk-submitted-secret-9999",
            }
        ],
    )

    passed, report = harness_agent_versions._run_preflight(
        SimpleNamespace(id="org-1"),
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            "credential_values": {"OPENAI_API_KEY": "sk-submitted-secret-9999"},
        },
        workspace_id="ws-1",
    )

    assert passed is False
    serialized = json.dumps(report)
    assert "val-lk-key-old" not in serialized
    assert "sk-submitted-secret-9999" not in serialized
    assert report["verdict"] == "block"
    assert report["blocks"][0]["code"] == "credentials_valid"


def test_run_preflight_real_call_blocks_missing_credentials(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_source_connectors",
        lambda *_a, **_kw: ([], [], 2, ["OPENAI_API_KEY"], [], []),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._scan_required_env_spec",
        lambda *_a, **_kw: ([], []),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_credential_probe",
        lambda *_a, **_kw: [],
    )

    passed, report = harness_agent_versions._run_preflight(
        SimpleNamespace(id="org-1"),
        {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            "credential_values": {},
        },
        workspace_id="ws-1",
    )

    assert passed is False
    creds_check = next(c for c in report["checks"] if c["id"] == "credentials_present")
    assert creds_check["status"] == "failed"
    assert report["missing"] == ["OPENAI_API_KEY"]
    assert report["verdict"] == "block"
    assert report["missing_env_prompt"]["required"] == ["OPENAI_API_KEY"]


def test_sanitize_gate_issues_scrubs_probe_fix_suggestion():
    sanitized = harness_agent_versions._sanitize_gate_issues(
        [
            {
                "code": "credentials_valid",
                "message": "bad key val-probe-secret-1",
                "fix_suggestion": "Replace val-probe-secret-1 with valid key",
                "evidence": ["OPENAI_API_KEY", "val-probe-secret-1"],
            }
        ]
    )
    assert len(sanitized) == 1
    serialized = json.dumps(sanitized)
    assert "val-probe-secret-1" not in serialized
    assert sanitized[0]["evidence"] == ["OPENAI_API_KEY"]


def test_save_runtime_prebuild_gate_scrubs_process_secrets(monkeypatch):
    monkeypatch.setenv("AGENTCC_API_KEY", "sk-process-secret-9876")
    runtime = _runtime()
    manager = _FakeRuntimeManager(runtime)
    monkeypatch.setattr(HarnessAgentVersionRuntime, "no_workspace_objects", manager)
    monkeypatch.setattr(
        agent_reading_sandbox.transaction, "atomic", lambda: nullcontext()
    )
    gate = {
        **_no_agent_gate(),
        "verdict": "warn",
        "should_start_sandbox": True,
        "agent_found": True,
        "blocks": [],
        "entrypoints": ["app.py?k=sk-process-secret-9876"],
        "install_command": "pip install --token sk-process-secret-9876",
        "start_command": "python app.py --secret sk-process-secret-9876",
    }

    agent_reading_sandbox._save_runtime_prebuild_gate(runtime, gate)

    serialized = json.dumps(runtime.preflight_report)
    assert "sk-process-secret-9876" not in serialized
    assert "[REDACTED]" in runtime.preflight_report["prebuild_gate"]["start_command"]


@pytest.mark.parametrize(
    ("block_code", "expected_status", "expected_report_status"),
    [
        ("unsupported_runtime", AgentScan.Status.ERROR, "error"),
        ("source_inaccessible", AgentScan.Status.ERROR, "error"),
        ("source_too_large", AgentScan.Status.ERROR, "error"),
        ("security_violation", AgentScan.Status.ERROR, "error"),
        ("subfolder_not_found", AgentScan.Status.ERROR, "error"),
        ("no_agent", AgentScan.Status.NONE, "none"),
    ],
)
def test_scan_source_short_circuits_and_validates_with_agent_scan_serializer(
    monkeypatch, block_code, expected_status, expected_report_status
):
    commit_sha = "b" * 40
    scan = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        status=AgentScan.Status.PENDING,
        source={
            "kind": "github",
            "repository": "acme/demo",
            "ref": "main",
            "commit_sha": commit_sha,
        },
        report=None,
        failure=None,
    )
    finished: list[dict[str, Any]] = []
    sandbox_calls: list[Any] = []

    class _FakeScanManager:
        def select_related(self, *_a: Any, **_kw: Any) -> _FakeScanManager:
            return self

        def get(self, **_kw: Any) -> Any:
            return scan

        def filter(self, *_a: Any, **_kw: Any) -> _FakeScanManager:
            return self

        def update(self, **kwargs: Any) -> int:
            for key, value in kwargs.items():
                setattr(scan, key, value)
            return 1

    monkeypatch.setattr(AgentScan, "no_workspace_objects", _FakeScanManager())
    monkeypatch.setattr(
        agent_reading_sandbox, "require_harness_authoring", lambda _org: None
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "acquire_source_archive",
        lambda *_a, **_kw: (
            _make_tar_gz({"source/main.go": "package main\n"}),
            commit_sha,
        ),
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "detect_source_prebuild_gate",
        lambda *_a, **_kw: {
            **_no_agent_gate(confidence="high"),
            "raw_internal_blob": {"huge": "dropped_by_summary"},
            "blocks": [
                {
                    "code": block_code,
                    "message": f"Blocked with {block_code}.",
                    "fix_suggestion": "Fix the source.",
                    "evidence": ["main.go"],
                }
            ],
        },
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_finish_scan",
        lambda s, status, *, report=None, failure=None: finished.append(
            {"scan": s, "status": status, "report": report, "failure": failure}
        ),
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "run_reading",
        lambda *a, **kw: sandbox_calls.append((a, kw)),
    )

    agent_reading_sandbox.scan_source(scan.id)

    assert sandbox_calls == []
    assert len(finished) == 1
    entry = finished[0]
    assert entry["status"] == expected_status
    report = entry["report"]
    assert report is not None
    assert report["status"] == expected_report_status
    assert report["prebuild_gate_skipped_sandbox"] is True
    assert "raw_internal_blob" not in report["prebuild_gate"]
    if expected_report_status == "error":
        assert report["error"]["code"] == block_code
    else:
        assert report["error"] is None
    check_serializer = AgentScanSerializer(data=report)
    assert check_serializer.is_valid(), check_serializer.errors


def test_check_creation_credentials_forwards_source_analysis_gate_and_envs(monkeypatch):
    gate = {
        "verdict": "warn",
        "should_start_sandbox": True,
        "archive_inspected": True,
        "agent_found": True,
        "framework": "pipecat",
        "framework_version": "0.0.50",
        "entrypoints": ["bot.py"],
        "run_mode": "http",
        "install_command": "pip install -r requirements.txt",
        "install_family": "pip",
        "start_command": "python bot.py",
        "blocks": [],
        "warnings": [
            {
                "code": "missing_lockfile",
                "message": "No lockfile detected.",
                "fix_suggestion": "Add a lockfile.",
                "evidence": [],
            }
        ],
        "info_notes": [],
        "env_vars": {
            "required": ["TAVILY_API_KEY"],
            "optional": ["LOG_LEVEL"],
            "either_or_groups": [["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
            "all_names": [
                "TAVILY_API_KEY",
                "LOG_LEVEL",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
            ],
        },
        "missing_env_prompt": {
            "required": ["TAVILY_API_KEY"],
            "either_or_groups": [["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
            "optional": ["LOG_LEVEL"],
            "missing_required": ["TAVILY_API_KEY"],
            "unsatisfied_groups": [],
        },
    }
    source_analysis = _SourceAnalysis(
        ([], [], 3, ["TAVILY_API_KEY"], [], []),
        prebuild_gate=gate,
        gate_required_envs=["GATE_ONLY_ENV"],
        gate_optional_envs=["LOG_LEVEL"],
        gate_either_or_groups=[["GATE_OPT_A", "GATE_OPT_B"]],
    )
    payload = {
        "source": {"kind": "github", "repository": "acme/pipecat-agent"},
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {
                "OPENAI_API_KEY": "agent_version:OPENAI_API_KEY",
            },
        },
    }
    monkeypatch.setattr(
        "simulate.services.harness_provider._scan_required_env_spec",
        lambda *_a, **_kw: (
            ["TAVILY_API_KEY"],
            [["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
        ),
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider._preflight_credential_probe",
        lambda *_a, **_kw: [],
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        check_creation_credentials(
            SimpleNamespace(id="org-1"),
            payload,
            SubmittedCredentials(
                secret_set=CredentialSet(env={"OPENAI_API_KEY": "sk-test"}),
                provider_secrets={},
            ),
            source_analysis,
            workspace=SimpleNamespace(id="ws-1"),
        )

    assert exc_info.value.code == "agent_preflight_failed"
    assert exc_info.value.status_code == 422
    assert exc_info.value.details is not None
    failed_report = exc_info.value.details["preflight_report"]
    assert "TAVILY_API_KEY" in failed_report["missing"]
    assert "GATE_ONLY_ENV" not in failed_report["missing"]
    assert failed_report["prebuild_gate"]["framework"] == "pipecat"

    with pytest.raises(HostedHarnessError) as missing_choice_exc:
        check_creation_credentials(
            SimpleNamespace(id="org-1"),
            {
                **payload,
                "agent": {
                    "connector": "auto",
                    "config": {},
                    "secret_refs": {
                        "TAVILY_API_KEY": "agent_version:TAVILY_API_KEY",
                    },
                },
            },
            SubmittedCredentials(
                secret_set=CredentialSet(env={"TAVILY_API_KEY": "tvly-test"}),
                provider_secrets={},
            ),
            source_analysis,
            workspace=SimpleNamespace(id="ws-1"),
        )

    assert missing_choice_exc.value.status_code == 422
    assert missing_choice_exc.value.details is not None
    choice_missing = missing_choice_exc.value.details["preflight_report"]["missing"]
    assert "OPENAI_API_KEY" in choice_missing
    assert "ANTHROPIC_API_KEY" in choice_missing
    assert "GATE_OPT_A" not in choice_missing

    payload_full = {
        **payload,
        "agent": {
            "connector": "auto",
            "config": {},
            "secret_refs": {
                "TAVILY_API_KEY": "agent_version:TAVILY_API_KEY",
                "OPENAI_API_KEY": "agent_version:OPENAI_API_KEY",
            },
        },
    }
    ok = check_creation_credentials(
        SimpleNamespace(id="org-1"),
        payload_full,
        SubmittedCredentials(
            secret_set=CredentialSet(
                env={"TAVILY_API_KEY": "tvly-test", "OPENAI_API_KEY": "sk-test"}
            ),
            provider_secrets={},
        ),
        source_analysis,
        workspace=SimpleNamespace(id="ws-1"),
    )

    assert ok.required_variable_names == ["OPENAI_API_KEY", "TAVILY_API_KEY"]
    assert ok.report["credential_choices"][0]["options"] == [
        ["ANTHROPIC_API_KEY"],
        ["OPENAI_API_KEY"],
    ]
    assert ok.report["prebuild_gate"]["framework"] == "pipecat"
    assert ok.report["warnings"][0]["code"] == "missing_lockfile"
    assert ok.report["source_scan"]["gate_required_envs"] == ["GATE_ONLY_ENV"]
    assert ok.report["source_scan"]["gate_either_or_groups"] == [
        ["GATE_OPT_A", "GATE_OPT_B"]
    ]
