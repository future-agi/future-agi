"""Reviewing earlier attempts of hosted reruns."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Event
from typing import Any
from uuid import uuid4

import pytest
from django.core.management import CommandError, call_command
from django.db import connection, connections

from accounts.models import Organization
from simulate.models import CallExecution, CallExecutionSnapshot, HostedHarnessJob
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.tests.test_hosted_harness_channels import _payload
from simulate.tests.test_rerun_calls_in_run import BASE_URL
from simulate.tests.test_rerun_calls_in_run import (
    finished_run as finished_run,  # pytest fixture
)

pytestmark = pytest.mark.django_db
State = HostedHarnessJob.State


def _run(*args: str) -> list[str]:
    out = StringIO()
    call_command("backfill_harness_credential_cutoffs", *args, stdout=out)
    return out.getvalue().splitlines()


def _saved_job(
    org: Organization, state: str, *, number: int = 1, marker: object = None
) -> HostedHarnessJob:
    job, _ = create_hosted_job(org, _payload(), idempotency_key=uuid4().hex)
    for _i in range(number):
        register_attempt(job.pk, endpoint_base_url=BASE_URL)
    job.refresh_from_db()
    job.state = state
    if marker is not None:
        job.payload["metadata"]["attempt_cycle_start"] = marker
    job.save(update_fields=["state", "payload"])
    return job


def _cutoff(job: HostedHarnessJob) -> int:
    job.refresh_from_db()
    return job.credentials_revoked_through


def test_waiting_jobs_are_counted_before_any_change(organization: Organization) -> None:
    queued = _saved_job(organization, State.QUEUED, number=2)
    received = _saved_job(organization, State.RECEIVED)
    assert _run() == [
        "DRY RUN",
        "R1=2 R2=0 R3=0 would_change=2",
        "live_closed=0 waiting_open=2",
    ]
    assert (_cutoff(queued), _cutoff(received)) == (0, 0)
    assert _run("--apply") == [
        "APPLY",
        "R1=2 R2=0 R3=0 changed=2",
        "live_closed=0 waiting_open=0",
    ]
    assert (_cutoff(queued), _cutoff(received)) == (2, 1)
    assert "R1=2 R2=0 R3=0 changed=0" in _run("--apply")


def test_apply_keeps_a_higher_cutoff(organization: Organization) -> None:
    job = _saved_job(organization, State.QUEUED)
    job.credentials_revoked_through = 2
    job.save(update_fields=["credentials_revoked_through"])
    assert "R1=1 R2=0 R3=0 changed=0" in _run("--apply")
    assert _cutoff(job) == 2


def test_only_job_local_evidence_counts(
    organization: Organization,
    finished_run: HostedHarnessJob,  # noqa: F811
) -> None:
    finished_run.state = State.FAILED
    finished_run.payload["metadata"]["attempt_cycle_start"] = 2
    finished_run.save(update_fields=["state", "payload"])
    call = CallExecution.no_workspace_objects.filter(
        test_execution_id=finished_run.test_execution_id
    ).earliest("id")
    CallExecutionSnapshot.no_workspace_objects.create(
        call_execution=call, rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL
    )
    resumed = _saved_job(organization, State.CANCELED, marker=2)
    resumed.payload["metadata"]["design"] = {"resume_from": str(resumed.pk)}
    resumed.save(update_fields=["payload"])
    inherited = _saved_job(organization, State.FAILED, marker=2)
    inherited.environment = resumed
    inherited.payload["metadata"] = resumed.payload["metadata"].copy()
    inherited.save(update_fields=["environment", "payload"])

    lines = _run()
    assert f"R3 job={inherited.pk} attempt=1" in lines
    assert len([line for line in lines if line.startswith("R3 job=")]) == 1
    assert any(line.startswith("R1=0 R2=2 R3=1 ") for line in lines)
    jobs = (finished_run, resumed, inherited)
    assert [_cutoff(job) for job in jobs] == [0, 0, 0]
    lines = _run("--apply")
    assert f"R3 job={inherited.pk} attempt=1" in lines
    assert "R1=0 R2=2 R3=1 changed=3" in lines
    assert "live_closed=0 waiting_open=0" in lines
    assert [_cutoff(job) for job in jobs] == [1, 1, 1]


@pytest.mark.parametrize("recent_eval_only", [True, False])
def test_snapshot_evidence_needs_a_more_recent_call_rerun(
    finished_run: HostedHarnessJob,  # noqa: F811
    recent_eval_only: bool,
) -> None:
    job = finished_run
    job.state = State.FAILED
    job.payload["metadata"]["attempt_cycle_start"] = 2
    job.save(update_fields=["payload", "state"])
    call = CallExecution.no_workspace_objects.filter(
        test_execution_id=job.test_execution_id
    ).earliest("id")
    kinds = CallExecutionSnapshot.RerunType
    snap = CallExecutionSnapshot.no_workspace_objects.create(
        call_execution=call,
        rerun_type=kinds.EVAL_ONLY if recent_eval_only else kinds.CALL_AND_EVAL,
    )
    if not recent_eval_only:
        CallExecutionSnapshot.no_workspace_objects.filter(pk=snap.pk).update(
            snapshot_timestamp=job.attempts.get().created_at - timedelta(seconds=1)
        )
    assert f"R3 job={job.pk} attempt=1" in _run()
    assert _cutoff(job) == 0


def test_other_cycles_stay_open(organization: Organization) -> None:
    jobs = [
        _saved_job(organization, state, marker=2)
        for state in (State.RETRY_WAIT, State.RUNNING, State.PARKED, State.PROVISIONING)
    ]
    jobs.append(_saved_job(organization, State.RECEIVED, number=0))
    for marker in (None, "custom-label", [], True, 100):
        jobs.append(_saved_job(organization, State.FAILED, marker=marker))
    assert _run("--apply") == [
        "APPLY",
        "R1=0 R2=0 R3=0 changed=0",
        "live_closed=0 waiting_open=0",
    ]
    assert all(_cutoff(job) == 0 for job in jobs)


def test_audit_reports_a_closed_live_job_without_reopening_it(
    organization: Organization,
) -> None:
    job = _saved_job(organization, State.RUNNING)
    job.credentials_revoked_through = job.current_attempt_number
    job.save(update_fields=["credentials_revoked_through"])
    assert "live_closed=1 waiting_open=0" in _run()
    out = StringIO()
    with pytest.raises(CommandError):
        call_command("backfill_harness_credential_cutoffs", "--apply", stdout=out)
    assert "live_closed=1 waiting_open=0" in out.getvalue().splitlines()
    assert _cutoff(job) == 1


@pytest.mark.django_db(transaction=True)
def test_backfill_skips_a_job_registered_during_review(
    organization: Organization,
) -> None:
    job = _saved_job(organization, State.QUEUED)
    assert "R1=1 R2=0 R3=0 would_change=1" in _run()
    enumerated, registered = Event(), Event()

    def before_locked_read(
        execute: Callable[..., object], sql: str, params: Any, many: bool, context: Any
    ) -> object:
        if HostedHarnessJob._meta.db_table in sql and "FOR UPDATE" in sql:
            enumerated.set()
            assert registered.wait(timeout=15)
        return execute(sql, params, many, context)

    def apply() -> list[str]:
        try:
            with connection.execute_wrapper(before_locked_read):
                return _run("--apply")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        done = pool.submit(apply)
        try:
            assert enumerated.wait(timeout=15)
            current = register_attempt(job.pk, endpoint_base_url=BASE_URL).attempt
        finally:
            registered.set()
        assert done.result(timeout=30) == [
            "APPLY",
            "R1=0 R2=0 R3=0 changed=0",
            "live_closed=0 waiting_open=0",
        ]
    assert _cutoff(job) == 0
    assert job.current_attempt_number == current.attempt_number == 2
