from __future__ import annotations

from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload
from simulate.tests.test_hosted_harness_gateway import _Daytona, _Process


@pytest.fixture(autouse=True)
def _no_conversation_runtime(monkeypatch):
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, _base_url: None,
    )


@pytest.fixture(autouse=True)
def _platform_simulator_environment(settings, monkeypatch):
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")


class _RefusingProcess(_Process):
    def execute_session_command(self, session_id, request):
        raise HostedHarnessError(
            "dispatch_refused", "refused", status_code=422, retryable=False
        )


class _FlakyDeleteDaytona(_Daytona):
    """A provider whose first deletes fail, then succeed."""

    def __init__(self, failures: int):
        super().__init__()
        self.sandbox.process = _RefusingProcess()
        self.failures = failures
        self.delete_calls = 0

    def delete(self, sandbox, **kwargs):
        self.delete_calls += 1
        if self.delete_calls <= self.failures:
            raise RuntimeError("provider delete failed")
        super().delete(sandbox, **kwargs)


def _gateway(client) -> HostedHarnessGateway:
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    return gateway


def _job(organization, key):
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    return job


def _launch(gateway, job):
    with patch(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        return_value=(b"archive", ""),
    ):
        return gateway.launch(job, endpoint_base_url="https://platform.example.com")


@pytest.mark.django_db
def test_refused_launch_whose_first_delete_fails_still_removes_the_sandbox(
    organization,
):
    client = _FlakyDeleteDaytona(failures=1)
    job = _job(organization, "refused-delete-retried")

    attempt = _launch(_gateway(client), job)

    attempt.refresh_from_db()
    job.refresh_from_db()
    assert client.deleted is True
    assert client.delete_calls == 2
    assert attempt.cleanup_verified_at is not None
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.attempts.count() == 1


@pytest.mark.django_db
def test_replayed_launch_after_a_refusal_finishes_cleanup_without_a_retry(
    organization,
):
    client = _FlakyDeleteDaytona(failures=2)
    job = _job(organization, "refused-launch-replayed")
    gateway = _gateway(client)

    with pytest.raises(RuntimeError, match="provider delete failed"):
        _launch(gateway, job)
    assert client.deleted is False

    attempt = _launch(gateway, job)

    attempt.refresh_from_db()
    job.refresh_from_db()
    assert client.deleted is True
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.cleanup_verified_at is not None
    assert job.state == HostedHarnessJob.State.FAILED
    assert job.attempts.count() == 1
