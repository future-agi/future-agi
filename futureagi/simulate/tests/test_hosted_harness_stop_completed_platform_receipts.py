from __future__ import annotations

import time
import uuid

import pytest

from simulate.models import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.services.hosted_harness import (
    STOPPED_WITH_RESULTS_MISSING,
    executions_without_result,
    record_cleanup,
    request_cancellation,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_hosted_harness_gateway import (
    _Daytona,
    _deliver_terminal,
    _delivered_run,
)


def _platform_receipt(attempt, key: str, code: str) -> None:
    """The platform's own receipt for a call whose result it never stored."""
    execution = HostedHarnessExecution.no_workspace_objects.get(
        job_id=attempt.job_id, execution_key=key
    )
    failure = {"domain": "platform_sync", "stage": "running", "code": code}
    HostedHarnessReceipt.no_workspace_objects.create(
        job_id=attempt.job_id,
        attempt=attempt,
        scenario=execution.source_scenario,
        execution=execution,
        attempt_number=attempt.attempt_number,
        digest=f"sha256:{uuid.uuid4().hex * 2}",
        status="failed",
        body={"failure": failure},
    )


@pytest.mark.django_db
def test_platform_receipt_settles_a_call_only_when_asked(organization):
    attempt = _delivered_run(organization, "settle-flag", receipts=1)
    attempt.job.refresh_from_db()
    _platform_receipt(attempt, "scenario-2:0", "result_not_received")

    # A retry still reruns the interrupted call.
    assert executions_without_result(attempt.job, attempt.attempt_number) == [
        "scenario-2:0"
    ]
    assert (
        executions_without_result(
            attempt.job, attempt.attempt_number, platform_receipts_settle=True
        )
        == []
    )


@pytest.mark.django_db
@pytest.mark.parametrize("code", ["result_not_received", "sandbox_lost"])
def test_stop_on_a_completed_run_honours_only_the_result_not_received_receipt(
    organization, code
):
    attempt = _delivered_run(organization, f"stop-platform-{code}", receipts=1)
    _platform_receipt(attempt, "scenario-2:0", code)
    _deliver_terminal(attempt, "completed")
    request_cancellation(attempt.job, "user_canceled")

    job = record_cleanup(
        attempt.id,
        provider_ref=str(attempt.provider_ref),
        verified_absent=True,
        details={"provider": "test"},
    )

    attempt.refresh_from_db()
    if code == "result_not_received":
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert attempt.terminal_stage == "completed"
        return
    # Any other platform failure is still a call without its result.
    assert job.state == HostedHarnessJob.State.CANCELED
    assert attempt.terminal_reason == STOPPED_WITH_RESULTS_MISSING


@pytest.mark.django_db
def test_stop_seal_wait_does_not_spin_on_a_result_not_received_receipt(
    organization, monkeypatch, settings
):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    attempt = _delivered_run(organization, "stop-platform-wait", receipts=1)
    _platform_receipt(attempt, "scenario-2:0", "result_not_received")
    _deliver_terminal(attempt, "completed")
    clock = {"t": 0.0}

    def sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    # The guest has already exited: only its results are waited on here.
    gateway.client.sandbox.process.command_exit_code = 0
    monkeypatch.setattr(
        gateway, "_recover_offline_delivery", lambda _attempt, **_kwargs: False
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda stopped, **_kwargs: record_cleanup(
            stopped.id, provider_ref=str(stopped.provider_ref), verified_absent=True
        ),
    )

    ended = gateway.cancel(attempt.job, reason="user_canceled", await_seal=True)

    assert ended.state == HostedHarnessJob.State.COMPLETED
    # No seal window was waited out.
    assert clock["t"] == 0
