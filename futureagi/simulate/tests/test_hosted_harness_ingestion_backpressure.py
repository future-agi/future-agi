"""Unit tests for hosted harness ingestion lock-timeout backpressure and unlocked storage prefetch."""

from __future__ import annotations

import io
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError

from simulate.services.hosted_harness import HostedHarnessError, canonical_digest
from simulate.services.hosted_harness_ingestion import (
    DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS,
    DEFAULT_INGESTION_LOCK_TIMEOUT_MS,
    DEFAULT_INGESTION_STATEMENT_TIMEOUT_MS,
    ingest_artifact,
    ingest_event_batch,
    ingest_manifest,
    ingest_result_receipt,
    is_ingestion_lock_timeout_error,
)
from simulate.views.hosted_harness import HostedHarnessAttemptViewSet


class _FakePgError(Exception):
    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _lock_timeout_operational_error(
    sqlstate: str = "55P03",
    message: str = "canceling statement due to lock timeout",
) -> OperationalError:
    exc = OperationalError(message)
    exc.__cause__ = _FakePgError(message, sqlstate)
    return exc


@pytest.mark.unit
def test_hosted_harness_error_headers_emit_retry_after_for_429_and_503() -> None:
    err_503 = HostedHarnessError(
        "ingestion_busy",
        "Platform is busy",
        status_code=503,
        retryable=True,
        details={"retry_after": 4},
    )
    err_429 = HostedHarnessError(
        "rate_limited",
        "Slow down",
        status_code=429,
        retryable=True,
        details={"retry_after": 7},
    )
    err_400 = HostedHarnessError(
        "bad_request",
        "Invalid",
        status_code=400,
        details={"retry_after": 5},
    )

    err_503_non_retryable = HostedHarnessError(
        "upstream_unavailable",
        "Unavailable",
        status_code=503,
        details={"retry_after": 30},
    )

    assert err_503.headers() == {"Retry-After": "4"}
    assert err_503_non_retryable.headers() == {}
    assert err_429.headers() == {"Retry-After": "7"}
    assert err_400.headers() == {}


@pytest.mark.unit
def test_view_handle_exception_emits_503_and_retry_after_for_error_and_lock_timeout() -> (
    None
):
    view = HostedHarnessAttemptViewSet()

    err = HostedHarnessError(
        "ingestion_busy",
        "Platform is busy",
        status_code=503,
        retryable=True,
        details={"retry_after": 3},
    )
    resp = view.handle_exception(err)
    assert resp.status_code == 503
    assert resp["Retry-After"] == "3"
    assert resp.data["error"] == "ingestion_busy"
    assert resp.data["retryable"] is True

    raw_lock_err = _lock_timeout_operational_error()
    resp_lock = view.handle_exception(raw_lock_err)
    assert resp_lock.status_code == 503
    assert resp_lock["Retry-After"] == str(DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS)
    assert resp_lock.data["error"] == "ingestion_busy"
    assert resp_lock.data["retryable"] is True


@pytest.mark.unit
def test_is_ingestion_lock_timeout_error_detects_pg_codes_and_ignores_other_db_errors() -> (
    None
):
    assert is_ingestion_lock_timeout_error(_lock_timeout_operational_error("55P03"))
    assert is_ingestion_lock_timeout_error(
        _lock_timeout_operational_error(
            "57014", "canceling statement due to statement timeout"
        )
    )
    assert not is_ingestion_lock_timeout_error(
        _lock_timeout_operational_error("08006", "connection closed")
    )


@pytest.mark.unit
def test_ingest_event_batch_applies_local_limits_and_maps_lock_timeout_to_503() -> None:
    recorded_limits: list[tuple[int, int]] = []

    @contextmanager
    def _fake_atomic():
        yield

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        recorded_limits.append((statement_ms, lock_ms))
        yield

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.defer.return_value.get.side_effect = _lock_timeout_operational_error()
    attempt = SimpleNamespace(id=uuid.uuid4(), job_id=uuid.uuid4())

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _fake_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects",
            attempt_qs,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_event_batch(
            attempt, [{"sequence": 1, "event_type": "heartbeat", "payload": {}}]
        )

    assert recorded_limits == [
        (DEFAULT_INGESTION_STATEMENT_TIMEOUT_MS, DEFAULT_INGESTION_LOCK_TIMEOUT_MS)
    ]
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "ingestion_busy"
    assert exc_info.value.retryable is True
    assert exc_info.value.headers() == {
        "Retry-After": str(DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS)
    }


@pytest.mark.unit
def test_ingest_result_receipt_maps_statement_timeout_to_503_retry_after() -> None:
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    attempt = SimpleNamespace(id=attempt_id, job_id=job_id, attempt_number=1)
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": str(uuid.uuid4()),
        "status": "passed",
    }
    body["digest"] = canonical_digest(body)

    @contextmanager
    def _fake_atomic():
        yield

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.get.side_effect = _lock_timeout_operational_error(
        "57014", "canceling statement due to statement timeout"
    )

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _fake_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._prefetch_receipt_artifact_bytes",
            return_value={},
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects",
            attempt_qs,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_result_receipt(attempt, body, repair_existing=True)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "ingestion_busy"
    assert exc_info.value.retryable is True
    assert exc_info.value.headers() == {
        "Retry-After": str(DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS)
    }


@pytest.mark.unit
def test_ingest_artifact_and_manifest_map_lock_timeout_to_503_retry_after() -> None:
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    attempt = SimpleNamespace(id=attempt_id, job_id=job_id, attempt_number=1)

    @contextmanager
    def _fake_atomic():
        yield

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    job_qs = MagicMock()
    job_qs.select_for_update.return_value.defer.return_value.get.side_effect = (
        _lock_timeout_operational_error()
    )

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _fake_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessJob.no_workspace_objects",
            job_qs,
        ),
        pytest.raises(HostedHarnessError) as art_exc,
    ):
        ingest_artifact(
            attempt,
            digest="a" * 64,
            kind="transcript",
            size=10,
            content_type="application/json",
            scenario_key="s1",
            stream=io.BytesIO(b"{}"),
        )

    assert art_exc.value.status_code == 503
    assert art_exc.value.code == "ingestion_busy"
    assert art_exc.value.headers() == {
        "Retry-After": str(DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS)
    }

    manifest_body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "complete": True,
        "entries": [],
    }
    manifest_body["digest"] = canonical_digest(manifest_body)

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.defer.return_value.get.side_effect = _lock_timeout_operational_error()

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _fake_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects",
            attempt_qs,
        ),
        pytest.raises(HostedHarnessError) as manifest_exc,
    ):
        ingest_manifest(attempt, manifest_body)

    assert manifest_exc.value.status_code == 503
    assert manifest_exc.value.code == "ingestion_busy"
    assert manifest_exc.value.headers() == {
        "Retry-After": str(DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS)
    }


@pytest.mark.unit
def test_ingest_result_receipt_prefetches_transcript_outside_row_lock() -> None:
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    scenario_id = uuid.uuid4()
    transcript_sha = "b" * 64
    transcript_key = f"hosted/{job_id}/transcript.json"
    transcript_bytes = json.dumps(
        {"messages": [{"role": "user", "content": "hi"}]}
    ).encode("utf-8")

    job = SimpleNamespace(id=job_id, payload={}, split="eval")
    attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=job,
        attempt_number=1,
        cleanup_verified_at=None,
    )
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": str(scenario_id),
        "status": "passed",
        "call": {
            "started_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-19T00:00:05Z",
            "transcript_artifact": f"sha256:{transcript_sha}",
            "recording_artifacts": [],
        },
    }
    body["digest"] = canonical_digest(body)

    events: list[str] = []
    in_lock = {"active": False}

    @contextmanager
    def _tracking_atomic():
        events.append("lock_enter")
        in_lock["active"] = True
        try:
            yield
        finally:
            in_lock["active"] = False
            events.append("lock_exit")

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    class _FakeResp:
        def read(self) -> bytes:
            return transcript_bytes

        def close(self) -> None:
            pass

        def release_conn(self) -> None:
            pass

    storage_client = MagicMock()

    def _fake_get_object(bucket, key):
        events.append(
            f"get_object:{'locked' if in_lock['active'] else 'unlocked'}:{key}"
        )
        return _FakeResp()

    storage_client.get_object.side_effect = _fake_get_object

    artifact_qs = MagicMock()
    artifact_qs.filter.return_value.values_list.return_value = [
        (transcript_key, "transcript")
    ]

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.get.return_value = attempt

    registration = SimpleNamespace(
        scenario_id=scenario_id,
        scenario_key="s1",
        call_execution=SimpleNamespace(id=uuid.uuid4()),
        job=job,
    )
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value = None
    scenario_qs = MagicMock()
    scenario_qs.select_related.return_value.select_for_update.return_value.get.return_value = registration
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.exists.return_value = False
    receipt_qs.select_for_update.return_value.filter.return_value.first.return_value = (
        None
    )
    receipt_qs.create.return_value = SimpleNamespace(id=uuid.uuid4())

    captured_prefetched: list[dict[str, bytes] | None] = []

    def _fake_apply(
        allocation, rec_body, *, recovered_artifact_ids=None, prefetched_bytes=None
    ):
        assert in_lock["active"] is True
        captured_prefetched.append(dict(prefetched_bytes or {}))

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _tracking_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage_client,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact.no_workspace_objects",
            artifact_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects",
            attempt_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution.no_workspace_objects",
            exec_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessScenario.no_workspace_objects",
            scenario_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt.no_workspace_objects",
            receipt_qs,
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch("simulate.services.hosted_harness_ingestion._assert_receipt_artifacts"),
        patch(
            "simulate.services.hosted_harness_ingestion._apply_receipt_to_call",
            _fake_apply,
        ),
        patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        _, created = ingest_result_receipt(attempt, body, repair_existing=False)

    assert created is True
    assert events == [
        f"get_object:unlocked:{transcript_key}",
        "lock_enter",
        "lock_exit",
    ]
    assert captured_prefetched == [{transcript_key: transcript_bytes}]


@pytest.mark.unit
def test_ingest_result_receipt_skips_storage_prefetch_on_same_digest_retry() -> None:
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    scenario_id = uuid.uuid4()
    job = SimpleNamespace(id=job_id, payload={}, split="eval")
    attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=job,
        attempt_number=1,
        cleanup_verified_at=None,
    )
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": str(scenario_id),
        "status": "passed",
        "call": {
            "started_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-19T00:00:05Z",
            "transcript_artifact": f"sha256:{'c' * 64}",
        },
    }
    body["digest"] = canonical_digest(body)

    @contextmanager
    def _fake_atomic():
        yield

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    existing_receipt = SimpleNamespace(id=uuid.uuid4(), digest=body["digest"])
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.exists.return_value = True
    receipt_qs.select_for_update.return_value.filter.return_value.first.return_value = (
        existing_receipt
    )
    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.get.return_value = attempt
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value = None
    registration = SimpleNamespace(
        scenario_id=scenario_id,
        scenario_key="s1",
        call_execution=None,
        job=job,
    )
    scenario_qs = MagicMock()
    scenario_qs.select_related.return_value.select_for_update.return_value.get.return_value = registration

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.transaction.atomic",
            _fake_atomic,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.local_limits",
            _fake_local_limits,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client"
        ) as get_storage,
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt.no_workspace_objects",
            attempt_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution.no_workspace_objects",
            exec_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessScenario.no_workspace_objects",
            scenario_qs,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt.no_workspace_objects",
            receipt_qs,
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        receipt, created = ingest_result_receipt(attempt, body, repair_existing=False)

    assert receipt is existing_receipt
    assert created is False
    get_storage.assert_not_called()
