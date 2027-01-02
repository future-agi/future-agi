"""Tests for LV-B6 provider pause surfacing, 3x auto-clear, and Redis cache freshness (T14)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from simulate.constants.live_ended_reasons import FailureDomain
from simulate.constants.live_view import (
    PROVIDER_RATE_LIMITED_CODE,
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    LiveTrialState,
    LiveViewEventType,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    TestExecution,
)
from simulate.selectors.live_pause import (
    MIN_PAUSE_RETRY_AFTER_FLOOR_SECONDS,
    PAUSE_AUTO_CLEAR_MULTIPLIER,
    ProviderPauseTracker,
    ProviderThrottleStatusCode,
    compute_pause_expires_at,
    pause_expires_at_from_payload,
    resolve_live_pause,
)
from simulate.selectors.live_run import (
    build_live_run_snapshot,
    get_live_run_snapshot,
    invalidate_live_run_snapshot,
    live_run_snapshot_cache_key,
    live_run_snapshot_epoch_cache_key,
)
from simulate.serializers.live_view import (
    AlkProviderPausedPayloadSerializer,
    AlkProviderResumedPayloadSerializer,
    LiveRunPauseSerializer,
    LiveRunSnapshotSerializer,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import register_attempt
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.testing.fake_guest import load_script
from simulate.tests.test_fake_guest import BASE_URL, _create_run_for_script
from simulate.tests.test_live_run_snapshot import (
    _assert_snapshot_invariants,
    _create_accepted_event,
    _make_signed_receipt,
)


@pytest.fixture(autouse=True)
def _clear_snapshot_cache():
    cache.clear()
    yield
    cache.clear()


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _create_provider_paused_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    provider: str,
    status_code: int,
    retry_after_s: int,
    queued: int = 2,
    emitted_at: datetime,
    accepted: bool = True,
) -> HostedHarnessEvent:
    payload = {
        "provider": provider,
        "status_code": status_code,
        "retry_after_s": retry_after_s,
        "queued": queued,
    }
    if accepted:
        serializer = AlkProviderPausedPayloadSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors
    return HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4().hex}",
        attempt=attempt,
        sequence=sequence,
        stage="running",
        event_type=LiveViewEventType.PROVIDER_PAUSED.value,
        payload=payload if accepted else None,
        digest=canonical_digest(payload),
        emitted_at=emitted_at,
        accepted=accepted,
    )


def _create_provider_resumed_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    provider: str,
    emitted_at: datetime,
    accepted: bool = True,
) -> HostedHarnessEvent:
    payload = {"provider": provider}
    if accepted:
        serializer = AlkProviderResumedPayloadSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors
    return HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4().hex}",
        attempt=attempt,
        sequence=sequence,
        stage="running",
        event_type=LiveViewEventType.PROVIDER_RESUMED.value,
        payload=payload if accepted else None,
        digest=canonical_digest(payload),
        emitted_at=emitted_at,
        accepted=accepted,
    )


def _load_scoped_execution(test_execution_id: uuid.UUID) -> TestExecution:
    return TestExecution.no_workspace_objects.select_related(
        "run_test",
        "agent_definition",
        "agent_version",
        "run_test__agent_version",
        "hosted_harness_job",
        "hosted_harness_job__environment",
        "hosted_harness_job__agent_version",
        "hosted_harness_job__environment_version",
        "hosted_harness_job__suite_version",
        "hosted_harness_job__environment__environment_version",
    ).get(id=test_execution_id)


class TestProviderPauseProjection:
    @pytest.mark.parametrize(
        ("provider", "status_code", "retry_after_s"),
        [
            ("vapi", ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value, 12),
            ("retell", ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value, 30),
        ],
    )
    def test_vapi_429_and_retell_503_produce_valid_contract_payload(
        self,
        provider: str,
        status_code: int,
        retry_after_s: int,
    ):
        paused_at = datetime(2026, 12, 4, 10, 15, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()
        handled = tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": provider,
                "status_code": status_code,
                "retry_after_s": retry_after_s,
                "queued": 4,
            },
        )
        assert handled is True

        pause = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=paused_at + timedelta(seconds=5),
        )
        assert pause == {
            "provider": provider,
            "status_code": status_code,
            "retry_after_s": retry_after_s,
            "since": _iso_utc(paused_at),
        }
        serializer = LiveRunPauseSerializer(data=pause)
        assert serializer.is_valid(), serializer.errors

    def test_provider_resumed_clears_matching_provider_case_insensitively(self):
        paused_at = datetime(2026, 12, 4, 10, 15, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()

        # Stray resume before any pause is a no-op.
        assert (
            tracker.observe(
                event_type=LiveViewEventType.PROVIDER_RESUMED.value,
                emitted_at=paused_at,
                payload={"provider": "vapi"},
            )
            is True
        )
        assert tracker.active_pauses() == ()

        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": " Vapi ",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 10,
                "queued": 2,
            },
        )
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=paused_at + timedelta(seconds=1),
            )
            is not None
        )

        # Resume for a different provider must not clear Vapi's pause.
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_RESUMED.value,
            emitted_at=paused_at + timedelta(seconds=2),
            payload={"provider": "retell"},
        )
        still_paused = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=paused_at + timedelta(seconds=3),
        )
        assert still_paused is not None
        assert still_paused["provider"] == "Vapi"

        # Matching provider (case-insensitive) clears pause.
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_RESUMED.value,
            emitted_at=paused_at + timedelta(seconds=4),
            payload={"provider": "vapi"},
        )
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=paused_at + timedelta(seconds=5),
            )
            is None
        )

    def test_auto_clear_exact_3x_boundary_and_non_positive_retry_after_floor(
        self, caplog
    ):
        paused_at = datetime(2026, 12, 4, 10, 15, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 12,
                "queued": 3,
            },
        )

        deadline = paused_at + timedelta(seconds=12 * PAUSE_AUTO_CLEAR_MULTIPLIER)
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=deadline,
            )
            is not None
        )
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=deadline + timedelta(microseconds=1),
            )
            is None
        )

        # retry_after_s == 0 uses the sensible floor instead of clearing instantaneously.
        zero_tracker = ProviderPauseTracker()
        zero_tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": "retell",
                "status_code": ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
                "retry_after_s": 0,
                "queued": 1,
            },
        )
        floor_deadline = paused_at + timedelta(
            seconds=MIN_PAUSE_RETRY_AFTER_FLOOR_SECONDS * PAUSE_AUTO_CLEAR_MULTIPLIER
        )
        at_floor = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=zero_tracker.active_pauses(),
            server_now=floor_deadline,
        )
        assert at_floor is not None
        assert at_floor["retry_after_s"] == 0
        assert LiveRunPauseSerializer(data=at_floor).is_valid()
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=zero_tracker.active_pauses(),
                server_now=floor_deadline + timedelta(seconds=1),
            )
            is None
        )

        # Negative and oversized retry_after_s clamp safely into contract range [0, 3600] and log.
        with caplog.at_level(logging.WARNING, logger="simulate.selectors.live_pause"):
            negative_tracker = ProviderPauseTracker()
            negative_tracker.observe(
                event_type=LiveViewEventType.PROVIDER_PAUSED.value,
                emitted_at=paused_at,
                payload={
                    "provider": "vapi",
                    "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                    "retry_after_s": -5,
                    "queued": 0,
                },
            )
            negative_pause = resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=negative_tracker.active_pauses(),
                server_now=floor_deadline,
            )
            assert negative_pause is not None
            assert negative_pause["retry_after_s"] == 0
            assert LiveRunPauseSerializer(data=negative_pause).is_valid()
            assert (
                resolve_live_pause(
                    run_status=LiveRunStatus.RUNNING,
                    active_pauses=negative_tracker.active_pauses(),
                    server_now=floor_deadline + timedelta(seconds=1),
                )
                is None
            )

            oversized_tracker = ProviderPauseTracker()
            oversized_tracker.observe(
                event_type=LiveViewEventType.PROVIDER_PAUSED.value,
                emitted_at=paused_at,
                payload={
                    "provider": "vapi",
                    "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                    "retry_after_s": 9999,
                    "queued": 0,
                },
            )
            oversized_pause = resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=oversized_tracker.active_pauses(),
                server_now=paused_at + timedelta(seconds=3600 * 3),
            )
            assert oversized_pause is not None
            assert oversized_pause["retry_after_s"] == 3600
            assert LiveRunPauseSerializer(data=oversized_pause).is_valid()
            assert (
                resolve_live_pause(
                    run_status=LiveRunStatus.RUNNING,
                    active_pauses=oversized_tracker.active_pauses(),
                    server_now=paused_at + timedelta(seconds=3600 * 3 + 1),
                )
                is None
            )

        assert (
            sum(
                1
                for record in caplog.records
                if record.getMessage() == "live_run_pause_retry_after_clamped"
            )
            == 2
        )

    def test_consecutive_pauses_and_multi_provider_expiry_fallback(self):
        t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()

        # First pause for vapi (expires t0 + 60s), superseded by second pause for vapi (expires t0 + 70s).
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=t0,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 20,
                "queued": 3,
            },
        )
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=t0 + timedelta(seconds=10),
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
                "retry_after_s": 20,
                "queued": 4,
            },
        )
        # Concurrent shorter pause on retell at t0 + 12s (expires t0 + 27s).
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=t0 + timedelta(seconds=12),
            payload={
                "provider": "retell",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 5,
                "queued": 1,
            },
        )

        # While both active, latest pause (retell) surfaces.
        at_15 = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=t0 + timedelta(seconds=15),
        )
        assert at_15 == {
            "provider": "retell",
            "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            "retry_after_s": 5,
            "since": _iso_utc(t0 + timedelta(seconds=12)),
        }

        # Once retell expires (t0 + 28s), still-active vapi pause surfaces.
        at_28 = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=t0 + timedelta(seconds=28),
        )
        assert at_28 == {
            "provider": "vapi",
            "status_code": ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
            "retry_after_s": 20,
            "since": _iso_utc(t0 + timedelta(seconds=10)),
        }

        # Once vapi expires too (t0 + 71s), run.pause clears.
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=t0 + timedelta(seconds=71),
            )
            is None
        )

    @pytest.mark.parametrize("terminal_status", sorted(TERMINAL_LIVE_RUN_STATUSES))
    def test_terminal_run_status_always_returns_none(
        self, terminal_status: LiveRunStatus
    ):
        paused_at = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 60,
                "queued": 2,
            },
        )
        assert (
            resolve_live_pause(
                run_status=terminal_status,
                active_pauses=tracker.active_pauses(),
                server_now=paused_at + timedelta(seconds=1),
            )
            is None
        )

    def test_terminal_event_clears_active_pause_before_job_finalization(self):
        paused_at = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 60,
                "queued": 2,
            },
        )
        assert (
            tracker.observe(
                event_type=LiveViewEventType.TERMINAL.value,
                emitted_at=paused_at + timedelta(seconds=2),
                payload=None,
            )
            is True
        )
        assert (
            resolve_live_pause(
                run_status=LiveRunStatus.RUNNING,
                active_pauses=tracker.active_pauses(),
                server_now=paused_at + timedelta(seconds=3),
            )
            is None
        )

    def test_malformed_events_logged_and_ignored_without_clearing_valid_pause(
        self, caplog
    ):
        paused_at = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
        tracker = ProviderPauseTracker()
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 15,
                "queued": 2,
            },
        )

        malformed_cases: list[tuple[str, datetime | None, Any]] = [
            (LiveViewEventType.PROVIDER_PAUSED.value, paused_at, None),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                paused_at,
                {"provider": "  ", "status_code": 429, "retry_after_s": 10},
            ),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                paused_at,
                {"provider": "vapi", "status_code": 500, "retry_after_s": 10},
            ),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                paused_at,
                {"provider": "vapi", "status_code": True, "retry_after_s": 10},
            ),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                paused_at,
                {"provider": "vapi", "status_code": 429, "retry_after_s": True},
            ),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                paused_at,
                {"provider": "vapi", "status_code": 429, "retry_after_s": "10"},
            ),
            (
                LiveViewEventType.PROVIDER_PAUSED.value,
                None,
                {"provider": "vapi", "status_code": 429, "retry_after_s": 10},
            ),
            (LiveViewEventType.PROVIDER_RESUMED.value, paused_at, None),
            (LiveViewEventType.PROVIDER_RESUMED.value, paused_at, {"provider": ""}),
        ]

        with caplog.at_level(logging.WARNING, logger="simulate.selectors.live_pause"):
            for event_type, emitted_at, payload in malformed_cases:
                assert (
                    tracker.observe(
                        event_type=event_type,
                        emitted_at=emitted_at,
                        payload=payload,
                    )
                    is True
                )

        # Original valid pause remains intact.
        pause = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=paused_at + timedelta(seconds=5),
        )
        assert pause is not None
        assert pause["provider"] == "vapi"
        assert sum(
            1
            for record in caplog.records
            if record.getMessage() == "live_run_pause_event_malformed"
        ) == len(malformed_cases)
        assert pause_expires_at_from_payload(None) is None
        assert (
            pause_expires_at_from_payload({"since": "not-a-date", "retry_after_s": 5})
            is None
        )
        assert (
            pause_expires_at_from_payload(
                {"since": _iso_utc(paused_at), "retry_after_s": True}
            )
            is None
        )

    def test_naive_and_non_utc_timestamps_normalize_consistently(self):
        ist = dt_timezone(timedelta(hours=5, minutes=30))
        paused_at_ist = datetime(2026, 12, 4, 15, 45, 0, tzinfo=ist)
        paused_at_utc = paused_at_ist.astimezone(UTC)
        assert compute_pause_expires_at(
            paused_at=paused_at_ist, retry_after_s=10
        ) == paused_at_utc + timedelta(seconds=30)

        tracker = ProviderPauseTracker()
        tracker.observe(
            event_type=LiveViewEventType.PROVIDER_PAUSED.value,
            emitted_at=paused_at_ist,
            payload={
                "provider": "vapi",
                "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                "retry_after_s": 10,
                "queued": 1,
            },
        )
        # Naive server_now treated as UTC without raising TypeError.
        naive_now = paused_at_utc.replace(tzinfo=None) + timedelta(seconds=5)
        pause = resolve_live_pause(
            run_status=LiveRunStatus.RUNNING,
            active_pauses=tracker.active_pauses(),
            server_now=naive_now,
        )
        assert pause is not None
        assert pause["since"] == _iso_utc(paused_at_utc)


@pytest.mark.django_db
class TestLiveRunProviderPauseIntegration:
    def test_t14_vapi_429_pause_resume_and_unrecovered_rate_limit_not_counted_against_agent(
        self,
        auth_client,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t14-vapi-429"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .order_by("execution_key")
        )
        assert len(executions) == 4
        t0 = timezone.now()

        # Trial 0 completes and passes before throttling hits.
        with django_capture_on_commit_callbacks(execute=True):
            ingest_result_receipt(
                attempt,
                _make_signed_receipt(
                    attempt,
                    executions[0],
                    receipt_status="passed",
                    call_payload={
                        "started_at": _iso_utc(t0 - timedelta(seconds=5)),
                        "ended_at": _iso_utc(t0 - timedelta(seconds=1)),
                        "duration_ms": 4000,
                        "turns": 2,
                        "transcript_artifact": None,
                        "recording_artifacts": [],
                        "stop_reason": "script_completed",
                        "script_completed": True,
                    },
                ),
                replay_usage=False,
            )

        # Trial 1 starts, then Vapi returns 429; Trials 2 and 3 remain queued (held, not failed).
        _create_accepted_event(
            attempt,
            sequence=1,
            event_type=LiveViewEventType.SCENARIO_STARTED.value,
            payload={
                "scenario_key": executions[1].execution_key,
                "world_index": 0,
                "scenario_attempt": 1,
            },
            emitted_at=t0,
        )
        _create_provider_paused_event(
            attempt,
            sequence=2,
            provider="vapi",
            status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            retry_after_s=12,
            queued=3,
            emitted_at=t0 + timedelta(seconds=1),
        )
        # A rejected provider_resumed must NOT clear the active pause.
        _create_provider_resumed_event(
            attempt,
            sequence=3,
            provider="vapi",
            emitted_at=t0 + timedelta(seconds=2),
            accepted=False,
        )

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        with (
            override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
            patch(
                "simulate.selectors.live_run.timezone.now",
                return_value=t0 + timedelta(seconds=4),
            ),
        ):
            paused_response = auth_client.get(url)
        assert paused_response.status_code == status.HTTP_200_OK
        paused_body = paused_response.json()
        _assert_snapshot_invariants(paused_body, job=run_job)

        assert paused_body["run"]["pause"] == {
            "provider": "vapi",
            "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            "retry_after_s": 12,
            "since": _iso_utc(t0 + timedelta(seconds=1)),
        }
        assert paused_body["run"]["counts"] == {
            "total": 4,
            "queued": 2,
            "running": 1,
            "grading": 0,
            "done": 1,
            "passed": 1,
            "failed": 0,
            "not_scored": 0,
            "interrupted": 0,
            "not_started": 0,
        }

        # Accepted provider_resumed + cache invalidation clears run.pause immediately.
        _create_provider_resumed_event(
            attempt,
            sequence=4,
            provider="vapi",
            emitted_at=t0 + timedelta(seconds=13),
        )
        with django_capture_on_commit_callbacks(execute=True):
            invalidate_live_run_snapshot(run_job.test_execution_id)

        with (
            override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
            patch(
                "simulate.selectors.live_run.timezone.now",
                return_value=t0 + timedelta(seconds=14),
            ),
        ):
            resumed_response = auth_client.get(url)
        assert resumed_response.status_code == status.HTTP_200_OK
        resumed_body = resumed_response.json()
        _assert_snapshot_invariants(resumed_body, job=run_job)
        assert resumed_body["run"]["pause"] is None
        assert resumed_body["run"]["counts"]["failed"] == 0

        # If a trial ultimately errors with provider_rate_limited, it is interrupted (not failed).
        with django_capture_on_commit_callbacks(execute=True):
            ingest_result_receipt(
                attempt,
                _make_signed_receipt(
                    attempt,
                    executions[1],
                    receipt_status="errored",
                    call_payload=None,
                    failure={
                        "domain": FailureDomain.CONNECTIVITY.value,
                        "stage": "running",
                        "code": PROVIDER_RATE_LIMITED_CODE,
                        "message": "Vapi returned HTTP 429 after retry budget exhausted.",
                    },
                ),
                replay_usage=False,
            )
        after_rate_limit = build_live_run_snapshot(
            _load_scoped_execution(run_job.test_execution_id),
            server_now=t0 + timedelta(seconds=20),
        )
        _assert_snapshot_invariants(after_rate_limit, job=run_job)
        rate_limited_row = next(
            row
            for row in after_rate_limit["trials"]
            if row["scenario_key"] == executions[1].execution_key
        )
        assert rate_limited_row["state"] == LiveTrialState.INTERRUPTED.value
        assert rate_limited_row["verdict"] is None
        assert rate_limited_row["ended_reason"] is not None
        assert rate_limited_row["ended_reason"]["code"] == PROVIDER_RATE_LIMITED_CODE
        assert (
            rate_limited_row["ended_reason"]["domain"]
            == FailureDomain.CONNECTIVITY.value
        )
        assert (
            "not counted against the agent"
            in rate_limited_row["ended_reason"]["text"].lower()
        )
        assert after_rate_limit["run"]["counts"]["failed"] == 0
        assert after_rate_limit["run"]["counts"]["interrupted"] == 1

    def test_retell_503_surfaces_and_rejected_pause_event_is_ignored(
        self, organization, workspace
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="t14-retell-503"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])
        t0 = timezone.now()

        _create_provider_paused_event(
            attempt,
            sequence=1,
            provider="retell",
            status_code=ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
            retry_after_s=15,
            queued=4,
            emitted_at=t0,
            accepted=False,
        )
        execution = _load_scoped_execution(run_job.test_execution_id)
        unaccepted_snapshot = build_live_run_snapshot(
            execution, server_now=t0 + timedelta(seconds=1)
        )
        _assert_snapshot_invariants(unaccepted_snapshot, job=run_job)
        assert unaccepted_snapshot["run"]["pause"] is None

        _create_provider_paused_event(
            attempt,
            sequence=2,
            provider="retell",
            status_code=ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
            retry_after_s=15,
            queued=4,
            emitted_at=t0 + timedelta(seconds=2),
            accepted=True,
        )
        paused_snapshot = build_live_run_snapshot(
            execution, server_now=t0 + timedelta(seconds=5)
        )
        _assert_snapshot_invariants(paused_snapshot, job=run_job)
        assert paused_snapshot["run"]["pause"] == {
            "provider": "retell",
            "status_code": ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
            "retry_after_s": 15,
            "since": _iso_utc(t0 + timedelta(seconds=2)),
        }

    def test_hot_redis_cache_auto_clears_pause_after_3x_without_db_writes(
        self, organization, workspace
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="cache-pause-3x"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        # retry_after_s=5 -> 3x auto-clear at +15s, well inside the 30s Redis snapshot TTL.
        t0 = timezone.now()
        pause_event = _create_provider_paused_event(
            attempt,
            sequence=1,
            provider="vapi",
            status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            retry_after_s=5,
            queued=2,
            emitted_at=t0,
        )
        execution = _load_scoped_execution(run_job.test_execution_id)
        deadline = t0 + timedelta(seconds=5 * PAUSE_AUTO_CLEAR_MULTIPLIER)

        # Cold read at t0 caches active pause + pause_expires_at in Redis.
        initial = get_live_run_snapshot(execution, use_cache=True, server_now=t0)
        _assert_snapshot_invariants(initial, job=run_job)
        assert initial["run"]["pause"] == {
            "provider": "vapi",
            "status_code": ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            "retry_after_s": 5,
            "since": _iso_utc(t0),
        }

        epoch = (
            cache.get(live_run_snapshot_epoch_cache_key(run_job.test_execution_id))
            or "0"
        )
        cache_key = live_run_snapshot_cache_key(run_job.test_execution_id, epoch=epoch)
        envelope = cache.get(cache_key)
        assert isinstance(envelope, dict)
        assert envelope["pause_expires_at"] == _iso_utc(deadline)

        # Within window (t0 + 10s) and exact boundary (t0 + 15s): warm cache hits with 0 SQL.
        for sample_time in (t0 + timedelta(seconds=10), deadline):
            with CaptureQueriesContext(connection) as hit_queries:
                cached_snapshot = get_live_run_snapshot(
                    execution, use_cache=True, server_now=sample_time
                )
            assert len(hit_queries) == 0
            assert cached_snapshot["server_now"] == _iso_utc(sample_time)
            assert cached_snapshot["run"]["pause"] == initial["run"]["pause"]

        # Past 3x deadline (t0 + 16s) while Redis key is STILL hot: bypasses cache, rebuilds
        # strictly read-only, returns pause=None, and leaves persisted events untouched.
        after_deadline = deadline + timedelta(seconds=1)
        with CaptureQueriesContext(connection) as rebuild_queries:
            cleared_snapshot = get_live_run_snapshot(
                execution, use_cache=True, server_now=after_deadline
            )
        _assert_snapshot_invariants(cleared_snapshot, job=run_job)
        assert cleared_snapshot["run"]["pause"] is None
        assert len(rebuild_queries) > 0
        for entry in rebuild_queries:
            normalized = entry["sql"].lstrip().upper()
            assert not normalized.startswith(("INSERT", "UPDATE", "DELETE")), entry[
                "sql"
            ]

        # Subsequent read hits the rebuilt unpaused cache with 0 SQL.
        with CaptureQueriesContext(connection) as post_clear_hit_queries:
            post_clear_snapshot = get_live_run_snapshot(
                execution,
                use_cache=True,
                server_now=after_deadline + timedelta(seconds=1),
            )
        assert len(post_clear_hit_queries) == 0
        assert post_clear_snapshot["run"]["pause"] is None

        # Persisted HostedHarnessEvent rows are completely unchanged (strictly read-only).
        assert HostedHarnessEvent.no_workspace_objects.filter(
            event_id=pause_event.event_id,
            accepted=True,
        ).exists()

        # Defense-in-depth: a legacy cached envelope missing pause_expires_at still auto-clears.
        cache.set(
            cache_key,
            {"snapshot": initial, "listen_expires_at": None},
            timeout=30,
        )
        legacy_cleared = get_live_run_snapshot(
            execution, use_cache=True, server_now=after_deadline
        )
        assert legacy_cleared["run"]["pause"] is None

    @pytest.mark.parametrize(
        ("job_state", "failure"),
        [
            (HostedHarnessJob.State.COMPLETED, None),
            (
                HostedHarnessJob.State.FAILED,
                {"domain": FailureDomain.AGENT.value, "code": "agent_error"},
            ),
            (
                HostedHarnessJob.State.FAILED,
                {
                    "domain": FailureDomain.INFRASTRUCTURE.value,
                    "code": "world_unavailable",
                },
            ),
            (HostedHarnessJob.State.CANCELED, None),
        ],
    )
    def test_terminal_runs_clear_pause_even_within_3x_window(
        self,
        organization,
        workspace,
        job_state: str,
        failure: dict[str, Any] | None,
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix=f"term-{job_state}"
        )
        attempt = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        t0 = timezone.now()
        _create_provider_paused_event(
            attempt,
            sequence=1,
            provider="vapi",
            status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            retry_after_s=60,
            queued=2,
            emitted_at=t0,
        )

        run_job.state = job_state
        run_job.failure = failure
        run_job.terminal_at = t0 + timedelta(seconds=2)
        update_fields = ["state", "failure", "terminal_at", "updated_at"]
        if job_state == HostedHarnessJob.State.CANCELED:
            run_job.cancel_requested_at = t0 + timedelta(seconds=1)
            run_job.cancel_confirmed_at = t0 + timedelta(seconds=2)
            run_job.cancel_confirmed_by = (
                HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
            )
            update_fields.extend(
                [
                    "cancel_requested_at",
                    "cancel_confirmed_at",
                    "cancel_confirmed_by",
                ]
            )
        run_job.save(update_fields=update_fields)

        snapshot = build_live_run_snapshot(
            _load_scoped_execution(run_job.test_execution_id),
            server_now=t0 + timedelta(seconds=5),
        )
        _assert_snapshot_invariants(snapshot, job=run_job)
        assert snapshot["run"]["status"] in {
            status_value.value for status_value in TERMINAL_LIVE_RUN_STATUSES
        }
        assert snapshot["run"]["pause"] is None

    def test_new_attempt_does_not_inherit_stale_pause_from_previous_attempt(
        self,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="attempt-isolation"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt_1 = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        t0 = timezone.now()
        _create_provider_paused_event(
            attempt_1,
            sequence=1,
            provider="vapi",
            status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            retry_after_s=60,
            queued=2,
            emitted_at=t0,
        )
        paused_snapshot = get_live_run_snapshot(
            _load_scoped_execution(run_job.test_execution_id),
            use_cache=True,
            server_now=t0 + timedelta(seconds=2),
        )
        assert paused_snapshot["run"]["pause"] is not None

        with django_capture_on_commit_callbacks(execute=True):
            register_attempt(run_job.id, endpoint_base_url=BASE_URL)
        next_attempt_snapshot = get_live_run_snapshot(
            _load_scoped_execution(run_job.test_execution_id),
            use_cache=True,
            server_now=t0 + timedelta(seconds=3),
        )
        _assert_snapshot_invariants(next_attempt_snapshot, job=run_job)
        assert next_attempt_snapshot["run"]["pause"] is None

    def test_queued_rerun_does_not_leak_prior_cycle_pause_before_register_attempt(
        self,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("voice_provider_429")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="queued-rerun-pause"
        )
        with django_capture_on_commit_callbacks(execute=True):
            attempt_1 = register_attempt(run_job.id, endpoint_base_url=BASE_URL).attempt
        run_job.state = HostedHarnessJob.State.RUNNING
        run_job.save(update_fields=["state", "updated_at"])

        t0 = timezone.now()
        _create_provider_paused_event(
            attempt_1,
            sequence=1,
            provider="vapi",
            status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
            retry_after_s=60,
            queued=2,
            emitted_at=t0,
        )
        assert (
            get_live_run_snapshot(
                _load_scoped_execution(run_job.test_execution_id),
                use_cache=True,
                server_now=t0 + timedelta(seconds=2),
            )["run"]["pause"]
            is not None
        )

        # Simulate a queued rerun for cycle 2 before attempt 2 is registered.
        execution_keys = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job).values_list(
                "execution_key", flat=True
            )
        )
        payload = dict(run_job.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["attempt_cycle_start"] = attempt_1.attempt_number + 1
        metadata["rerun_execution_keys"] = execution_keys
        payload["metadata"] = metadata
        run_job.payload = payload
        run_job.state = HostedHarnessJob.State.QUEUED
        run_job.save(update_fields=["payload", "state", "updated_at"])
        with django_capture_on_commit_callbacks(execute=True):
            invalidate_live_run_snapshot(run_job.test_execution_id)

        rerun_snapshot = get_live_run_snapshot(
            _load_scoped_execution(run_job.test_execution_id),
            use_cache=True,
            server_now=t0 + timedelta(seconds=3),
        )
        _assert_snapshot_invariants(rerun_snapshot, job=run_job)
        assert rerun_snapshot["run"]["status"] == LiveRunStatus.QUEUED.value
        assert rerun_snapshot["run"]["pause"] is None

    def test_o1_read_only_query_bound_with_active_provider_pause(
        self, organization, workspace
    ):
        small_script = load_script("voice_provider_429")
        large_script = load_script("voice_vapi_happy")
        small_job = _create_run_for_script(
            organization, workspace, small_script, key_prefix="pause-q-small"
        )
        large_job = _create_run_for_script(
            organization, workspace, large_script, key_prefix="pause-q-large"
        )
        t0 = timezone.now()

        for job in (small_job, large_job):
            attempt = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
            job.state = HostedHarnessJob.State.RUNNING
            job.save(update_fields=["state", "updated_at"])
            _create_provider_paused_event(
                attempt,
                sequence=1,
                provider="vapi",
                status_code=ProviderThrottleStatusCode.TOO_MANY_REQUESTS.value,
                retry_after_s=20,
                queued=3,
                emitted_at=t0,
            )
            _create_provider_resumed_event(
                attempt,
                sequence=2,
                provider="vapi",
                emitted_at=t0 + timedelta(seconds=5),
            )
            _create_provider_paused_event(
                attempt,
                sequence=3,
                provider="retell",
                status_code=ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
                retry_after_s=30,
                queued=4,
                emitted_at=t0 + timedelta(seconds=6),
            )

        def _measure(job: HostedHarnessJob) -> list[str]:
            execution = _load_scoped_execution(job.test_execution_id)
            with CaptureQueriesContext(connection) as queries:
                snapshot = build_live_run_snapshot(
                    execution, server_now=t0 + timedelta(seconds=10)
                )
            _assert_snapshot_invariants(snapshot, job=job)
            assert snapshot["run"]["pause"] == {
                "provider": "retell",
                "status_code": ProviderThrottleStatusCode.SERVICE_UNAVAILABLE.value,
                "retry_after_s": 30,
                "since": _iso_utc(t0 + timedelta(seconds=6)),
            }
            return [entry["sql"] for entry in queries]

        small_sql = _measure(small_job)
        large_sql = _measure(large_job)

        assert len(small_sql) == len(large_sql)
        assert len(large_sql) <= 8
        for statement in small_sql + large_sql:
            normalized = statement.lstrip().upper()
            assert not normalized.startswith(("INSERT", "UPDATE", "DELETE")), statement

        assert LiveRunSnapshotSerializer(
            data=build_live_run_snapshot(
                _load_scoped_execution(small_job.test_execution_id),
                server_now=t0 + timedelta(seconds=10),
            )
        ).is_valid()
