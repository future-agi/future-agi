"""A selected call's old receipt is history until the rerun seals it again."""

from types import SimpleNamespace

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessExecution, HostedHarnessReceipt
from simulate.services import harness_run_report, hosted_harness_gateway
from simulate.services.hosted_harness import (
    project_terminal_job_onto_run,
    register_attempt,
    rerun_calls_in_run,
    update_execution_counts,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.run_outcome import outcome_fields, receipt_outcome_counts
from simulate.tests.test_rerun_calls_in_run import (
    BASE_URL,
    finished_run,  # noqa: F401 -- pytest fixture
    workflow,  # noqa: F401 -- pytest fixture
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def queued_rerun(finished_run, workflow):  # noqa: F811 -- imported pytest fixtures
    run = finished_run
    rows = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run).order_by(
            "execution_key"
        )
    )
    for row in rows:
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            attempt=run.attempts.get(),
            attempt_number=1,
            execution=row,
            scenario=row.source_scenario,
            digest="sha256:" + "a" * 64,
            status="passed",
            body={},
        )
    update_execution_counts(run)
    return rerun_calls_in_run(run.test_execution, [rows[0].call_execution_id]), rows


def test_queueing_rerun_stops_counting_selected_result(queued_rerun):
    run, _ = queued_rerun
    run.refresh_from_db()
    assert (run.completed_count, run.test_execution.completed_calls) == (1, 1)


@pytest.mark.parametrize(
    ("failure_domain", "expected", "scored"),
    [(None, "cancelled", 1), ("infrastructure", "errored", 1), ("agent", "failed", 2)],
)
def test_terminal_rerun_without_replacement_counts_selected_call_once(
    queued_rerun, failure_domain, expected, scored
):
    run, _ = queued_rerun
    # A scheduling failure ends the rerun while its attempt number is still unchanged.
    if failure_domain != "infrastructure":
        register_attempt(run.id, endpoint_base_url=BASE_URL)
        run.refresh_from_db()
    run.state = run.State.FAILED if failure_domain else run.State.CANCELED
    run.failure = {"domain": failure_domain} if failure_domain else None
    run.terminal_at = timezone.now()
    run.save(update_fields=["state", "failure", "terminal_at"])
    project_terminal_job_onto_run(run, run.terminal_at)
    run.refresh_from_db()

    tally = receipt_outcome_counts([run.id])[run.id]
    assert tally["by_status"] == {"passed": 1, expected: 1}
    fields = outcome_fields(
        status=run.test_execution.status, receipts=tally, calls=None
    )
    assert fields["scored"] == scored


def test_stopping_a_queued_rerun_cancels_it_and_only_its_open_call(queued_rerun):
    run, rows = queued_rerun

    stopped = HostedHarnessGateway(require_provider=False).cancel(
        run, reason="user_canceled"
    )

    assert stopped.state == run.State.CANCELED
    calls = [row.call_execution for row in rows]
    for call in calls:
        call.refresh_from_db()
    assert [call.status for call in calls] == [
        calls[0].CallStatus.CANCELLED,
        calls[1].CallStatus.COMPLETED,
    ]


def test_current_rerun_receipt_takes_precedence_over_failed_call(queued_rerun):
    run, rows = queued_rerun
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    run.refresh_from_db()
    HostedHarnessReceipt.no_workspace_objects.filter(execution=rows[0]).update(
        attempt=attempt,
        attempt_number=attempt.attempt_number,
        status="errored",
        body={"failure": {"domain": "agent"}},
    )
    selected = rows[0].call_execution
    selected.status = selected.CallStatus.FAILED
    selected.save(update_fields=["status"])

    tally = receipt_outcome_counts((), jobs=[run])[run.id]
    assert tally["by_status"] == {"passed": 1, "failed": 1}


def test_report_keeps_only_unselected_old_result_until_replacement(
    queued_rerun, monkeypatch
):
    run, rows = queued_rerun
    keys = [row.source_scenario.scenario_key for row in rows]
    suite = SimpleNamespace(
        manifest={"scenarios": [{"key": k, "path": k, "origin": "base"} for k in keys]},
        personas=[{"scenario_key": k} for k in keys],
        parent_id=None,
        parent=None,
    )
    monkeypatch.setattr(harness_run_report, "_visible", lambda *args: suite)
    monkeypatch.setattr(
        harness_run_report,
        "held_composition",
        lambda _: {"environment": [], "binding": {"mode": "direct"}},
    )
    manifest = {
        "suite": {"digest": "synthetic"},
        "selection": {"scenario_keys": keys, "trials": 1},
    }

    def outcomes():
        report = harness_run_report.run_report(run, run, manifest)
        return [scenario["trials"] for scenario in report["scenarios"]]

    # The selected call still has a grade, but its receipt is from the old attempt.
    selected = rows[0].call_execution
    selected.refresh_from_db()
    selected.status = selected.CallStatus.COMPLETED
    selected.call_metadata = {
        **selected.call_metadata,
        "harness_outcome_status": "passed",
    }
    selected.save(update_fields=["status", "call_metadata"])
    unselected = rows[1].call_execution
    unselected.call_metadata = {
        **unselected.call_metadata,
        "harness_outcome_status": "passed",
    }
    unselected.save(update_fields=["call_metadata"])
    assert outcomes() == [[None], ["passed"]]
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    run.refresh_from_db()
    assert outcomes() == [[None], ["passed"]]
    HostedHarnessReceipt.no_workspace_objects.filter(execution=rows[0]).update(
        attempt=attempt, attempt_number=attempt.attempt_number, status="failed"
    )
    selected.refresh_from_db()
    selected.status = selected.CallStatus.COMPLETED
    selected.call_metadata = {
        **selected.call_metadata,
        "harness_outcome_status": "failed",
    }
    selected.save(update_fields=["status", "call_metadata"])
    assert outcomes() == [["failed"], ["passed"]]


def test_stop_waits_for_selected_replacement_receipt(
    queued_rerun, monkeypatch, settings
):
    run, rows = queued_rerun
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    settings.HARNESS_CANCEL_SEAL_SECONDS = 10
    elapsed = []

    def seal(seconds):
        elapsed.append(seconds)
        HostedHarnessReceipt.no_workspace_objects.filter(execution=rows[0]).update(
            attempt=attempt, attempt_number=attempt.attempt_number
        )

    monkeypatch.setattr(hosted_harness_gateway.time, "monotonic", lambda: sum(elapsed))
    monkeypatch.setattr(hosted_harness_gateway.time, "sleep", seal)
    gateway = object.__new__(hosted_harness_gateway.HostedHarnessGateway)
    gateway._await_guest_seal(attempt)
    assert elapsed == [hosted_harness_gateway._CANCEL_SEAL_POLL_SECONDS]
