"""Unit tests for async session execution and live diagnostics streaming in agent readings."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from simulate.services import agent_reading_sandbox
from simulate.services.agent_reading_sandbox import (
    ENTRYPOINT,
    READ_ARGS,
    READING_SESSION,
    ReadingProgress,
    SandboxRun,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import (
    SandboxCommand,
    SandboxCommandLogs,
    SandboxCommandRequest,
    SandboxNotFoundError,
    SandboxProviderError,
)
from simulate.tests.e2b_commands import E2BBackedSandbox


class _AsyncReadingProcess:
    def __init__(
        self,
        *,
        polls: list[SandboxCommand | BaseException],
        logs: list[str | BaseException],
        on_poll: Callable[[int], None] | None = None,
    ) -> None:
        self._polls = list(polls)
        self._logs = list(logs)
        self._on_poll = on_poll
        self.poll_count = 0
        self.log_reads = 0
        self.created_sessions: list[str] = []
        self.deleted_sessions: list[str] = []
        self.started_requests: list[tuple[str, SandboxCommandRequest]] = []
        self.exec_calls: list[str] = []

    def exec(self, command: str, **_kwargs: Any) -> SimpleNamespace:
        self.exec_calls.append(command)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, session_id: str) -> None:
        self.created_sessions.append(session_id)

    def execute_session_command(
        self, session_id: str, request: SandboxCommandRequest
    ) -> SandboxCommand:
        self.started_requests.append((session_id, request))
        return SandboxCommand(cmd_id="cmd-reading-1", status="running")

    def get_session_command(
        self, session_id: str, command_id: str, **_kwargs: Any
    ) -> SandboxCommand:
        assert session_id == READING_SESSION
        assert command_id == "cmd-reading-1"
        index = self.poll_count
        self.poll_count += 1
        if self._on_poll is not None:
            self._on_poll(index)
        item = self._polls[min(index, len(self._polls) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item

    def get_session_command_logs(
        self, session_id: str, command_id: str, **_kwargs: Any
    ) -> SandboxCommandLogs:
        assert session_id == READING_SESSION
        assert command_id == "cmd-reading-1"
        index = self.log_reads
        self.log_reads += 1
        item = self._logs[min(index, len(self._logs) - 1)]
        if isinstance(item, BaseException):
            raise item
        return SandboxCommandLogs(output=item)

    def delete_session(self, session_id: str) -> None:
        self.deleted_sessions.append(session_id)


class _AsyncReadingSandbox:
    def __init__(self, process: Any, *, sandbox_id: str = "sbx-reading-live") -> None:
        self.id = sandbox_id
        self.uploads: dict[str, bytes] = {}
        self.fs = SimpleNamespace(upload_file=self._upload)
        self.process = process

    def _upload(self, body: bytes, path: str) -> None:
        self.uploads[path] = body


class _FakeProvider:
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 60

    def __init__(self, sandbox: Any) -> None:
        self.sandbox = sandbox
        self.deleted = False

    def create(self, _spec: Any, timeout: int) -> Any:
        del timeout
        return self.sandbox

    def delete(self, _sandbox: Any, **_kwargs: Any) -> None:
        self.deleted = True


def _patch_fast_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    sandbox: Any,
    *,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> dict[str, bool]:
    state = {"cleaned": False}

    @contextmanager
    def _fake_sandbox(*_args: Any, **_kwargs: Any):
        try:
            yield agent_reading_sandbox._ReadyReadingSandbox(
                sandbox=sandbox,
                env=env or {"AGENTCC_API_KEY": "secret-token-xyz"},
                timeout_seconds=timeout,
                secrets_material={},
            )
        finally:
            state["cleaned"] = True

    monkeypatch.setattr(agent_reading_sandbox, "_sandbox", _fake_sandbox)
    return state


def test_run_reading_streams_live_progress_before_completion_and_flushes_final(
    monkeypatch: pytest.MonkeyPatch,
):
    now = [100.0]
    monkeypatch.setattr(agent_reading_sandbox.time, "monotonic", lambda: now[0])

    def _advance(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(agent_reading_sandbox.time, "sleep", _advance)
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 2.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 5.0
    )

    events: list[ReadingProgress] = []
    seen_before_exit: list[int] = []

    def _on_poll(index: int) -> None:
        if index == 5:
            # Right before the finished poll returns, live snapshots must already
            # have been persisted.
            seen_before_exit.append(len(events))

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=0, status="finished"),
        ],
        logs=[
            "",
            "[step 1] cloning source\n",
            # Poll 4 (t=108s, 6s after poll 1) checks logs after interval; unchanged -> must not re-flush.
            "[step 1] cloning source\n",
            # Final read after exit.
            "[step 1] cloning source\n[step 2] reading finished\n",
        ],
        on_poll=_on_poll,
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)

    collected_runs: list[SandboxRun] = []

    def _collect(run: SandboxRun) -> SandboxRun:
        collected_runs.append(run)
        return run

    result = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-live"},
        args=READ_ARGS,
        labels={"futureagi.reading": "agent"},
        collect=_collect,
        on_progress=events.append,
    )

    assert process.created_sessions == [READING_SESSION]
    assert len(process.started_requests) == 1
    session_id, req = process.started_requests[0]
    assert session_id == READING_SESSION
    assert req.run_async is True
    assert req.suppress_input_echo is True
    assert ENTRYPOINT in req.command
    assert READ_ARGS in req.command
    assert process.deleted_sessions == [READING_SESSION]
    assert state["cleaned"] is True

    # Live updates were flushed during execution (initial empty start + first
    # non-empty chunk), without duplicating unchanged output, followed by final.
    assert seen_before_exit == [2]
    assert [
        (event.command_status, event.exit_code, event.finished_at is None, event.output)
        for event in events
    ] == [
        ("running", None, True, ""),
        ("running", None, True, "[step 1] cloning source\n"),
        ("finished", 0, False, "[step 1] cloning source\n[step 2] reading finished\n"),
    ]
    assert result.exit_code == 0
    assert result.full_output == "[step 1] cloning source\n[step 2] reading finished\n"
    assert len(collected_runs) == 1


def test_runtime_progress_saver_persists_live_and_final_failed_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    persisted_calls: list[dict[str, Any]] = []
    saved_runtime_meta: list[tuple[Any, dict[str, Any] | None]] = []

    def _fake_persist(**kwargs: Any) -> dict[str, Any]:
        persisted_calls.append(kwargs)
        return {
            "object_key": f"harness-diagnostics/{kwargs['organization_id']}/connect/{kwargs['resource_id']}.json.gz",
            "sha256": f"sha-{len(persisted_calls)}",
            "command_status": kwargs["command_status"],
            "exit_code": kwargs["exit_code"],
        }

    monkeypatch.setattr(
        agent_reading_sandbox, "persist_ephemeral_diagnostics", _fake_persist
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_save_runtime_diagnostics",
        lambda runtime_id, meta: saved_runtime_meta.append((runtime_id, meta)),
    )

    runtime = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        agent_version_id=uuid4(),
    )
    mid_run_saved_counts: list[int] = []

    def _on_poll(index: int) -> None:
        if index == 1:
            mid_run_saved_counts.append(len(saved_runtime_meta))

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=78, status="finished"),
        ],
        logs=[
            "[step 1] inspecting entrypoint\n",
            "[step 1] inspecting entrypoint\nFatal error: missing agent\n",
        ],
        on_poll=_on_poll,
    )
    sandbox = _AsyncReadingSandbox(process)
    _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)

    run = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-fail"},
        args=READ_ARGS,
        labels={},
        collect=lambda completed: completed,
        on_progress=agent_reading_sandbox._runtime_progress_saver(runtime),
    )

    assert run.exit_code == 78
    assert mid_run_saved_counts == [1]
    assert len(persisted_calls) == 2
    assert persisted_calls[0]["scope"] == "connect"
    assert persisted_calls[0]["command_status"] == "running"
    assert persisted_calls[0]["exit_code"] is None
    assert persisted_calls[0]["finished_at"] is None
    assert persisted_calls[0]["entrypoint_log"] == "[step 1] inspecting entrypoint\n"
    assert persisted_calls[1]["command_status"] == "failed"
    assert persisted_calls[1]["exit_code"] == 78
    assert persisted_calls[1]["finished_at"] is not None
    assert "Fatal error: missing agent" in persisted_calls[1]["entrypoint_log"]
    assert [meta["sha256"] for _, meta in saved_runtime_meta] == ["sha-1", "sha-2"]


def test_run_reading_timeout_flushes_logs_cleans_up_and_raises_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
):
    now = [200.0]
    monkeypatch.setattr(agent_reading_sandbox.time, "monotonic", lambda: now[0])

    def _advance(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(agent_reading_sandbox.time, "sleep", _advance)
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 5.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 5.0
    )

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
        ],
        logs=[
            "[step 1] reading files\n",
            "[step 1] reading files\n[step 2] still waiting on model\n",
        ],
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=4)
    events: list[ReadingProgress] = []

    with pytest.raises(HostedHarnessError) as exc_info:
        agent_reading_sandbox.run_reading(
            b"archive",
            {"job_id": "job-timeout"},
            args=READ_ARGS,
            labels={},
            collect=lambda completed: completed,
            on_progress=events.append,
        )

    assert exc_info.value.code == "agent_reading_timed_out"
    assert exc_info.value.status_code == 504
    assert exc_info.value.retryable is True
    assert process.deleted_sessions == [READING_SESSION]
    assert state["cleaned"] is True
    assert [e.command_status for e in events] == ["running", "timed_out"]
    assert events[-1].finished_at is not None
    assert events[-1].exit_code is None
    assert "[step 2] still waiting on model" in events[-1].output


def test_run_reading_provider_error_flushes_captured_logs_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxProviderError("E2B command disappeared without an exit marker"),
        ],
        logs=[
            "[step 1] partial output before crash\n",
            # Simulate log endpoint also failing when sandbox vanishes: must keep
            # last captured output rather than wiping it.
            SandboxProviderError("sandbox unavailable"),
        ],
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)
    events: list[ReadingProgress] = []

    with pytest.raises(SandboxProviderError, match="disappeared"):
        agent_reading_sandbox.run_reading(
            b"archive",
            {"job_id": "job-crash"},
            args=READ_ARGS,
            labels={},
            collect=lambda completed: completed,
            on_progress=events.append,
        )

    assert process.deleted_sessions == [READING_SESSION]
    assert state["cleaned"] is True
    assert [e.command_status for e in events] == ["running", "failed"]
    assert events[-1].finished_at is not None
    assert events[-1].output == "[step 1] partial output before crash\n"


def test_run_reading_is_fail_open_when_live_log_read_or_progress_callback_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=0, status="finished"),
        ],
        logs=[
            RuntimeError("transient log endpoint glitch"),
            "[step 1] recovered\n",
            "[step 1] recovered\n[step 2] done\n",
        ],
    )
    sandbox = _AsyncReadingSandbox(process)
    _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)

    received: list[ReadingProgress] = []

    def _flaky_progress(progress: ReadingProgress) -> None:
        received.append(progress)
        if len(received) == 1:
            raise RuntimeError("transient S3 error")

    run = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-flaky"},
        args=READ_ARGS,
        labels={},
        collect=lambda completed: completed,
        on_progress=_flaky_progress,
    )

    assert run.exit_code == 0
    assert run.full_output == "[step 1] recovered\n[step 2] done\n"
    assert received[-1].command_status == "finished"
    assert received[-1].exit_code == 0


def test_run_reading_falls_back_to_sync_exec_for_minimal_process_stubs(
    monkeypatch: pytest.MonkeyPatch,
):
    sandbox = SimpleNamespace(
        id="sbx-sync-stub",
        process=SimpleNamespace(
            exec=lambda *_a, **_kw: SimpleNamespace(exit_code=0, result="sync output\n")
        ),
    )
    _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)
    events: list[ReadingProgress] = []

    run = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-sync"},
        args=READ_ARGS,
        labels={},
        collect=lambda completed: completed,
        on_progress=events.append,
    )

    assert run.exit_code == 0
    assert run.full_output == "sync output\n"
    assert len(events) == 1
    assert events[0].command_status == "finished"
    assert events[0].exit_code == 0
    assert events[0].output == "sync output\n"


@pytest.mark.django_db
def test_e2b_async_reading_preserves_handler_isolation_and_unbuffered_python(
    monkeypatch: pytest.MonkeyPatch, settings
):
    # The reading's model calls go through the platform's endpoint on a run token.
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_platform_simulator_material",
        lambda **_kw: {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_API_KEY": "harness-virtual-key",
        },
    )
    monkeypatch.setattr(agent_reading_sandbox, "_alk_source_overlay", lambda: None)

    inner = SimpleNamespace(
        id="e2b-reading-1",
        fs=SimpleNamespace(upload_file=lambda _body, _path: None),
        process=SimpleNamespace(
            exec=lambda _cmd, **_kw: SimpleNamespace(exit_code=0, result="")
        ),
    )
    provider = _FakeProvider(E2BBackedSandbox(inner))
    provider.name = "e2b"
    provider.max_egress_domains = None
    monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

    run = agent_reading_sandbox.run_reading(
        b"source",
        {"job_id": "job-e2b"},
        args=READ_ARGS,
        labels={},
        collect=lambda completed: completed,
        organization_id="org-e2b",
    )

    assert run.exit_code == 0
    assert provider.deleted is True
    [reading_env] = provider.sandbox.envs(ENTRYPOINT)
    assert reading_env["ALK_HANDLER_ISOLATION"] == "namespace"
    assert reading_env["PYTHONUNBUFFERED"] == "1"
    assert len(provider.sandbox.all_envs()) == 2


def test_persist_reading_diagnostics_preserves_exit_status_and_redaction_secrets(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        agent_reading_sandbox,
        "persist_ephemeral_diagnostics",
        lambda **kwargs: captured.append(kwargs) or {"object_key": "k", "sha256": "s"},
    )

    run = SandboxRun(
        exit_code=1,
        output="tail",
        sandbox_id="sbx-1",
        sandbox=object(),
        full_output="full-log-body",
        secret_values=("secret-1",),
    )
    meta = agent_reading_sandbox._persist_reading_diagnostics(
        run,
        scope="scan",
        organization_id="org-1",
        resource_id="scan-1",
    )

    assert meta == {"object_key": "k", "sha256": "s"}
    assert len(captured) == 1
    assert captured[0]["scope"] == "scan"
    assert captured[0]["command_status"] == "failed"
    assert captured[0]["exit_code"] == 1
    assert captured[0]["entrypoint_log"] == "full-log-body"
    assert captured[0]["secret_values"] == ("secret-1",)


def test_run_reading_recovers_from_transient_status_poll_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxProviderError("502 Bad Gateway"),
            RuntimeError("connection reset"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxProviderError("503 Service Unavailable"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=0, status="finished"),
        ],
        logs=[
            "[step 1] started\n",
            "[step 1] started\n[step 2] resumed\n",
            "[step 1] started\n[step 2] resumed\n[step 3] done\n",
        ],
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)
    events: list[ReadingProgress] = []

    run = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-transient"},
        args=READ_ARGS,
        labels={},
        collect=lambda completed: completed,
        on_progress=events.append,
    )

    assert run.exit_code == 0
    assert run.full_output == "[step 1] started\n[step 2] resumed\n[step 3] done\n"
    assert process.deleted_sessions == [READING_SESSION]
    assert state["cleaned"] is True
    assert [e.command_status for e in events] == ["running", "running", "finished"]


def test_run_reading_aborts_after_max_consecutive_poll_errors_and_sandbox_not_found(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )
    monkeypatch.setattr(agent_reading_sandbox, "_MAX_CONSECUTIVE_POLL_ERRORS", 3)

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxProviderError("502 Bad Gateway"),
            SandboxProviderError("502 Bad Gateway"),
            SandboxProviderError("502 Bad Gateway"),
        ],
        logs=["[step 1] before outage\n"],
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)
    events: list[ReadingProgress] = []

    with pytest.raises(SandboxProviderError, match="502 Bad Gateway"):
        agent_reading_sandbox.run_reading(
            b"archive",
            {"job_id": "job-outage"},
            args=READ_ARGS,
            labels={},
            collect=lambda completed: completed,
            on_progress=events.append,
        )

    assert process.poll_count == 4
    assert state["cleaned"] is True
    assert [e.command_status for e in events] == ["running", "failed"]
    assert events[-1].output == "[step 1] before outage\n"

    # SandboxNotFoundError aborts immediately on the first failure without retrying.
    gone_process = _AsyncReadingProcess(
        polls=[SandboxNotFoundError("sandbox deleted")],
        logs=[""],
    )
    gone_sandbox = _AsyncReadingSandbox(gone_process)
    _patch_fast_sandbox(monkeypatch, gone_sandbox, timeout=60)

    with pytest.raises(SandboxNotFoundError):
        agent_reading_sandbox.run_reading(
            b"archive",
            {"job_id": "job-gone"},
            args=READ_ARGS,
            labels={},
            collect=lambda completed: completed,
        )

    assert gone_process.poll_count == 1


def test_diagnostics_recorder_retries_terminal_capture_in_collect_when_final_flush_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    calls: list[dict[str, Any]] = []
    saved: list[dict[str, Any] | None] = []

    def _flaky_persist(**kwargs: Any) -> dict[str, Any] | None:
        calls.append(kwargs)
        # Call 1 (running): succeeds. Call 2 (final flush on exit): transient S3 failure.
        # Call 3 (ensure_final in collect): succeeds with terminal metadata.
        if len(calls) == 2:
            return None
        return {
            "object_key": "harness-diagnostics/org/connect/ver.json.gz",
            "sha256": f"sha-{len(calls)}",
            "command_status": kwargs["command_status"],
            "exit_code": kwargs["exit_code"],
        }

    monkeypatch.setattr(
        agent_reading_sandbox, "persist_ephemeral_diagnostics", _flaky_persist
    )

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=0, status="finished"),
        ],
        logs=[
            "[step 1] reading\n",
            "[step 1] reading\n[step 2] complete\n",
        ],
    )
    sandbox = _AsyncReadingSandbox(process)
    _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)

    recorder = agent_reading_sandbox._DiagnosticsRecorder(
        scope="connect",
        organization_id="org-1",
        resource_id="ver-1",
        save_meta=saved.append,
    )

    def _collect(run: SandboxRun) -> SandboxRun:
        recorder.ensure_final(run)
        return run

    result = agent_reading_sandbox.run_reading(
        b"archive",
        {"job_id": "job-retry-final"},
        args=READ_ARGS,
        labels={},
        collect=_collect,
        on_progress=recorder.on_progress,
    )

    assert result.exit_code == 0
    assert recorder.terminal_saved is True
    assert len(calls) == 3
    assert [c["command_status"] for c in calls] == ["running", "finished", "finished"]
    assert recorder.meta is not None
    assert recorder.meta["command_status"] == "finished"
    assert recorder.meta["exit_code"] == 0
    assert saved[-1] == recorder.meta


def test_run_reading_cancellation_flushes_cached_output_without_remote_log_rpc(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(agent_reading_sandbox, "_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        agent_reading_sandbox, "_LIVE_DIAGNOSTICS_INTERVAL_SECONDS", 0.0
    )

    class _Cancelled(BaseException):
        pass

    process = _AsyncReadingProcess(
        polls=[
            SandboxCommand(cmd_id="cmd-reading-1", exit_code=None, status="running"),
            _Cancelled("cancelled"),
        ],
        logs=["[step 1] cached output\n"],
    )
    sandbox = _AsyncReadingSandbox(process)
    state = _patch_fast_sandbox(monkeypatch, sandbox, timeout=60)
    events: list[ReadingProgress] = []

    with pytest.raises(_Cancelled):
        agent_reading_sandbox.run_reading(
            b"archive",
            {"job_id": "job-cancel"},
            args=READ_ARGS,
            labels={},
            collect=lambda completed: completed,
            on_progress=events.append,
        )

    # Exactly 1 remote log read happened (during the running poll), NOT a second
    # blocking RPC during cancellation cleanup.
    assert process.log_reads == 1
    assert state["cleaned"] is True
    assert [e.command_status for e in events] == ["running", "failed"]
    assert events[-1].output == "[step 1] cached output\n"
