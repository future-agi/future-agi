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
    _attach_late_media_artifact,
    _prefetch_receipt_artifact_bytes,
    _select_and_read_hosted_tool_trace,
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
    assert int(resp_lock["Retry-After"]) >= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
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
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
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
    assert (
        int(exc_info.value.headers()["Retry-After"])
        >= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
    )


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
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._prefetch_receipt_artifact_bytes",
            return_value={},
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_result_receipt(attempt, body, repair_existing=True)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "ingestion_busy"
    assert exc_info.value.retryable is True
    assert (
        int(exc_info.value.headers()["Retry-After"])
        >= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
    )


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
            "simulate.services.hosted_harness_ingestion.HostedHarnessJob",
            SimpleNamespace(no_workspace_objects=job_qs),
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
    assert (
        int(art_exc.value.headers()["Retry-After"])
        >= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
    )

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
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        pytest.raises(HostedHarnessError) as manifest_exc,
    ):
        ingest_manifest(attempt, manifest_body)

    assert manifest_exc.value.status_code == 503
    assert manifest_exc.value.code == "ingestion_busy"
    assert (
        int(manifest_exc.value.headers()["Retry-After"])
        >= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
    )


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
    artifact_qs.filter.return_value.order_by.return_value.values_list.return_value.first.return_value = None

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
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
            SimpleNamespace(no_workspace_objects=artifact_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessScenario",
            SimpleNamespace(no_workspace_objects=scenario_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=None,
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_receipt_artifacts"),
        patch(
            "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
            return_value=(None, False),
        ),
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
    exec_qs.select_related.return_value.filter.return_value.first.return_value = None
    exec_qs.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value = None
    registration = SimpleNamespace(
        scenario_id=scenario_id,
        scenario_key="s1",
        call_execution=None,
        job=job,
    )
    scenario_qs = MagicMock()
    scenario_qs.select_related.return_value.filter.return_value.first.return_value = (
        registration
    )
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
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessScenario",
            SimpleNamespace(no_workspace_objects=scenario_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        receipt, created = ingest_result_receipt(attempt, body, repair_existing=False)

    assert receipt is existing_receipt
    assert created is False
    get_storage.assert_not_called()


@pytest.mark.unit
def test_ingestion_busy_retry_after_includes_bounded_jitter() -> None:
    from simulate.services.hosted_harness_ingestion import (
        DEFAULT_INGESTION_BUSY_RETRY_AFTER_JITTER_SECONDS,
        ingestion_busy_error,
    )

    seen: set[int] = set()
    for _ in range(32):
        err = ingestion_busy_error()
        retry_after = int(err.headers()["Retry-After"])
        assert (
            DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
            <= retry_after
            <= DEFAULT_INGESTION_BUSY_RETRY_AFTER_SECONDS
            + DEFAULT_INGESTION_BUSY_RETRY_AFTER_JITTER_SECONDS
        )
        seen.add(retry_after)
    assert len(seen) >= 2


@pytest.mark.unit
def test_repeated_statement_timeout_alerts_and_caps_retries_for_same_attempt_scenario(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from simulate.services.hosted_harness_ingestion import (
        DEFAULT_INGESTION_STATEMENT_TIMEOUT_MAX_RETRIES,
        _bounded_ingestion_transaction,
        _reset_statement_timeout_tracker,
    )

    _reset_statement_timeout_tracker()
    attempt_id = uuid.uuid4()
    scenario_key = "s-heavy"

    @contextmanager
    def _fake_atomic():
        yield

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    stmt_err = _lock_timeout_operational_error(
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
        caplog.at_level("WARNING"),
    ):
        for _ in range(DEFAULT_INGESTION_STATEMENT_TIMEOUT_MAX_RETRIES - 1):
            with pytest.raises(HostedHarnessError) as exc_info:
                with _bounded_ingestion_transaction(
                    kind="result_receipt",
                    attempt_id=attempt_id,
                    scenario_key=scenario_key,
                ):
                    raise stmt_err
            assert exc_info.value.status_code == 503
            assert exc_info.value.retryable is True
            assert "Retry-After" in exc_info.value.headers()

        # Unrelated ingestion kinds for the same attempt must not share one counter.
        for other_kind in ("event_batch", "manifest", "artifact_upload_check"):
            with pytest.raises(HostedHarnessError) as other_exc:
                with _bounded_ingestion_transaction(
                    kind=other_kind,
                    attempt_id=attempt_id,
                ):
                    raise stmt_err
            assert other_exc.value.status_code == 503
            assert other_exc.value.retryable is True
            assert "Retry-After" in other_exc.value.headers()

        with pytest.raises(HostedHarnessError) as cap_exc:
            with _bounded_ingestion_transaction(
                kind="result_receipt",
                attempt_id=attempt_id,
                scenario_key=scenario_key,
            ):
                raise stmt_err

    assert cap_exc.value.status_code == 503
    assert cap_exc.value.code == "ingestion_statement_timeout"
    assert cap_exc.value.retryable is True
    assert "Retry-After" in cap_exc.value.headers()
    assert any(
        "statement timeout retry cap exceeded" in rec.getMessage()
        and rec.levelname == "ERROR"
        for rec in caplog.records
    )


@pytest.mark.unit
def test_prefetch_runs_only_after_current_attempt_check_and_fetches_newest_per_kind_with_rerun_start() -> (
    None
):
    from datetime import UTC, datetime, timedelta

    from simulate.services.hosted_harness_ingestion import (
        _prefetch_receipt_artifact_bytes,
    )

    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    superseded_attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=SimpleNamespace(
            id=job_id, current_attempt_number=2, credentials_revoked_through=0
        ),
        attempt_number=1,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": str(uuid.uuid4()),
        "status": "passed",
        "call": {
            "started_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-19T00:00:05Z",
            "transcript_artifact": f"sha256:{'a' * 64}",
        },
    }
    body["digest"] = canonical_digest(body)

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client"
        ) as get_storage,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_result_receipt(superseded_attempt, body, repair_existing=True)

    assert exc_info.value.code == "attempt_superseded"
    get_storage.assert_not_called()

    # Now verify _prefetch_receipt_artifact_bytes fetches ONLY newest per kind
    # and applies rerun_start to tool_trace.
    rerun_ts = datetime(2026, 12, 19, 1, 0, 0, tzinfo=UTC)
    newest_keys = {
        "tool_trace": "hosted/job/trace-new.jsonl",
        "visual_timeline": "hosted/job/timeline-new.json",
        "cua_guards": "hosted/job/guards-new.json",
    }
    seen_filters: list[dict] = []

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    class _FakeArtifactQS:
        def __init__(self, filters: dict | None = None):
            self._filters = dict(filters or {})

        def filter(self, **kwargs):
            merged = {**self._filters, **kwargs}
            seen_filters.append(merged)
            return _FakeArtifactQS(merged)

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kwargs):
            if "sha256__in" in self._filters:
                return _FakeValuesList([("hosted/job/transcript.json", "transcript")])
            kind = self._filters.get("kind")
            if kind in newest_keys:
                return _FakeValuesList([newest_keys[kind]])
            return _FakeValuesList([])

        def first(self):
            kind = self._filters.get("kind")
            return newest_keys.get(kind)

    fetched_keys: list[str] = []

    def _fake_read_bytes(key: str) -> bytes:
        fetched_keys.append(key)
        return b"{}"

    active_attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=SimpleNamespace(
            id=job_id, current_attempt_number=2, credentials_revoked_through=0
        ),
        attempt_number=2,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
            SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=rerun_ts,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
            return_value=(None, False),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._read_storage_object_bytes",
            side_effect=_fake_read_bytes,
        ),
    ):
        result = _prefetch_receipt_artifact_bytes(active_attempt, body)

    assert set(fetched_keys) == {
        "hosted/job/transcript.json",
        "hosted/job/trace-new.jsonl",
        "hosted/job/timeline-new.json",
        "hosted/job/guards-new.json",
    }
    assert set(result.keys()) == set(fetched_keys)
    assert any(
        f.get("kind") == "tool_trace" and f.get("created_at__gte") == rerun_ts
        for f in seen_filters
    )


@pytest.mark.unit
def test_locked_apply_path_latest_tool_trace_performs_zero_storage_reads_when_prefetched() -> (
    None
):
    from simulate.services.hosted_harness_ingestion import (
        _select_and_read_hosted_tool_trace,
    )

    trace_key = "hosted/job/latest-trace.jsonl"
    trace_bytes = (
        json.dumps({"name": "lookup_order", "at": 100.0, "ok": True}) + "\n"
    ).encode("utf-8")
    latest_art = SimpleNamespace(
        id=uuid.uuid4(),
        kind="tool_trace",
        object_key=trace_key,
        sha256="d" * 64,
        size=len(trace_bytes),
    )

    art_qs = MagicMock()
    art_qs.filter.return_value = art_qs
    art_qs.order_by.return_value.last.return_value = latest_art

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
            return_value=(None, False),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
            SimpleNamespace(no_workspace_objects=art_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client"
        ) as get_storage,
    ):
        selected, calls = _select_and_read_hosted_tool_trace(
            SimpleNamespace(id=uuid.uuid4()),
            "s1",
            None,
            str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
            prefetched_bytes={trace_key: trace_bytes},
        )

    assert selected is latest_art
    assert calls is not None and len(calls) == 1
    assert calls[0]["name"] == "lookup_order"
    get_storage.assert_not_called()


@pytest.mark.unit
def test_locked_receipt_path_performs_zero_storage_reads_inside_lock() -> None:
    """End-to-end locked receipt path: prefetch runs before lock, and reading
    prefetched tool trace inside the lock performs zero storage reads."""
    from simulate.services.hosted_harness_ingestion import (
        _select_and_read_hosted_tool_trace,
    )

    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    scenario_id = uuid.uuid4()
    trace_key = "hosted/job/s1-tool-trace.jsonl"
    trace_bytes = (
        json.dumps({"name": "lookup_order", "at": 100.0, "ok": True}) + "\n"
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
            "recording_artifacts": [],
        },
    }
    body["digest"] = canonical_digest(body)

    in_lock = {"active": False}
    storage_calls_in_lock: list[str] = []

    @contextmanager
    def _tracking_atomic():
        in_lock["active"] = True
        try:
            yield
        finally:
            in_lock["active"] = False

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    class _FakeResp:
        def read(self) -> bytes:
            return trace_bytes

        def close(self) -> None:
            pass

        def release_conn(self) -> None:
            pass

    storage_client = MagicMock()

    def _fake_get_object(_bucket, key):
        if in_lock["active"]:
            storage_calls_in_lock.append(key)
        return _FakeResp()

    storage_client.get_object.side_effect = _fake_get_object

    latest_art = SimpleNamespace(
        id=uuid.uuid4(),
        kind="tool_trace",
        object_key=trace_key,
        sha256="e" * 64,
        size=len(trace_bytes),
    )

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    class _FakeArtifactQS:
        def __init__(self, filters: dict | None = None):
            self._filters = dict(filters or {})

        def filter(self, **kwargs):
            return _FakeArtifactQS({**self._filters, **kwargs})

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kwargs):
            if self._filters.get("kind") == "tool_trace":
                return _FakeValuesList([trace_key])
            return _FakeValuesList([])

        def last(self):
            return latest_art if self._filters.get("kind") == "tool_trace" else None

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

    tool_calls_observed: list = []

    def _apply_using_real_tool_trace_reader(
        allocation, rec_body, *, recovered_artifact_ids=None, prefetched_bytes=None
    ):
        assert in_lock["active"] is True
        _selected, calls = _select_and_read_hosted_tool_trace(
            job,
            rec_body["scenario_key"],
            None,
            str(allocation.call_execution.id),
            attempt_id=str(attempt_id),
            prefetched_bytes=prefetched_bytes,
        )
        tool_calls_observed.append(calls)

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
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
            SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessScenario",
            SimpleNamespace(no_workspace_objects=scenario_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=None,
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_receipt_artifacts"),
        patch(
            "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
            return_value=(None, False),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._apply_receipt_to_call",
            _apply_using_real_tool_trace_reader,
        ),
        patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        _, created = ingest_result_receipt(attempt, body, repair_existing=False)

    assert created is True
    assert storage_calls_in_lock == []
    assert len(tool_calls_observed) == 1
    assert tool_calls_observed[0][0]["name"] == "lookup_order"


@pytest.mark.unit
def test_prefetch_resolves_manifest_tool_trace_digest_without_storage_io_in_lock():
    """Manifest-pinned tool_trace digests are prefetched before the DB lock."""
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    manifest_digest = "a" * 64
    manifest_key = f"harness/{job_id}/manifest_trace.json"
    trace_payload = (
        json.dumps(
            {
                "call_execution_id": "call-1",
                "name": "lookup_policy",
                "args": {},
                "ts": 1.0,
            }
        )
        + "\n"
    ).encode("utf-8")

    manifest_artifact = SimpleNamespace(
        sha256=manifest_digest,
        object_key=manifest_key,
        kind="tool_trace",
        scenario_key="other-shared-key",
    )
    manifest_body = {
        "entries": [
            {
                "kind": "tool_trace",
                "scenario_key": "s1",
                "artifact_id": f"sha256:{manifest_digest}",
            }
        ]
    }

    in_lock = False
    storage_calls_in_lock: list[str] = []

    class _FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def close(self) -> None:
            pass

        def release_conn(self) -> None:
            pass

    storage_client = MagicMock()

    def _get_object(_bucket, object_name):
        if in_lock:
            storage_calls_in_lock.append(object_name)
        assert object_name == manifest_key
        return _FakeResp(trace_payload)

    storage_client.get_object.side_effect = _get_object

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    class _FakeArtifactQS:
        def __init__(self, filters=None):
            self._filters = dict(filters or {})

        def filter(self, **kwargs):
            return _FakeArtifactQS({**self._filters, **kwargs})

        def order_by(self, *args):
            return self

        def values_list(self, *fields, flat=False):
            return _FakeValuesList([])

        def first(self):
            if self._filters.get("sha256") == manifest_digest:
                return manifest_artifact
            return None

    manifest_qs = MagicMock()
    manifest_qs.filter.return_value = manifest_qs
    manifest_qs.order_by.return_value = manifest_qs
    manifest_qs.values_list.return_value.first.return_value = manifest_body

    job = SimpleNamespace(id=job_id)
    attempt = SimpleNamespace(id=attempt_id, job_id=job_id, job=job)
    body = {
        "scenario_key": "s1",
        "attempt_id": str(attempt_id),
        "call": {},
    }

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage_client,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
            SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessManifest",
            SimpleNamespace(no_workspace_objects=manifest_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._rerun_started_at",
            return_value=None,
        ),
    ):
        prefetched = _prefetch_receipt_artifact_bytes(attempt, body)
        assert manifest_key in prefetched

        in_lock = True
        try:
            selected_art, calls = _select_and_read_hosted_tool_trace(
                job,
                "s1",
                base_time=0.0,
                call_execution_id="call-1",
                attempt_id=str(attempt_id),
                prefetched_bytes=prefetched,
            )
        finally:
            in_lock = False

    assert storage_calls_in_lock == []
    assert selected_art is manifest_artifact
    assert calls is not None and calls[0]["name"] == "lookup_policy"


@pytest.mark.unit
def test_same_digest_modality_repair_prefetches_before_lock():
    """Same-digest redelivery needing modality repair prefetches before acquiring locks."""
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    scenario_id = str(uuid.uuid4())
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": scenario_id,
        "status": "passed",
        "call": {
            "started_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-19T00:00:05Z",
        },
    }
    raw_digest = canonical_digest(body)
    body["digest"] = raw_digest
    job = SimpleNamespace(id=job_id, payload={})
    attempt = SimpleNamespace(id=attempt_id, job_id=job_id, job=job, attempt_number=1)
    call_exec = SimpleNamespace(simulation_call_type="chat", call_metadata={})
    allocation = SimpleNamespace(
        job=job,
        execution_key="s1",
        source_scenario=SimpleNamespace(scenario_id=scenario_id),
        call_execution=call_exec,
    )
    existing_receipt = SimpleNamespace(digest=raw_digest, attempt_number=1)

    events: list[str] = []
    seen_prefetched: list[dict[str, bytes]] = []

    @contextmanager
    def _tracking_atomic(*args, **kwargs):
        events.append("lock_enter")
        try:
            yield
        finally:
            events.append("lock_exit")

    @contextmanager
    def _fake_local_limits(*args, **kwargs):
        yield

    def _fake_prefetch(*args, **kwargs):
        events.append("prefetch")
        return {"harness/key.json": b"{}"}

    def _fake_apply(alloc, b, *, recovered_artifact_ids=None, prefetched_bytes=None):
        events.append("apply")
        seen_prefetched.append(dict(prefetched_bytes or {}))

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.get.return_value = attempt
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.filter.return_value.first.return_value = (
        allocation
    )
    exec_qs.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value = allocation
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.exists.return_value = True
    receipt_qs.select_for_update.return_value.filter.return_value.first.return_value = (
        existing_receipt
    )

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
            "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=attempt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch("simulate.services.hosted_harness_ingestion._assert_body_binding"),
        patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
        patch("simulate.services.hosted_harness_ingestion._assert_receipt_artifacts"),
        patch(
            "simulate.services.hosted_harness_ingestion._receipt_needs_modality_repair",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._prefetch_receipt_artifact_bytes",
            side_effect=_fake_prefetch,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._apply_receipt_to_call",
            side_effect=_fake_apply,
        ),
        patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
        patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
    ):
        receipt_out, created = ingest_result_receipt(
            attempt, body, repair_existing=False
        )

    assert created is False
    assert receipt_out is existing_receipt
    assert events.index("prefetch") < events.index("lock_enter")
    assert seen_prefetched == [{"harness/key.json": b"{}"}]


@pytest.mark.unit
def test_attach_late_media_artifact_forwards_prefetched_bytes_to_apply():
    """Late media attachment passes prefetched bytes into _apply_receipt_to_call."""
    job = SimpleNamespace(id=uuid.uuid4())
    attempt = SimpleNamespace(id=uuid.uuid4(), job_id=job.id, job=job)
    artifact = SimpleNamespace(
        kind="transcript",
        scenario_key="s1",
        sha256="b" * 64,
        object_key="harness/late_transcript.json",
    )
    allocation = SimpleNamespace(
        job=job,
        execution_key="s1",
        call_execution=SimpleNamespace(call_metadata={}),
    )
    receipt = SimpleNamespace(body={"scenario_key": "s1", "call": {}})
    prefetched = {"harness/late_transcript.json": b'[{"role": "user", "text": "hi"}]'}

    exec_qs = MagicMock()
    exec_qs.select_related.return_value.filter.return_value.first.return_value = (
        allocation
    )
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.first.return_value = receipt

    captured: list[dict[str, bytes] | None] = []

    def _capture_apply(
        alloc, body, *, recovered_artifact_ids=None, prefetched_bytes=None
    ):
        captured.append(
            dict(prefetched_bytes) if prefetched_bytes is not None else None
        )

    with (
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._apply_receipt_to_call",
            side_effect=_capture_apply,
        ),
        patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
    ):
        _attach_late_media_artifact(attempt, job, artifact, prefetched_bytes=prefetched)

    assert captured == [prefetched]


@pytest.mark.unit
def test_prefetch_skips_sibling_tool_traces_when_own_trace_exists_and_filters_size_gt_0() -> (
    None
):
    """Sibling tool-trace prefetch runs only when no own trace or manifest exists,
    applies size__gt=0 and rerun_start, and already-linked late uploads skip prefetch."""
    from datetime import UTC, datetime

    from simulate.services.hosted_harness_ingestion import (
        _prefetch_late_media_artifact_bytes,
        _prefetch_receipt_artifact_bytes,
    )

    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    rerun_ts = datetime(2026, 12, 19, 1, 0, 0, tzinfo=UTC)
    attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=SimpleNamespace(id=job_id),
        attempt_number=1,
    )
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "scenario_key": "s1",
        "call": {},
    }

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    def _run_prefetch(*, own_trace_key: str | None):
        seen_filters: list[dict] = []
        fetched: list[str] = []

        class _FakeArtifactQS:
            def __init__(self, filters: dict | None = None):
                self._filters = dict(filters or {})

            def filter(self, **kwargs):
                merged = {**self._filters, **kwargs}
                seen_filters.append(merged)
                return _FakeArtifactQS(merged)

            def order_by(self, *_args):
                return self

            def values_list(self, *_args, **_kwargs):
                if (
                    self._filters.get("kind") == "tool_trace"
                    and "scenario_key" in self._filters
                ):
                    return _FakeValuesList([own_trace_key] if own_trace_key else [])
                if (
                    self._filters.get("kind") == "tool_trace"
                    and "scenario_key" not in self._filters
                ):
                    return _FakeValuesList(["hosted/job/sibling-trace.jsonl"])
                return _FakeValuesList([])

        with (
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
                SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._rerun_started_at",
                return_value=rerun_ts,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
                return_value=(None, False),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._read_storage_object_bytes",
                side_effect=lambda key: fetched.append(key) or b"{}",
            ),
        ):
            _prefetch_receipt_artifact_bytes(attempt, body)
        return seen_filters, fetched

    # Case 1: own trace exists -> sibling scan must not run.
    filters_own, fetched_own = _run_prefetch(own_trace_key="hosted/job/s1-trace.jsonl")
    assert fetched_own == ["hosted/job/s1-trace.jsonl"]
    assert not any(
        f.get("kind") == "tool_trace" and "scenario_key" not in f for f in filters_own
    )

    # Case 2: no own trace and no manifest -> sibling scan runs with size__gt=0 + rerun_start.
    filters_sib, fetched_sib = _run_prefetch(own_trace_key=None)
    assert fetched_sib == ["hosted/job/sibling-trace.jsonl"]
    assert any(
        f.get("kind") == "tool_trace"
        and "scenario_key" not in f
        and f.get("size__gt") == 0
        and f.get("created_at__gte") == rerun_ts
        for f in filters_sib
    )

    # Case 3: already-linked late media upload skips prefetch entirely (no sibling scan).
    digest = "d" * 64
    allocation = SimpleNamespace(
        job=attempt.job,
        execution_key="s1",
        call_execution=SimpleNamespace(
            call_metadata={
                "hosted_harness_recovered_artifact_ids": [f"sha256:{digest}"]
            }
        ),
    )
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.filter.return_value.first.return_value = (
        allocation
    )
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.first.return_value = SimpleNamespace(body=body)
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=exec_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_qs),
        ),
        patch(
            "simulate.services.hosted_harness_ingestion._read_storage_object_bytes"
        ) as read_bytes,
    ):
        prefetched = _prefetch_late_media_artifact_bytes(
            attempt,
            kind="recording_combined",
            scenario_key="s1",
            digest=digest,
            object_key="alk-harness/org/job/rec",
        )
    assert prefetched == {}
    read_bytes.assert_not_called()


@pytest.mark.unit
def test_ingest_artifact_late_media_runs_real_prefetch_and_apply_without_locked_storage_io() -> (
    None
):
    """Late media upload merges earlier-recovered transcript IDs before prefetching and
    drives real _prefetch_receipt_artifact_bytes + _apply_receipt_to_call with zero
    storage reads inside the DB lock."""
    import hashlib
    import io

    from simulate.services.hosted_harness_ingestion import ingest_artifact

    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    org_id = uuid.uuid4()
    call_id = uuid.uuid4()
    earlier_digest = "a" * 64
    earlier_key = f"alk-harness/{org_id}/{job_id}/{earlier_digest}"
    transcript_bytes = json.dumps(
        {"messages": [{"role": "user", "content": "hello"}]}
    ).encode("utf-8")
    rec_bytes = b"RIFF\x00\x00\x00\x00WAVEfmt "
    rec_digest = hashlib.sha256(rec_bytes).hexdigest()
    rec_key = f"alk-harness/{org_id}/{job_id}/{rec_digest}"

    job = SimpleNamespace(
        id=job_id,
        organization_id=org_id,
        artifact_level="full",
        payload={},
        split="eval",
        uploaded_artifact_bytes=0,
        environment_id=None,
        save=MagicMock(),
    )
    attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        job=job,
        attempt_number=1,
        uploaded_artifact_bytes=0,
        cleanup_verified_at=None,
        save=MagicMock(),
    )
    body = {
        "job_id": str(job_id),
        "attempt_id": str(attempt_id),
        "attempt_number": 1,
        "scenario_key": "s1",
        "scenario_id": str(uuid.uuid4()),
        "status": "passed",
        "call": {
            "started_at": "2026-12-19T00:00:00Z",
            "ended_at": "2026-12-19T00:00:05Z",
            "recording_artifacts": [],
        },
    }
    body["digest"] = canonical_digest(body)

    call = SimpleNamespace(
        id=call_id,
        status=None,
        simulation_call_type="voice",
        started_at=None,
        ended_at=None,
        completed_at=None,
        duration_seconds=None,
        ended_reason="",
        error_message="",
        recording_url=None,
        stereo_recording_url=None,
        recording_available=False,
        transcript_available=False,
        provider_call_data={},
        eval_outputs={},
        conversation_metrics_data={},
        customer_call_id=None,
        customer_cost_cents=None,
        customer_latency_metrics=None,
        surface_measurement_status=None,
        test_execution_id=uuid.uuid4(),
        test_execution=SimpleNamespace(run_test_id=None),
        call_metadata={
            "hosted_harness_receipt": {"digest": body["digest"]},
            "hosted_harness_recovered_artifact_ids": [f"sha256:{earlier_digest}"],
        },
        save=MagicMock(),
    )
    allocation = SimpleNamespace(
        job=job,
        execution_key="s1",
        scenario_key="s1",
        call_execution=call,
    )
    earlier_art = SimpleNamespace(
        id=uuid.uuid4(),
        kind="transcript",
        sha256=earlier_digest,
        object_key=earlier_key,
        content_type="application/json",
        size=len(transcript_bytes),
        scenario_key="s1",
    )
    new_rec_art = SimpleNamespace(
        id=uuid.uuid4(),
        kind="recording_combined",
        sha256=rec_digest,
        object_key=rec_key,
        content_type="audio/wav",
        size=len(rec_bytes),
        scenario_key="s1",
    )

    in_lock = {"active": False}
    storage_reads_in_lock: list[str] = []
    storage_reads_unlocked: list[str] = []

    @contextmanager
    def _tracking_atomic():
        was_active = in_lock["active"]
        in_lock["active"] = True
        try:
            yield
        finally:
            in_lock["active"] = was_active

    @contextmanager
    def _fake_local_limits(*, statement_ms: int, lock_ms: int, using: str = "default"):
        yield

    class _FakeResp:
        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def close(self) -> None:
            pass

        def release_conn(self) -> None:
            pass

    storage_client = MagicMock()

    def _fake_get_object(_bucket, key):
        if in_lock["active"]:
            storage_reads_in_lock.append(key)
        else:
            storage_reads_unlocked.append(key)
        return _FakeResp(transcript_bytes)

    storage_client.get_object.side_effect = _fake_get_object

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    class _FakeArtifactQS:
        def __init__(self, filters: dict | None = None):
            self._filters = dict(filters or {})

        def filter(self, **kwargs):
            return _FakeArtifactQS({**self._filters, **kwargs})

        def order_by(self, *_args):
            return self

        def first(self):
            return None

        def exists(self):
            return False

        def last(self):
            return None

        def create(self, **_kwargs):
            return new_rec_art

        def values_list(self, *_args, **_kwargs):
            if "sha256__in" in self._filters:
                digests = set(self._filters["sha256__in"])
                out = []
                if earlier_digest in digests:
                    out.append((earlier_key, "transcript"))
                return _FakeValuesList(out)
            return _FakeValuesList([])

        def __iter__(self):
            if "sha256__in" in self._filters:
                digests = set(self._filters["sha256__in"])
                out = []
                if earlier_digest in digests:
                    out.append(earlier_art)
                if rec_digest in digests:
                    out.append(new_rec_art)
                return iter(out)
            return iter([])

        def __getitem__(self, _slice):
            return []

    job_qs = MagicMock()
    job_qs.select_for_update.return_value.defer.return_value.get.return_value = job
    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.defer.return_value.get.return_value = attempt
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.filter.return_value.first.return_value = (
        allocation
    )
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.first.return_value = SimpleNamespace(body=body)
    transcript_qs = MagicMock()

    from simulate.models.test_execution import CallTranscript as RealCallTranscript

    class _FakeCallTranscript:
        SpeakerRole = RealCallTranscript.SpeakerRole
        objects = transcript_qs
        no_workspace_objects = transcript_qs

        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    chat_msg_qs = MagicMock()

    from contextlib import ExitStack

    with ExitStack() as stack:
        for ctx in (
            patch(
                "simulate.services.hosted_harness_ingestion.transaction.atomic",
                _tracking_atomic,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.local_limits",
                _fake_local_limits,
            ),
            patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
            patch(
                "simulate.services.hosted_harness_ingestion.get_storage_client",
                return_value=storage_client,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.get_object_url",
                side_effect=lambda _b, key: f"https://storage.local/{key}",
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessJob",
                SimpleNamespace(no_workspace_objects=job_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
                SimpleNamespace(no_workspace_objects=attempt_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
                SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
                SimpleNamespace(no_workspace_objects=exec_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
                SimpleNamespace(no_workspace_objects=receipt_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.CallTranscript",
                _FakeCallTranscript,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.ChatMessageModel",
                SimpleNamespace(objects=chat_msg_qs, no_workspace_objects=chat_msg_qs),
            ),
            patch("simulate.services.alk_simulate_ingestion._store_alk_chat_messages"),
            patch("simulate.services.hosted_harness_ingestion.store_transcript"),
            patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
            patch("simulate.services.hosted_harness_ingestion._check_artifact_budget"),
            patch(
                "simulate.services.hosted_harness_ingestion._rerun_started_at",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
                return_value=(None, False),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._resolve_scenario_modality",
                return_value="voice",
            ),
            patch("simulate.services.hosted_harness_ingestion.record_harness_target"),
            patch(
                "simulate.services.hosted_harness_ingestion.case_key", return_value="s1"
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.unverified_checks",
                return_value=[],
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._ensure_run_agent_is_voice"
            ),
            patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
            patch("simulate.services.alk_simulate_ingestion._emit_sim_recording_bytes"),
            patch(
                "simulate.services.alk_simulate_ingestion._apply_harness_evaluation_outputs"
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._skip_harness_evals_without_agent"
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._apply_conversation_metrics"
            ),
            patch(
                "simulate.services.public_benchmarks.is_public_benchmark_environment",
                return_value=False,
            ),
        ):
            stack.enter_context(ctx)
        artifact_out, created = ingest_artifact(
            attempt,
            digest=rec_digest,
            kind="recording_combined",
            size=len(rec_bytes),
            content_type="audio/wav",
            stream=io.BytesIO(rec_bytes),
            scenario_key="s1",
        )

    assert created is True
    assert artifact_out is new_rec_art
    assert storage_reads_unlocked == [earlier_key]
    assert storage_reads_in_lock == []
    assert call.transcript_available is True
    assert call.recording_available is True
    assert set(call.call_metadata["hosted_harness_recovered_artifact_ids"]) == {
        f"sha256:{earlier_digest}",
        f"sha256:{rec_digest}",
    }


@pytest.mark.unit
def test_same_digest_repair_redelivery_runs_real_prefetch_and_apply_without_locked_storage_io() -> (
    None
):
    """Same-digest repair redelivery merges stored recovered transcript IDs before
    prefetching and drives real _prefetch_receipt_artifact_bytes + _apply_receipt_to_call
    with zero storage reads inside the DB lock."""
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    scenario_id = uuid.uuid4()
    call_id = uuid.uuid4()
    earlier_digest = "f" * 64
    earlier_key = f"alk-harness/org/{job_id}/{earlier_digest}"
    transcript_bytes = json.dumps(
        {"messages": [{"role": "user", "content": "repair me"}]}
    ).encode("utf-8")

    job = SimpleNamespace(
        id=job_id,
        payload={},
        split="eval",
        environment_id=None,
    )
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
            "recording_artifacts": [],
        },
    }
    body["digest"] = canonical_digest(body)

    call = SimpleNamespace(
        id=call_id,
        status=None,
        simulation_call_type="text",
        started_at=None,
        ended_at=None,
        completed_at=None,
        duration_seconds=None,
        ended_reason="",
        error_message="",
        recording_url=None,
        stereo_recording_url=None,
        recording_available=False,
        transcript_available=False,
        provider_call_data={},
        eval_outputs={},
        conversation_metrics_data={},
        customer_call_id=None,
        customer_cost_cents=None,
        customer_latency_metrics=None,
        surface_measurement_status=None,
        test_execution_id=uuid.uuid4(),
        test_execution=SimpleNamespace(run_test_id=None),
        call_metadata={
            "hosted_harness_receipt": {"digest": body["digest"]},
            "hosted_harness_recovered_artifact_ids": [f"sha256:{earlier_digest}"],
        },
        save=MagicMock(),
    )
    allocation = SimpleNamespace(
        job=job,
        execution_key="s1",
        scenario_key="s1",
        source_scenario=SimpleNamespace(scenario_id=scenario_id),
        call_execution=call,
    )
    earlier_art = SimpleNamespace(
        id=uuid.uuid4(),
        kind="transcript",
        sha256=earlier_digest,
        object_key=earlier_key,
        content_type="application/json",
        size=len(transcript_bytes),
        scenario_key="s1",
    )
    existing_receipt = SimpleNamespace(id=uuid.uuid4(), digest=body["digest"])

    in_lock = {"active": False}
    storage_reads_in_lock: list[str] = []
    storage_reads_unlocked: list[str] = []

    @contextmanager
    def _tracking_atomic():
        was_active = in_lock["active"]
        in_lock["active"] = True
        try:
            yield
        finally:
            in_lock["active"] = was_active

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

    def _fake_get_object(_bucket, key):
        if in_lock["active"]:
            storage_reads_in_lock.append(key)
        else:
            storage_reads_unlocked.append(key)
        return _FakeResp()

    storage_client.get_object.side_effect = _fake_get_object

    class _FakeValuesList(list):
        def first(self):
            return self[0] if self else None

    class _FakeArtifactQS:
        def __init__(self, filters: dict | None = None):
            self._filters = dict(filters or {})

        def filter(self, **kwargs):
            return _FakeArtifactQS({**self._filters, **kwargs})

        def order_by(self, *_args):
            return self

        def last(self):
            return None

        def values_list(self, *_args, **_kwargs):
            if "sha256__in" in self._filters:
                digests = set(self._filters["sha256__in"])
                if earlier_digest in digests:
                    return _FakeValuesList([(earlier_key, "transcript")])
            return _FakeValuesList([])

        def __iter__(self):
            if "sha256__in" in self._filters:
                if earlier_digest in set(self._filters["sha256__in"]):
                    return iter([earlier_art])
            return iter([])

        def __getitem__(self, _slice):
            return []

    attempt_qs = MagicMock()
    attempt_qs.select_for_update.return_value.select_related.return_value.get.return_value = attempt
    exec_qs = MagicMock()
    exec_qs.select_related.return_value.filter.return_value.first.return_value = (
        allocation
    )
    exec_qs.select_related.return_value.select_for_update.return_value.filter.return_value.first.return_value = allocation
    receipt_qs = MagicMock()
    receipt_qs.filter.return_value.exists.return_value = True
    receipt_qs.select_for_update.return_value.filter.return_value.first.return_value = (
        existing_receipt
    )
    transcript_qs = MagicMock()

    from simulate.models.test_execution import CallTranscript as RealCallTranscript

    class _FakeCallTranscript:
        SpeakerRole = RealCallTranscript.SpeakerRole
        objects = transcript_qs
        no_workspace_objects = transcript_qs

        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    chat_msg_qs = MagicMock()

    from contextlib import ExitStack

    with ExitStack() as stack:
        for ctx in (
            patch(
                "simulate.services.hosted_harness_ingestion.transaction.atomic",
                _tracking_atomic,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.local_limits",
                _fake_local_limits,
            ),
            patch("simulate.services.hosted_harness_ingestion.transaction.on_commit"),
            patch(
                "simulate.services.hosted_harness_ingestion.get_storage_client",
                return_value=storage_client,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.get_object_url",
                side_effect=lambda _b, key: f"https://storage.local/{key}",
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessAttempt",
                SimpleNamespace(no_workspace_objects=attempt_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessArtifact",
                SimpleNamespace(no_workspace_objects=_FakeArtifactQS()),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessExecution",
                SimpleNamespace(no_workspace_objects=exec_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.HostedHarnessReceipt",
                SimpleNamespace(no_workspace_objects=receipt_qs),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.CallTranscript",
                _FakeCallTranscript,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.ChatMessageModel",
                SimpleNamespace(objects=chat_msg_qs, no_workspace_objects=chat_msg_qs),
            ),
            patch("simulate.services.alk_simulate_ingestion._store_alk_chat_messages"),
            patch("simulate.services.hosted_harness_ingestion.store_transcript"),
            patch("simulate.services.hosted_harness_ingestion._assert_body_binding"),
            patch("simulate.services.hosted_harness_ingestion._assert_current_attempt"),
            patch(
                "simulate.services.hosted_harness_ingestion._assert_receipt_artifacts"
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._rerun_started_at",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.manifest_tool_trace_artifact",
                return_value=(None, False),
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._resolve_scenario_modality",
                return_value="text",
            ),
            patch("simulate.services.hosted_harness_ingestion.record_harness_target"),
            patch(
                "simulate.services.hosted_harness_ingestion.case_key", return_value="s1"
            ),
            patch(
                "simulate.services.hosted_harness_ingestion.unverified_checks",
                return_value=[],
            ),
            patch(
                "simulate.services.hosted_harness_ingestion._apply_receipt_turn_count"
            ),
            patch("simulate.services.hosted_harness_ingestion._apply_chat_metrics"),
            patch("simulate.services.hosted_harness_ingestion.update_execution_counts"),
            patch(
                "simulate.services.alk_simulate_ingestion._apply_harness_evaluation_outputs"
            ),
            patch(
                "simulate.services.alk_simulate_ingestion._skip_harness_evals_without_agent"
            ),
            patch(
                "simulate.services.public_benchmarks.is_public_benchmark_environment",
                return_value=False,
            ),
        ):
            stack.enter_context(ctx)
        receipt_out, created = ingest_result_receipt(
            attempt, body, repair_existing=True, replay_usage=False
        )

    assert created is False
    assert receipt_out is existing_receipt
    assert storage_reads_unlocked == [earlier_key]
    assert storage_reads_in_lock == []
    assert call.transcript_available is True
    call.save.assert_called_once()
