"""Unit tests for authoring retry guards against budget timeouts and refusals."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessAttempt
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    record_cleanup,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _authoring_budget_exhausted,
    _has_authoring_timeout_marker,
    _has_non_retryable_authoring_marker,
    _should_stop_authoring_retry,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload
from simulate.tests.test_hosted_harness_gateway import (
    _Daytona,
    _isolate_platform_simulator_environment,  # noqa: F401
    _no_conversation_runtime,  # noqa: F401
)

_GATEWAY = "simulate.services.hosted_harness_gateway"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("sealing refused: bundle_secret_material_detected: foo.py:1", True),
        ("error: bundle_secret_file_forbidden (.env)", True),
        ("generated_runtime_secret_material_detected in runtime.py", True),
        ("automatic run stopped: environment failed", True),
        ("No world was saved.", True),
        ("\x01bundle_secret_material_detected: agent/config.py:4", True),
        ("transient websocket disconnect during model turn", False),
        ("", False),
        (None, False),
    ],
)
def test_has_non_retryable_authoring_marker(output, expected):
    assert _has_non_retryable_authoring_marker(output) is expected


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("hit ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", True),
        ("authoring_timed_out after budget", True),
        ("build_timed_out", True),
        ("\x01authoring_timed_out", True),
        ("Killed", False),
        ("", False),
        (None, False),
    ],
)
def test_has_authoring_timeout_marker(output, expected):
    assert _has_authoring_timeout_marker(output) is expected


@pytest.mark.parametrize(
    ("elapsed", "max_duration", "exit_code", "output", "expected"),
    [
        (3600.0, 3600, 1, "stopped", True),
        (3720.5, 3600, 137, "", True),
        (120.0, 3600, 124, "", True),
        (45.0, 3600, 1, "hit ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", True),
        (45.0, 3600, 1, "authoring_timed_out after budget", True),
        (45.0, 3600, 1, "build_timed_out", True),
        (45.0, 3600, 1, "transient model session drop", False),
        (None, 3600, 1, "transient model session drop", False),
        (3599.9, 3600, 1, "transient model session drop", False),
    ],
)
def test_authoring_budget_exhausted(elapsed, max_duration, exit_code, output, expected):
    assert (
        _authoring_budget_exhausted(
            elapsed_seconds=elapsed,
            max_duration_seconds=max_duration,
            exit_code=exit_code,
            output=output,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("exit_code", "output", "elapsed", "expected"),
    [
        # Deterministic refusals must stop retries immediately.
        (1, "bundle_secret_material_detected: config.py:12", 120.0, True),
        (78, "runtime validation failed", 30.0, True),
        (1, "No world was saved.", 90.0, True),
        # Exhausting the authoring time cap must stop retries immediately.
        (1, "process terminated", 3600.0, True),
        (124, "", 60.0, True),
        # Early transient session drops remain retryable.
        (1, "transient model session drop", 45.0, False),
        (137, "killed by remote transport reset", 120.0, False),
    ],
)
def test_should_stop_authoring_retry(exit_code, output, elapsed, expected):
    assert (
        _should_stop_authoring_retry(
            exit_code,
            output,
            elapsed_seconds=elapsed,
            max_duration_seconds=3600,
        )
        is expected
    )


@pytest.mark.django_db
def test_reconcile_backdated_first_build_exit_137_stays_guest_crashed_and_retried(
    organization, settings, monkeypatch
):
    """A late infrastructure crash (e.g. exit 137 at 90 min) in a first build must not
    be misclassified as an authoring time limit based on attempt age."""
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["retry"] = {
        "retryable_domains": ["infrastructure"],
        "max_infrastructure_attempts": 3,
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="reconcile-late-137"
    )
    assert job.environment_id is None

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured: dict[str, bool] = {}

    def _fake_delete(current, *, retry_pending=False, force=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            current.id,
            provider_ref=str(current.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    with patch(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    # Backdate attempt age past ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS (90 min > 60 min).
    HostedHarnessAttempt.objects.filter(pk=attempt.pk).update(
        created_at=timezone.now() - timedelta(minutes=90)
    )
    attempt.refresh_from_db()

    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 137, "logs": "Killed"},
    )

    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["domain"] == "infrastructure"
    assert attempt.terminal_failure["code"] == "guest_crashed"
    assert captured["retry_pending"] is True


@pytest.mark.django_db
def test_reconcile_first_build_explicit_timeout_marker_marks_build_timed_out(
    organization, settings, monkeypatch
):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    payload["retry"] = {
        "retryable_domains": ["infrastructure"],
        "max_infrastructure_attempts": 3,
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="reconcile-authoring-timeout-marker"
    )
    assert job.environment_id is None

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    captured: dict[str, bool] = {}

    def _fake_delete(current, *, retry_pending=False, force=False):
        captured["retry_pending"] = retry_pending
        return record_cleanup(
            current.id,
            provider_ref=str(current.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        )

    monkeypatch.setattr(gateway, "_delete_and_record", _fake_delete)
    with patch(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 1, "logs": "authoring_timed_out: budget reached"},
    )

    gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["domain"] == "environment"
    assert attempt.terminal_failure["stage"] == "generating_environment"
    assert attempt.terminal_failure["code"] == "build_timed_out"
    assert captured["retry_pending"] is False


@pytest.mark.parametrize(
    ("authoring_output", "expected_execs"),
    [
        ("sealing refused: bundle_secret_material_detected: config.py:4", 1),
        ("transient model session drop", 3),
    ],
)
def test_author_loop_stops_on_sealing_refusal_and_retries_transient_drop(
    settings, monkeypatch, authoring_output, expected_execs
):
    settings.ALK_HOSTED_AUTHORING_ATTEMPTS = 3
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600

    authoring_execs = 0

    class _LoopProcess:
        def exec(self, command: str, **_kwargs):
            nonlocal authoring_execs
            if "fi.alk.harness.authoring_entrypoint" in command:
                authoring_execs += 1
                return SimpleNamespace(exit_code=1, result=authoring_output)
            if "find /work/authoring" in command:
                return SimpleNamespace(exit_code=0, result="0")
            return SimpleNamespace(exit_code=0, result="")

    class _LoopSandbox:
        def __init__(self) -> None:
            self.id = "sbx-author-loop"
            self.fs = SimpleNamespace(upload_file=lambda *_a, **_k: None)
            self.process = _LoopProcess()
            self.deleted = False

        def delete(self) -> None:
            self.deleted = True

    sandbox = _LoopSandbox()
    client = SimpleNamespace(
        name="e2b",
        max_egress_domains=None,
        create_timeout_seconds=300,
        create=lambda *_a, **_k: sandbox,
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client

    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        payload=payload,
        metadata={},
        scenario_count=3,
    )

    monkeypatch.setattr(f"{_GATEWAY}._mark_stage", lambda *_a, **_k: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire",
        lambda *_a, **_k: (b"archive", ""),
    )
    monkeypatch.setattr(f"{_GATEWAY}._save_launch_payload", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions.stamp_built_commit",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._provider_import_authoring_material",
        lambda *_a, **_k: (None, None),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._require_scoped_model_sandbox_env",
        lambda *_a, **_k: ({"ALK_HARNESS_MODEL": "gemini-3.7-flash"}, None, None),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._authoring_egress_domains",
        lambda *_a, **_k: {"example.com"},
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._validate_resolved_egress_domains",
        lambda domains, **_k: set(domains),
    )
    monkeypatch.setattr(f"{_GATEWAY}._simulation_mark", lambda *_a, **_k: ({}, False))
    monkeypatch.setattr(f"{_GATEWAY}.authored_contract_data", lambda *_a, **_k: None)
    monkeypatch.setattr(
        f"{_GATEWAY}._revoke_sandbox_credentials", lambda *_a, **_k: None
    )

    with pytest.raises(HostedHarnessError) as exc_info:
        gateway.author(job)

    assert exc_info.value.code == "authoring_failed"
    assert exc_info.value.retryable is False
    assert authoring_execs == expected_execs
    assert sandbox.deleted is True
