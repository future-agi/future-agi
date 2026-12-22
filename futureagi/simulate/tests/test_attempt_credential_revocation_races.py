"""Committed run state as seen by independent database connections."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import TypeVar
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction

from simulate.models import CallExecution, HostedHarnessJob, HostedHarnessReceipt
from simulate.services.hosted_harness import (
    AlreadyLaunched,
    HostedHarnessError,
    register_attempt,
    rerun_calls_in_run,
)
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.tests.test_attempt_credential_revocation import (
    RunCapability,
    _assert_current,
    _authenticated,
    _post_result,
    _receipt,
    _selected,
    _superseded,
    _upload_log,
)
from simulate.tests.test_rerun_calls_in_run import BASE_URL
from simulate.tests.test_rerun_calls_in_run import (
    finished_run_capability as finished_run_capability,
)
from simulate.tests.test_rerun_calls_in_run import workflow as workflow

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("workflow"),
]
T = TypeVar("T")


def _connected(start: Barrier, fn: Callable[[], T]) -> T:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '10s'")
        start.wait(timeout=15)
        return fn()
    finally:
        connections.close_all()


def test_two_concurrent_reruns_reset_once(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, first = finished_run_capability
    selected = _selected(job)
    _assert_current(first.attempt)
    assert not selected.call_execution.snapshots.exists()
    start = Barrier(2)

    def queue() -> str:
        current = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
        try:
            rerun_calls_in_run(current.test_execution, [selected.call_execution_id])
        except HostedHarnessError as exc:
            assert exc.status_code == 409
            return exc.code
        return "queued"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_connected, start, queue) for _ in range(2)]
        outcomes = sorted(f.result(timeout=30) for f in futures)
    assert outcomes == ["queued", "rerun_in_progress"]
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.credentials_revoked_through == 1
    assert selected.call_execution.snapshots.count() == 1


@pytest.mark.parametrize("gateway", [False, True], ids=["register", "launch"])
def test_registration_and_queue_serialize(
    finished_run_capability: RunCapability,  # noqa: F811
    gateway: bool,
) -> None:
    job, first = finished_run_capability
    selected = _selected(job)
    _assert_current(first.attempt)
    start = Barrier(2)

    def mint() -> int:
        try:
            capability = register_attempt(
                job.pk, endpoint_base_url=BASE_URL, resume_launched=gateway
            )
        except AlreadyLaunched as prior:
            assert gateway and prior.attempt == first.attempt
            return 1
        return capability.attempt.attempt_number

    def queue() -> bool:
        current = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
        try:
            rerun_calls_in_run(current.test_execution, [selected.call_execution_id])
        except HostedHarnessError as exc:
            assert (exc.status_code, exc.code) == (409, "rerun_in_progress")
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        registered = pool.submit(_connected, start, mint)
        accepted = pool.submit(_connected, start, queue)
        number = registered.result(timeout=30)
        queued = accepted.result(timeout=30)
    job.refresh_from_db()
    if number == 1:
        assert gateway and queued
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.current_attempt_number == job.credentials_revoked_through == 1
        assert mint() == 2
        job.refresh_from_db()
    else:
        assert number == 2
    assert job.state == HostedHarnessJob.State.PROVISIONING
    assert job.current_attempt_number == 2
    assert job.credentials_revoked_through == (1 if queued else 0)
    assert selected.call_execution.snapshots.count() == int(queued)
    _assert_current(job.attempts.get(attempt_number=2))


def test_a_receipt_committed_first_is_in_the_rerun_snapshot(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, first = finished_run_capability
    selected = _selected(job)
    body = _receipt(
        first.attempt, selected.execution_key, selected.source_scenario.scenario_id
    )
    start, committed = Barrier(2), Event()

    def deliver() -> None:
        with transaction.atomic():
            receipt, created = ingest_result_receipt(
                first.attempt, body, replay_usage=False
            )
            assert created and receipt.digest == body["digest"]
        committed.set()

    def queue() -> None:
        assert committed.wait(timeout=20)
        current = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
        call = CallExecution.no_workspace_objects.get(pk=selected.call_execution_id)
        assert call.duration_seconds == 15
        rerun_calls_in_run(current.test_execution, [call.pk])

    with (
        patch("simulate.services.hosted_harness_ingestion.dispatch_worker_read"),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        delivered = pool.submit(_connected, start, deliver)
        queued = pool.submit(_connected, start, queue)
        delivered.result(timeout=30)
        queued.result(timeout=30)
    call = selected.call_execution
    call.refresh_from_db()
    snap = call.snapshots.get()
    assert snap.status == CallExecution.CallStatus.COMPLETED
    assert snap.duration_seconds == 15
    assert call.status == CallExecution.CallStatus.PENDING
    assert not call.transcripts.exists()


def test_receipt_authenticated_before_queue_commit_is_refused_after_it(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, first = finished_run_capability
    selected = _selected(job)
    call_id = selected.call_execution_id
    body = _receipt(
        first.attempt, selected.execution_key, selected.source_scenario.scenario_id
    )
    with transaction.atomic():
        response = _post_result(first, body)
        assert response.status_code == 200, response.data
        assert response.data == {"accepted": True, "duplicate": False}
        transaction.set_rollback(True)
    start, checked, queued = Barrier(2), Event(), Event()

    def deliver() -> None:
        current = _authenticated(first)
        checked.set()
        assert queued.wait(timeout=20)
        with transaction.atomic(), _superseded():
            ingest_result_receipt(current, body)

    def queue() -> None:
        assert checked.wait(timeout=20)
        current = HostedHarnessJob.no_workspace_objects.get(pk=job.pk)
        rerun_calls_in_run(current.test_execution, [call_id])
        queued.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(_connected, start, deliver)
        writer = pool.submit(_connected, start, queue)
        writer.result(timeout=30)
        delivery.result(timeout=30)
    job.refresh_from_db()
    assert job.current_stage == "queued" and job.credentials_revoked_through == 1
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
    call = CallExecution.no_workspace_objects.get(pk=call_id)
    assert call.status == CallExecution.CallStatus.PENDING
    assert call.duration_seconds is None
    assert not call.transcripts.exists()


def test_artifact_upload_spanning_queue_commit_publishes_nothing(
    finished_run_capability: RunCapability,  # noqa: F811
) -> None:
    job, first = finished_run_capability
    call_id = _selected(job).call_execution_id
    data = b"attempt log"
    start, storing, queued = Barrier(2), Event(), Event()

    def put_object(**kwargs: object) -> None:
        assert kwargs["length"] == len(data)
        storing.set()
        assert queued.wait(timeout=20)

    def upload() -> None:
        with _superseded():
            _upload_log(first.attempt, data)

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client"
    ) as storage:
        client = storage.return_value
        with transaction.atomic():
            _upload_log(first.attempt, data)
            job.refresh_from_db()
            assert job.artifacts.get().size == job.uploaded_artifact_bytes == len(data)
            transaction.set_rollback(True)
        client.put_object.reset_mock()
        client.remove_object.reset_mock()
        client.put_object.side_effect = put_object
        with ThreadPoolExecutor(max_workers=1) as pool:
            delivery = pool.submit(_connected, start, upload)
            start.wait(timeout=15)
            try:
                assert storing.wait(timeout=20)
                rerun_calls_in_run(job.test_execution, [call_id])
            finally:
                queued.set()
            delivery.result(timeout=30)
        client.put_object.assert_called_once()
        staged_key = client.put_object.call_args.kwargs["object_name"]
        assert "/.staging/" in staged_key
        client.remove_object.assert_called_once()
        assert client.remove_object.call_args.kwargs["object_name"] == staged_key
    job.refresh_from_db()
    assert job.current_stage == "queued" and job.credentials_revoked_through == 1
    assert not job.artifacts.exists()
    assert job.uploaded_artifact_bytes == 0
