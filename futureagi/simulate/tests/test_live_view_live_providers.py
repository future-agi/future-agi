"""Offline contract/unit tests and opt-in nightly live-provider E2E lane (LV-Q3)."""

from __future__ import annotations

import logging
import traceback
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
import pytest
import yaml
from django.utils import timezone
from websockets.exceptions import WebSocketException

from simulate.constants.live_view import (
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
    RunSubmitOutcomeCode,
)
from simulate.serializers.harness_job import HarnessRunCreateResponseSerializer
from simulate.serializers.live_view import (
    LiveRunEventsResponseSerializer,
    LiveRunSnapshotSerializer,
    RunShareResponseSerializer,
    SharedRunReportResponseSerializer,
)
from simulate.serializers.response.test_execution import (
    CancelTestExecutionResponseSerializer,
)
from simulate.testing.live_provider_lane import (
    LIVE_VIEW_AUTH_TOKEN_ENV_VAR,
    LIVE_VIEW_BASE_URL_ENV_VAR,
    LIVE_VIEW_LIVE_ENV_VAR,
    LIVE_VIEW_PROVIDERS_ENV_VAR,
    LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR,
    LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR,
    LIVE_VIEW_RETELL_API_KEY_ENV_VAR,
    LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR,
    LIVE_VIEW_SERVER_LOG_AUTH_TOKEN_ENV_VAR,
    LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR,
    LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR,
    LIVE_VIEW_VAPI_API_KEY_ENV_VAR,
    LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR,
    LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR,
    LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR,
    LIVE_VIEW_VERIFY_RAW_DB_EVENTS_ENV_VAR,
    LIVE_VIEW_WORKSPACE_ID_ENV_VAR,
    RETELL_API_BASE_URL,
    VAPI_API_BASE_URL,
    DefaultWebSocketProbe,
    DjangoOrmRawEventInspector,
    FileServerLogReader,
    HttpResponse,
    ListenCheckOutcome,
    ListenLeakError,
    ListenLiveError,
    LiveListenTransportMode,
    LiveProviderConfigError,
    LiveProviderLaneConfig,
    LiveProviderLaneError,
    LiveProviderLaneRunner,
    LiveProviderName,
    LiveTurnsAssertionError,
    ProviderPreflightError,
    ProviderTargetConfig,
    PsycopgRawEventInspector,
    RunStopStatus,
    SnapshotInvariantError,
    StopConfirmationError,
    T17AuditSummary,
    WebSocketHandshakeResult,
    assert_no_secret_leak_in_logs,
    assert_no_secret_leak_in_raw_persisted_events,
    is_live_provider_lane_enabled,
    load_live_provider_lane_config,
    validate_livekit_listen_payload,
)

VAPI_ENV_ID = "11111111-1111-4111-8111-111111111111"
RETELL_ENV_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
TEST_EXECUTION_ID = "44444444-4444-4444-8444-444444444444"
RUN_TEST_ID = "55555555-5555-4555-8555-555555555555"
JOB_ID = "66666666-6666-4666-8666-666666666666"
RUN_ID = "77777777-7777-4777-8777-777777777777"
TRIAL_1_ID = "88888888-8888-4888-8888-888888888801"
TRIAL_2_ID = "88888888-8888-4888-8888-888888888802"
TRIAL_3_ID = "88888888-8888-4888-8888-888888888803"
SCENARIO_1_ID = "99999999-9999-4999-8999-999999999901"
SCENARIO_2_ID = "99999999-9999-4999-8999-999999999902"
SCENARIO_3_ID = "99999999-9999-4999-8999-999999999903"

VAPI_SECRET_LISTEN_URL = (
    "wss://listen.vapi.example/calls/secret-call-token-987654321?sig=topsecret"
)
FIXED_NOW_EPOCH = 1_760_000_000.0


def _build_livekit_jwt(
    *,
    room: str = "sim-live-room-1",
    room_join: bool = True,
    can_subscribe: bool = True,
    can_publish: bool = False,
    can_publish_data: bool = False,
    hidden: bool = True,
    nbf: float = FIXED_NOW_EPOCH - 10,
    exp: float = FIXED_NOW_EPOCH + 300,
) -> str:
    payload = {
        "video": {
            "roomJoin": room_join,
            "room": room,
            "canSubscribe": can_subscribe,
            "canPublish": can_publish,
            "canPublishData": can_publish_data,
            "hidden": hidden,
        },
        "sub": "lv-viewer-a1b2c3",
        "iss": "test-livekit-key",
        "nbf": int(nbf),
        "exp": int(exp),
    }
    return jwt.encode(
        payload, "test-signing-secret-at-least-32-bytes", algorithm="HS256"
    )


def _make_lane_config(
    *,
    provider: LiveProviderName = LiveProviderName.VAPI,
    require_livekit_listen: bool = False,
    check_share: bool = True,
    scenario_ids: tuple[str, ...] | None = (
        "scenario-alpha",
        "scenario-beta",
        "scenario-gamma",
    ),
) -> tuple[LiveProviderLaneConfig, ProviderTargetConfig]:
    target = ProviderTargetConfig(
        provider=provider,
        environment_id=VAPI_ENV_ID
        if provider == LiveProviderName.VAPI
        else RETELL_ENV_ID,
        api_key=f"secret-{provider.value}-api-key",
        target_id=f"{provider.value}-assistant-001",
        scenario_ids=scenario_ids,
    )
    config = LiveProviderLaneConfig(
        base_url="https://platform.example",
        auth_token="secret-platform-bearer-token",
        workspace_id=WORKSPACE_ID,
        providers={provider: target},
        scenario_count=3,
        poll_interval_seconds=0.01,
        run_timeout_seconds=10.0,
        stop_timeout_seconds=10.0,
        http_timeout_seconds=5.0,
        ws_timeout_seconds=5.0,
        check_share=check_share,
        require_livekit_listen=require_livekit_listen,
        verify_raw_db_events=True,
        server_log_query_url="https://logs.example/api/simulate-logs",
        server_log_auth_token="secret-log-query-token",
    )
    return config, target


@dataclass
class _StubRawEventInspector:
    rows: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "event_id": "evt-monitor-redacted",
                "event_type": LiveViewEventType.CALL_MONITOR.value,
                "payload": {
                    "scenario_key": "scenario-alpha__t1",
                    "provider": "vapi",
                    "expires_at": "2026-12-04T10:30:00.000Z",
                    "redacted": True,
                },
                "rejection_message": None,
            }
        ]
    )
    available_error: Exception | None = None
    checked_available: int = 0
    queried_execution_ids: list[str] = field(default_factory=list)

    def check_available(self) -> None:
        self.checked_available += 1
        if self.available_error is not None:
            raise self.available_error

    def load_raw_events(self, test_execution_id: str) -> list[dict[str, Any]]:
        self.queried_execution_ids.append(test_execution_id)
        return list(self.rows)


@dataclass
class _StubServerLogReader:
    lines: list[str] = field(
        default_factory=lambda: [
            f"INFO execution_id={TEST_EXECUTION_ID} live view call monitor redacted=true"
        ]
    )
    available_error: Exception | None = None
    checked_available: int = 0
    queried_execution_ids: list[str] = field(default_factory=list)

    def check_available(self) -> None:
        self.checked_available += 1
        if self.available_error is not None:
            raise self.available_error

    def read_log_lines(self, test_execution_id: str) -> list[str]:
        self.queried_execution_ids.append(test_execution_id)
        return list(self.lines)


def _make_runner(
    config: LiveProviderLaneConfig,
    *,
    http_transport: Any,
    ws_probe: Any = None,
    raw_event_inspector: Any = None,
    server_log_reader: Any = None,
    sleep_fn: Any = None,
    monotonic_fn: Any = None,
    now_epoch_fn: Any = None,
) -> LiveProviderLaneRunner:
    return LiveProviderLaneRunner(
        config,
        http_transport=http_transport,
        ws_probe=ws_probe if ws_probe is not None else _StubWebSocketProbe(),
        raw_event_inspector=(
            raw_event_inspector
            if raw_event_inspector is not None
            else _StubRawEventInspector()
        ),
        server_log_reader=(
            server_log_reader
            if server_log_reader is not None
            else _StubServerLogReader()
        ),
        sleep_fn=sleep_fn if sleep_fn is not None else (lambda _: None),
        monotonic_fn=monotonic_fn if monotonic_fn is not None else (lambda: 0.0),
        now_epoch_fn=(
            now_epoch_fn if now_epoch_fn is not None else (lambda: FIXED_NOW_EPOCH)
        ),
    )


@dataclass
class _StubWebSocketProbe:
    result: WebSocketHandshakeResult = field(
        default_factory=lambda: WebSocketHandshakeResult(connected=True)
    )
    probed_urls: list[str] = field(default_factory=list)

    def verify_handshake(
        self,
        url: str,
        *,
        timeout_seconds: float = 15.0,
    ) -> WebSocketHandshakeResult:
        self.probed_urls.append(url)
        return self.result


@dataclass
class _StubLiveProviderPlatform:
    provider: LiveProviderName = LiveProviderName.VAPI
    preflight_status: int = 200
    run_submit_unconfirmed: bool = False
    run_response_scenario_count: int = 3
    run_response_total_calls: int = 3
    environment_scenarios: list[dict[str, Any]] = field(default_factory=list)
    emit_trial_turns: bool = True
    emit_event_turns: bool = True
    trial_evidence_final: bool = False
    stopped_done_trial_final: bool = True
    stopped_done_trial_listen_available: bool = False
    listen_payload: dict[str, Any] = field(default_factory=dict)
    complete_before_turns: bool = False
    stop_final_run_status: str = LiveRunStatus.STOPPED.value
    stop_final_status: str = RunStopStatus.CONFIRMED.value
    stop_final_confirmed_by: str = "provider_call_ended"
    corrupt_snapshot_counts: bool = False
    corrupt_stopped_trial_verdict: bool = False
    leak_listen_in_events: bool = False
    unredacted_call_monitor: bool = False
    leak_listen_in_share: bool = False
    leak_forbidden_key_in_share: bool = False
    validate_serializers: bool = True

    requests_seen: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    run_post_bodies: list[dict[str, Any]] = field(default_factory=list)
    cancel_calls: int = 0
    share_create_calls: int = 0
    share_delete_calls: int = 0
    _live_polls: int = 0
    _stop_polls: int = 0
    _cancelled: bool = False
    _events_emitted: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.environment_scenarios:
            self.environment_scenarios = [
                {"scenario_key": "scenario-archived", "status": "archived"},
                {"scenario_key": "scenario-alpha", "status": "ready"},
                {"scenario_key": "scenario-alpha", "status": "ready"},
                {"scenario_key": "scenario-beta", "status": "ready"},
                {"scenario_key": "scenario-gamma", "status": "ready"},
                {"scenario_key": "scenario-delta", "status": "ready"},
            ]
        if not self.listen_payload:
            if self.provider == LiveProviderName.VAPI:
                self.listen_payload = {
                    "available": True,
                    "mode": LiveListenTransportMode.VAPI_WS.value,
                    "provider": "vapi",
                    "url": VAPI_SECRET_LISTEN_URL,
                    "reason": None,
                }
            else:
                self.listen_payload = {
                    "available": True,
                    "mode": LiveListenTransportMode.LIVEKIT.value,
                    "provider": "livekit",
                    "url": None,
                    "livekit_url": "wss://livekit.example.com",
                    "livekit_token": _build_livekit_jwt(),
                    "reason": None,
                }

    def _base_versions(self) -> dict[str, str]:
        return {
            "agent_label": "v1",
            "environment_label": "v1",
            "suite_label": "v1",
        }

    def _build_snapshot(self) -> dict[str, Any]:
        connector = self.provider.value
        env_id = (
            VAPI_ENV_ID if self.provider == LiveProviderName.VAPI else RETELL_ENV_ID
        )

        if not self._cancelled:
            self._live_polls += 1
            if self.complete_before_turns and self._live_polls >= 2:
                return self._build_completed_snapshot(
                    connector=connector, env_id=env_id
                )
            if self._live_polls == 1:
                run_status = LiveRunStatus.QUEUED.value
                counts = {
                    "total": 3,
                    "queued": 3,
                    "running": 0,
                    "grading": 0,
                    "done": 0,
                    "passed": 0,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 0,
                    "not_started": 0,
                }
                trials = [
                    self._trial_row(
                        TRIAL_1_ID,
                        SCENARIO_1_ID,
                        "scenario-alpha__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                    self._trial_row(
                        TRIAL_2_ID,
                        SCENARIO_2_ID,
                        "scenario-beta__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                    self._trial_row(
                        TRIAL_3_ID,
                        SCENARIO_3_ID,
                        "scenario-gamma__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                ]
                cursor = ""
            else:
                run_status = LiveRunStatus.RUNNING.value
                counts = {
                    "total": 3,
                    "queued": 2,
                    "running": 1,
                    "grading": 0,
                    "done": 0,
                    "passed": 0,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 0,
                    "not_started": 0,
                }
                if self.corrupt_snapshot_counts:
                    counts["done"] = 2
                trials = [
                    self._trial_row(
                        TRIAL_1_ID,
                        SCENARIO_1_ID,
                        "scenario-alpha__t1",
                        LiveTrialState.RUNNING.value,
                        None,
                        2,
                    ),
                    self._trial_row(
                        TRIAL_2_ID,
                        SCENARIO_2_ID,
                        "scenario-beta__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                    self._trial_row(
                        TRIAL_3_ID,
                        SCENARIO_3_ID,
                        "scenario-gamma__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                ]
                self._ensure_running_events()
                cursor = str(self._events_emitted[-1]["seq"])
            stop_obj = None
            stops: list[dict[str, Any]] = []
            ended_at = None
        else:
            self._stop_polls += 1
            if self._stop_polls == 1:
                run_status = LiveRunStatus.STOP_REQUESTED.value
                stop_obj = {
                    "status": RunStopStatus.REQUESTED.value,
                    "kind": "provider",
                    "provider": self.provider.value.title(),
                    "requested_at": "2026-12-04T10:01:00.000Z",
                    "confirmed_at": None,
                    "confirmed_by": None,
                    "reason": None,
                    "check_window_minutes": 5,
                    "cleanup_grace_minutes": 10,
                }
                stops = [stop_obj]
                ended_at = None
                counts = {
                    "total": 3,
                    "queued": 1,
                    "running": 1,
                    "grading": 0,
                    "done": 1,
                    "passed": 1,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 0,
                    "not_started": 0,
                }
                trials = [
                    self._trial_row(
                        TRIAL_1_ID,
                        SCENARIO_1_ID,
                        "scenario-alpha__t1",
                        LiveTrialState.DONE.value,
                        LiveTrialVerdict.PASSED.value,
                        2,
                    ),
                    self._trial_row(
                        TRIAL_2_ID,
                        SCENARIO_2_ID,
                        "scenario-beta__t1",
                        LiveTrialState.RUNNING.value,
                        None,
                        0,
                    ),
                    self._trial_row(
                        TRIAL_3_ID,
                        SCENARIO_3_ID,
                        "scenario-gamma__t1",
                        LiveTrialState.QUEUED.value,
                        None,
                        0,
                    ),
                ]
            else:
                run_status = self.stop_final_run_status
                stop_obj = {
                    "status": self.stop_final_status,
                    "kind": "provider",
                    "provider": self.provider.value.title(),
                    "requested_at": "2026-12-04T10:01:00.000Z",
                    "confirmed_at": (
                        "2026-12-04T10:01:12.000Z"
                        if self.stop_final_status == RunStopStatus.CONFIRMED.value
                        else None
                    ),
                    "confirmed_by": self.stop_final_confirmed_by,
                    "reason": None,
                    "check_window_minutes": 5,
                    "cleanup_grace_minutes": 10,
                }
                stops = [stop_obj]
                ended_at = "2026-12-04T10:01:12.000Z"
                counts = {
                    "total": 3,
                    "queued": 0,
                    "running": 0,
                    "grading": 0,
                    "done": 1,
                    "passed": 1,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 1,
                    "not_started": 1,
                }
                trial_2_verdict = (
                    LiveTrialVerdict.FAILED.value
                    if self.corrupt_stopped_trial_verdict
                    else None
                )
                trials = [
                    self._trial_row(
                        TRIAL_1_ID,
                        SCENARIO_1_ID,
                        "scenario-alpha__t1",
                        LiveTrialState.DONE.value,
                        LiveTrialVerdict.PASSED.value,
                        2,
                    ),
                    self._trial_row(
                        TRIAL_2_ID,
                        SCENARIO_2_ID,
                        "scenario-beta__t1",
                        LiveTrialState.INTERRUPTED.value,
                        trial_2_verdict,
                        1,
                    ),
                    self._trial_row(
                        TRIAL_3_ID,
                        SCENARIO_3_ID,
                        "scenario-gamma__t1",
                        LiveTrialState.NOT_STARTED.value,
                        None,
                        0,
                    ),
                ]
            cursor = (
                str(self._events_emitted[-1]["seq"]) if self._events_emitted else ""
            )

        snapshot: dict[str, Any] = {
            "cursor": cursor,
            "server_now": "2026-12-04T10:01:15.000Z",
            "run": {
                "test_execution_id": TEST_EXECUTION_ID,
                "run_test_id": RUN_TEST_ID,
                "environment_id": env_id,
                "ordinal": 1,
                "status": run_status,
                "started_at": "2026-12-04T10:00:00.000Z",
                "ended_at": ended_at,
                "last_event_at": "2026-12-04T10:01:10.000Z",
                "agent": {
                    "type_stage": "call",
                    "connector": connector,
                    "provider": connector,
                    "multi_agent": False,
                },
                "versions": self._base_versions(),
                "counts": counts,
                "critical": {"total": 1, "passed": counts["passed"], "failed": 0},
                "pause": None,
                "stop": stop_obj,
                "stops": stops,
                "resume": {
                    "resumable": run_status == LiveRunStatus.STOPPED.value,
                    "finished": 1
                    if run_status == LiveRunStatus.STOPPED.value
                    else None,
                    "unfinished": 2
                    if run_status == LiveRunStatus.STOPPED.value
                    else None,
                    "history": [],
                },
                "epoch": None,
                "group": None,
                "listen_live": {
                    "available": bool(self.listen_payload.get("available")),
                    "reason": self.listen_payload.get("reason"),
                },
            },
            "trials": trials,
        }
        if (
            self.validate_serializers
            and not self.corrupt_snapshot_counts
            and not self.corrupt_stopped_trial_verdict
        ):
            LiveRunSnapshotSerializer(data=snapshot).is_valid(raise_exception=True)
        return snapshot

    def _build_completed_snapshot(
        self, *, connector: str, env_id: str
    ) -> dict[str, Any]:
        return {
            "cursor": "",
            "server_now": "2026-12-04T10:02:00.000Z",
            "run": {
                "test_execution_id": TEST_EXECUTION_ID,
                "run_test_id": RUN_TEST_ID,
                "environment_id": env_id,
                "ordinal": 1,
                "status": LiveRunStatus.COMPLETED.value,
                "started_at": "2026-12-04T10:00:00.000Z",
                "ended_at": "2026-12-04T10:02:00.000Z",
                "last_event_at": "2026-12-04T10:01:58.000Z",
                "agent": {
                    "type_stage": "call",
                    "connector": connector,
                    "provider": connector,
                    "multi_agent": False,
                },
                "versions": self._base_versions(),
                "counts": {
                    "total": 3,
                    "queued": 0,
                    "running": 0,
                    "grading": 0,
                    "done": 3,
                    "passed": 3,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 0,
                    "not_started": 0,
                },
                "critical": {"total": 1, "passed": 1, "failed": 0},
                "pause": None,
                "stop": None,
                "stops": [],
                "resume": {
                    "resumable": False,
                    "finished": None,
                    "unfinished": None,
                    "history": [],
                },
                "epoch": None,
                "group": None,
                "listen_live": {"available": False, "reason": "call_ended"},
            },
            "trials": [
                self._trial_row(
                    TRIAL_1_ID,
                    SCENARIO_1_ID,
                    "scenario-alpha__t1",
                    LiveTrialState.DONE.value,
                    LiveTrialVerdict.PASSED.value,
                    2,
                ),
                self._trial_row(
                    TRIAL_2_ID,
                    SCENARIO_2_ID,
                    "scenario-beta__t1",
                    LiveTrialState.DONE.value,
                    LiveTrialVerdict.PASSED.value,
                    2,
                ),
                self._trial_row(
                    TRIAL_3_ID,
                    SCENARIO_3_ID,
                    "scenario-gamma__t1",
                    LiveTrialState.DONE.value,
                    LiveTrialVerdict.PASSED.value,
                    2,
                ),
            ],
        }

    def _trial_row(
        self,
        call_execution_id: str,
        scenario_id: str,
        scenario_key: str,
        state: str,
        verdict: str | None,
        turn_count: int,
    ) -> dict[str, Any]:
        return {
            "call_execution_id": call_execution_id,
            "scenario_id": scenario_id,
            "scenario_key": scenario_key,
            "scenario_name": scenario_key.split("__")[0],
            "persona_label": "Caller",
            "trial_index": 1,
            "critical": call_execution_id == TRIAL_1_ID,
            "state": state,
            "verdict": verdict,
            "ended_reason": None,
            "started_at": (
                "2026-12-04T10:00:05.000Z"
                if state != LiveTrialState.NOT_STARTED.value
                else None
            ),
            "ended_at": (
                "2026-12-04T10:00:55.000Z"
                if state == LiveTrialState.DONE.value
                else None
            ),
            "turn_count": turn_count,
        }

    def _ensure_running_events(self) -> None:
        if self._events_emitted:
            return
        monitor_payload: dict[str, Any] = {
            "scenario_key": "scenario-alpha__t1",
            "provider": "vapi",
            "expires_at": "2026-12-04T10:30:00.000Z",
            "redacted": not self.unredacted_call_monitor,
        }
        if self.leak_listen_in_events:
            monitor_payload["listen_url"] = (
                self.listen_payload.get("url")
                or self.listen_payload.get("livekit_token")
                or VAPI_SECRET_LISTEN_URL
            )

        events: list[dict[str, Any]] = [
            {
                "seq": 1,
                "type": LiveViewEventType.SCENARIO_STARTED.value,
                "at": "2026-12-04T10:00:05.000Z",
                "scenario_key": "scenario-alpha__t1",
                "payload": {"scenario_key": "scenario-alpha__t1"},
            },
            {
                "seq": 2,
                "type": LiveViewEventType.CALL_CONNECTED.value,
                "at": "2026-12-04T10:00:06.000Z",
                "scenario_key": "scenario-alpha__t1",
                "payload": {"scenario_key": "scenario-alpha__t1"},
            },
            {
                "seq": 3,
                "type": LiveViewEventType.CALL_MONITOR.value,
                "at": "2026-12-04T10:00:07.000Z",
                "scenario_key": "scenario-alpha__t1",
                "payload": monitor_payload,
            },
        ]
        if self.emit_event_turns:
            events.append(
                {
                    "seq": 4,
                    "type": LiveViewEventType.SCENARIO_TURN.value,
                    "at": "2026-12-04T10:00:10.000Z",
                    "scenario_key": "scenario-alpha__t1",
                    "payload": {
                        "scenario_key": "scenario-alpha__t1",
                        "turn": 0,
                        "role": "caller",
                        "participant": "Caller",
                        "start_ms": 0,
                        "end_ms": 1400,
                        "text": "Hi, I need help with my invoice.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                }
            )
        self._events_emitted = events

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse:
        normalized_headers = dict(headers or {})
        self.requests_seen.append((method, url, normalized_headers))

        if url.startswith((VAPI_API_BASE_URL, RETELL_API_BASE_URL)):
            return HttpResponse(
                status_code=self.preflight_status,
                body={"id": "assistant-ok"}
                if self.preflight_status == 200
                else {"error": "unauthorized"},
                text="",
            )

        if method == "GET" and (
            url.endswith(f"/harness-environments/{VAPI_ENV_ID}/")
            or url.endswith(f"/harness-environments/{RETELL_ENV_ID}/")
        ):
            return HttpResponse(
                status_code=200,
                body={
                    "id": (
                        VAPI_ENV_ID
                        if self.provider == LiveProviderName.VAPI
                        else RETELL_ENV_ID
                    ),
                    "scenarios": list(self.environment_scenarios),
                },
                text="",
            )

        if method == "POST" and url.endswith("/run/"):
            assert "Idempotency-Key" in normalized_headers
            self.run_post_bodies.append(dict(json_body or {}))
            if self.run_submit_unconfirmed:
                return HttpResponse(
                    status_code=202,
                    body={
                        "code": RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value,
                        "idempotency_key": normalized_headers["Idempotency-Key"],
                    },
                    text="",
                )
            body = {
                "environment_id": (
                    VAPI_ENV_ID
                    if self.provider == LiveProviderName.VAPI
                    else RETELL_ENV_ID
                ),
                "job_id": JOB_ID,
                "run_id": RUN_ID,
                "run_test_id": RUN_TEST_ID,
                "test_execution_id": TEST_EXECUTION_ID,
                "scenario_count": self.run_response_scenario_count,
                "trials": 1,
                "total_calls": self.run_response_total_calls,
                "state": "queued",
                "stage": "provisioning",
                "versions": {
                    "agent": None,
                    "environment": None,
                    "suite": None,
                    "split": None,
                    "locked_version": None,
                },
                "warnings": [],
                "selection": None,
            }
            if self.validate_serializers:
                HarnessRunCreateResponseSerializer(data=body).is_valid(
                    raise_exception=True
                )
            return HttpResponse(status_code=202, body=body, text="")

        if method == "GET" and url.endswith("/live/"):
            return HttpResponse(status_code=200, body=self._build_snapshot(), text="")

        if method == "GET" and url.endswith("/live/events/"):
            after_seq = int((params or {}).get("after") or 0)
            sliced = [
                event for event in self._events_emitted if event["seq"] > after_seq
            ]
            cursor = str(sliced[-1]["seq"]) if sliced else str(after_seq or "")
            body = {"events": sliced, "cursor": cursor, "has_more": False}
            if self.validate_serializers:
                LiveRunEventsResponseSerializer(data=body).is_valid(
                    raise_exception=True
                )
            return HttpResponse(status_code=200, body=body, text="")

        if method == "GET" and f"/live/trials/{TRIAL_1_ID}/" in url:
            turns = (
                [
                    {
                        "scenario_key": "scenario-alpha__t1",
                        "turn": 0,
                        "role": "caller",
                        "participant": "Caller",
                        "start_ms": 0,
                        "end_ms": 1400,
                        "text": "Hi, I need help with my invoice.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                    {
                        "scenario_key": "scenario-alpha__t1",
                        "turn": 1,
                        "role": "agent",
                        "participant": "Support Agent",
                        "start_ms": 1500,
                        "end_ms": 3200,
                        "text": "Sure, I can check that invoice right now.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                ]
                if self.emit_trial_turns
                else []
            )
            if self._cancelled and self._stop_polls >= 2:
                listen_resp: dict[str, Any] = (
                    dict(self.listen_payload)
                    if self.stopped_done_trial_listen_available
                    else {
                        "available": False,
                        "url": None,
                        "reason": "call_ended",
                    }
                )
                return HttpResponse(
                    status_code=200,
                    body={
                        "turns": turns,
                        "subgoals": [],
                        "evals": [],
                        "recording": None,
                        "listen": listen_resp,
                        "final": self.stopped_done_trial_final,
                    },
                    text="",
                )
            return HttpResponse(
                status_code=200,
                body={
                    "turns": turns,
                    "subgoals": [],
                    "evals": [],
                    "recording": None,
                    "listen": dict(self.listen_payload),
                    "final": self.trial_evidence_final,
                },
                text="",
            )

        if method == "POST" and url.endswith("/cancel/"):
            self.cancel_calls += 1
            self._cancelled = True
            body = {
                "success": True,
                "message": "Cancellation requested.",
                "test_execution_id": TEST_EXECUTION_ID,
            }
            if self.validate_serializers:
                CancelTestExecutionResponseSerializer(data=body).is_valid(
                    raise_exception=True
                )
            return HttpResponse(status_code=200, body=body, text="")

        if method == "POST" and url.endswith("/share/"):
            self.share_create_calls += 1
            body = {
                "token": "public-share-token-xyz",
                "url": "https://app.futureagi.com/shared/runs/public-share-token-xyz",
                "expires_at": "2026-12-05T10:01:15.000Z",
                "created_at": "2026-12-04T10:01:15.000Z",
            }
            if self.validate_serializers:
                RunShareResponseSerializer(data=body).is_valid(raise_exception=True)
            return HttpResponse(status_code=201, body=body, text="")

        if method == "GET" and "/simulate/v3/shared-runs/" in url:
            assert "Authorization" not in normalized_headers
            share_body: dict[str, Any] = {
                "test_execution_id": TEST_EXECUTION_ID,
                "environment_name": f"Nightly {self.provider.value.title()} Sandbox",
                "ordinal": 1,
                "status": LiveRunStatus.STOPPED.value,
                "started_at": "2026-12-04T10:00:00.000Z",
                "ended_at": "2026-12-04T10:01:12.000Z",
                "versions": self._base_versions(),
                "counts": {
                    "total": 3,
                    "queued": 0,
                    "running": 0,
                    "grading": 0,
                    "done": 1,
                    "passed": 1,
                    "failed": 0,
                    "not_scored": 0,
                    "interrupted": 1,
                    "not_started": 1,
                },
                "critical": {"total": 1, "passed": 1, "failed": 0},
                "stops": [
                    {
                        "status": RunStopStatus.CONFIRMED.value,
                        "kind": "provider",
                        "provider": self.provider.value.title(),
                        "requested_at": "2026-12-04T10:01:00.000Z",
                        "confirmed_at": "2026-12-04T10:01:12.000Z",
                        "confirmed_by": "provider_call_ended",
                        "reason": None,
                        "check_window_minutes": 5,
                        "cleanup_grace_minutes": 10,
                    }
                ],
                "trials": [
                    self._trial_row(
                        TRIAL_1_ID,
                        SCENARIO_1_ID,
                        "scenario-alpha__t1",
                        LiveTrialState.DONE.value,
                        LiveTrialVerdict.PASSED.value,
                        2,
                    ),
                    self._trial_row(
                        TRIAL_2_ID,
                        SCENARIO_2_ID,
                        "scenario-beta__t1",
                        LiveTrialState.INTERRUPTED.value,
                        None,
                        1,
                    ),
                    self._trial_row(
                        TRIAL_3_ID,
                        SCENARIO_3_ID,
                        "scenario-gamma__t1",
                        LiveTrialState.NOT_STARTED.value,
                        None,
                        0,
                    ),
                ],
                "shared_at": "2026-12-04T10:01:15.000Z",
                "expires_at": "2026-12-05T10:01:15.000Z",
            }
            if self.leak_listen_in_share:
                leaked_secret = (
                    self.listen_payload.get("url")
                    or self.listen_payload.get("livekit_token")
                    or VAPI_SECRET_LISTEN_URL
                )
                share_body["environment_name"] = f"Leaked {leaked_secret}"
            if self.leak_forbidden_key_in_share:
                share_body["listen_live"] = {"available": False, "reason": "call_ended"}
            if (
                self.validate_serializers
                and not self.leak_listen_in_share
                and not self.leak_forbidden_key_in_share
            ):
                SharedRunReportResponseSerializer(data=share_body).is_valid(
                    raise_exception=True
                )
            return HttpResponse(status_code=200, body=share_body, text="")

        if method == "DELETE" and url.endswith("/share/"):
            self.share_delete_calls += 1
            return HttpResponse(status_code=204, body=None, text="")

        raise AssertionError(f"Unexpected stub request: {method} {url}")


class TestLiveProviderOptInGatingAndConfig:
    @pytest.mark.parametrize("raw_value", [None, "", "0", "false", "true"])
    def test_opt_in_gate_disabled_unless_explicitly_one(
        self, raw_value: str | None
    ) -> None:
        env: dict[str, str] = {}
        if raw_value is not None:
            env[LIVE_VIEW_LIVE_ENV_VAR] = raw_value
        assert is_live_provider_lane_enabled(env) is False
        assert load_live_provider_lane_config(env) is None

    def test_missing_platform_env_vars_fail_fast_without_echoing_secret(self) -> None:
        env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "ftp://invalid-scheme",
            LIVE_VIEW_WORKSPACE_ID_ENV_VAR: "not-a-uuid",
        }
        with pytest.raises(LiveProviderConfigError) as exc_info:
            load_live_provider_lane_config(env)
        message = str(exc_info.value)
        assert LIVE_VIEW_BASE_URL_ENV_VAR in message
        assert LIVE_VIEW_AUTH_TOKEN_ENV_VAR in message
        assert LIVE_VIEW_WORKSPACE_ID_ENV_VAR in message

    def test_no_provider_credentials_fails_fast_with_clear_env_names(self) -> None:
        env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "top-secret-bearer-token",
        }
        with pytest.raises(LiveProviderConfigError) as exc_info:
            load_live_provider_lane_config(env)
        message = str(exc_info.value)
        assert LIVE_VIEW_VAPI_API_KEY_ENV_VAR in message
        assert LIVE_VIEW_RETELL_API_KEY_ENV_VAR in message
        assert "top-secret-bearer-token" not in message

    def test_partial_provider_credentials_fail_fast(self) -> None:
        env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-secret-key",
        }
        with pytest.raises(LiveProviderConfigError) as exc_info:
            load_live_provider_lane_config(env)
        message = str(exc_info.value)
        assert LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR in message
        assert LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR in message
        assert "vapi-secret-key" not in message

    def test_explicit_provider_filter_and_scenario_count_validation(self) -> None:
        bad_provider_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_PROVIDERS_ENV_VAR: "bland",
        }
        with pytest.raises(LiveProviderConfigError, match="unsupported provider"):
            load_live_provider_lane_config(bad_provider_env)

        wrong_scenarios_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_PROVIDERS_ENV_VAR: "vapi",
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst-1",
            LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR: "only-one,only-two",
        }
        with pytest.raises(
            LiveProviderConfigError, match="exactly 3 distinct scenario ID"
        ):
            load_live_provider_lane_config(wrong_scenarios_env)

        duplicate_scenarios_env = {
            **wrong_scenarios_env,
            LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR: "s1, s1, s2",
        }
        with pytest.raises(LiveProviderConfigError, match="distinct scenario IDs"):
            load_live_provider_lane_config(duplicate_scenarios_env)

    def test_default_and_all_provider_mode_require_both_vapi_and_retell(self) -> None:
        vapi_only_default_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com/",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst-1",
        }
        with pytest.raises(LiveProviderConfigError) as exc_info:
            load_live_provider_lane_config(vapi_only_default_env)
        message = str(exc_info.value)
        assert LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR in message
        assert LIVE_VIEW_RETELL_API_KEY_ENV_VAR in message
        assert LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR in message

        explicit_both_missing_retell = {
            **vapi_only_default_env,
            LIVE_VIEW_PROVIDERS_ENV_VAR: "vapi,retell",
        }
        with pytest.raises(
            LiveProviderConfigError, match=LIVE_VIEW_RETELL_API_KEY_ENV_VAR
        ):
            load_live_provider_lane_config(explicit_both_missing_retell)

    def test_t17_sources_are_required_when_live_enabled(self, tmp_path: Path) -> None:
        base_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_PROVIDERS_ENV_VAR: "vapi",
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst-1",
        }
        with pytest.raises(LiveProviderConfigError) as exc_both:
            load_live_provider_lane_config(base_env)
        both_msg = str(exc_both.value)
        assert LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR in both_msg
        assert LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR in both_msg

        with pytest.raises(
            LiveProviderConfigError, match=LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR
        ):
            load_live_provider_lane_config(
                {
                    **base_env,
                    LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR: "postgresql://ro:pw@db.example:5432/futureagi",
                }
            )

        log_file = tmp_path / "worker.log"
        log_file.write_text("ready\n", encoding="utf-8")
        with pytest.raises(
            LiveProviderConfigError, match=LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR
        ):
            load_live_provider_lane_config(
                {**base_env, LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR: str(log_file)}
            )

        with pytest.raises(LiveProviderConfigError) as exc_bad_dsn:
            load_live_provider_lane_config(
                {
                    **base_env,
                    LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR: "mysql://user:secret-dsn-pass@db.example/db",
                    LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR: "ftp://bad-log-host",
                }
            )
        bad_msg = str(exc_bad_dsn.value)
        assert LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR in bad_msg
        assert LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR in bad_msg
        assert "secret-dsn-pass" not in bad_msg

    def test_single_explicit_and_dual_provider_configs_parse_cleanly(
        self, tmp_path: Path
    ) -> None:
        server_log = tmp_path / "platform.log"
        server_log.write_text("server started\n", encoding="utf-8")

        single_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com/",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_WORKSPACE_ID_ENV_VAR: WORKSPACE_ID,
            LIVE_VIEW_PROVIDERS_ENV_VAR: "vapi",
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst-1",
            LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR: "s1, s2, s3",
            LIVE_VIEW_VERIFY_RAW_DB_EVENTS_ENV_VAR: "1",
            LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR: str(server_log),
        }
        single_config = load_live_provider_lane_config(single_env)
        assert single_config is not None
        assert single_config.base_url == "https://staging.futureagi.com"
        assert set(single_config.providers.keys()) == {LiveProviderName.VAPI}
        assert single_config.providers[LiveProviderName.VAPI].scenario_ids == (
            "s1",
            "s2",
            "s3",
        )
        assert single_config.verify_raw_db_events is True
        assert single_config.server_log_paths == (str(server_log),)

        dual_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com/",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_WORKSPACE_ID_ENV_VAR: WORKSPACE_ID,
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst-1",
            LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR: "s1, s2, s3",
            LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR: RETELL_ENV_ID,
            LIVE_VIEW_RETELL_API_KEY_ENV_VAR: "retell-key",
            LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR: "retell-agent-1",
            LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR: "postgresql://ro:pw@db.example:5432/futureagi",
            LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR: "https://logs.example/query",
            LIVE_VIEW_SERVER_LOG_AUTH_TOKEN_ENV_VAR: "log-token-1",
        }
        dual_config = load_live_provider_lane_config(dual_env)
        assert dual_config is not None
        assert set(dual_config.providers.keys()) == {
            LiveProviderName.VAPI,
            LiveProviderName.RETELL,
        }
        assert (
            dual_config.raw_events_db_url
            == "postgresql://ro:pw@db.example:5432/futureagi"
        )
        assert dual_config.server_log_query_url == "https://logs.example/query"
        assert dual_config.server_log_auth_token == "log-token-1"


class TestLiveProviderLaneRunnerHappyPaths:
    def test_vapi_three_scenario_lane_passes_and_verifies_t17(self) -> None:
        config, target = _make_lane_config(provider=LiveProviderName.VAPI)
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)
        ws_probe = _StubWebSocketProbe()
        clock = [0.0]

        def advance_sleep(seconds: float) -> None:
            clock[0] += seconds

        runner = _make_runner(
            config,
            http_transport=platform,
            ws_probe=ws_probe,
            sleep_fn=advance_sleep,
            monotonic_fn=lambda: clock[0],
        )
        result = runner.run_provider(target)

        assert result.provider == LiveProviderName.VAPI
        assert result.test_execution_id == TEST_EXECUTION_ID
        assert result.scenario_count == 3
        assert result.turns.observed_while_running is True
        assert result.turns.final_was_false is True
        assert result.turns.trial_turns_count == 2
        assert result.turns.event_turns_count == 1
        assert result.listen.outcome == ListenCheckOutcome.VAPI_WS_VERIFIED
        assert result.listen.mode == LiveListenTransportMode.VAPI_WS.value
        assert result.listen.ws_handshake_ok is True
        assert result.listen.redacted_url == "wss://listen.vapi.example/<redacted>"
        assert ws_probe.probed_urls == [VAPI_SECRET_LISTEN_URL]
        assert result.stop.observed_stop_requested is True
        assert result.stop.confirmed is True
        assert result.stop.final_status == LiveRunStatus.STOPPED.value
        assert result.stop.stop_status == RunStopStatus.CONFIRMED.value
        assert result.stop.confirmed_by == "provider_call_ended"
        assert result.stop.finished_trial_count == 1
        assert result.stop.unfinished_trial_count == 2
        assert result.stop.verified_final_receipt_count == 1
        assert result.t17.share_checked is True
        assert result.t17.raw_db_events_checked is True
        assert result.t17.server_logs_checked is True
        assert result.share_checked is True
        assert result.raw_db_events_checked is True
        assert result.server_logs_checked is True
        assert platform.run_post_bodies == [
            {
                "trials": 1,
                "scenario_ids": [
                    "scenario-alpha",
                    "scenario-beta",
                    "scenario-gamma",
                ],
            }
        ]
        assert platform.cancel_calls == 1
        assert platform.share_create_calls == 1
        assert platform.share_delete_calls == 1

    def test_auto_selects_exactly_three_distinct_runnable_scenarios_when_omitted(
        self,
    ) -> None:
        config, target = _make_lane_config(
            provider=LiveProviderName.VAPI,
            scenario_ids=None,
        )
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)
        runner = _make_runner(config, http_transport=platform)
        result = runner.run_provider(target)
        assert result.scenario_count == 3
        assert platform.run_post_bodies == [
            {
                "trials": 1,
                "scenario_ids": [
                    "scenario-alpha",
                    "scenario-beta",
                    "scenario-gamma",
                ],
            }
        ]

    def test_vapi_pre_b14_listen_payload_without_mode_succeeds(self) -> None:
        config, target = _make_lane_config(provider=LiveProviderName.VAPI)
        platform = _StubLiveProviderPlatform(
            provider=LiveProviderName.VAPI,
            listen_payload={
                "available": True,
                "url": VAPI_SECRET_LISTEN_URL,
                "reason": None,
            },
        )
        ws_probe = _StubWebSocketProbe()
        runner = _make_runner(config, http_transport=platform, ws_probe=ws_probe)
        result = runner.run_provider(target)
        assert result.listen.outcome == ListenCheckOutcome.VAPI_WS_VERIFIED
        assert result.listen.ws_handshake_ok is True
        assert result.stop.confirmed is True

    def test_retell_three_scenario_lane_verifies_livekit_hidden_subscribe_only_jwt(
        self,
    ) -> None:
        config, target = _make_lane_config(
            provider=LiveProviderName.RETELL,
            require_livekit_listen=True,
        )
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.RETELL)
        ws_probe = _StubWebSocketProbe()
        runner = _make_runner(config, http_transport=platform, ws_probe=ws_probe)
        result = runner.run_provider(target)

        assert result.provider == LiveProviderName.RETELL
        assert result.turns.observed_while_running is True
        assert result.listen.outcome == ListenCheckOutcome.LIVEKIT_TOKEN_VERIFIED
        assert result.listen.mode == LiveListenTransportMode.LIVEKIT.value
        assert result.listen.livekit_room == "sim-live-room-1"
        assert result.listen.livekit_hidden is True
        assert result.listen.livekit_subscribe_only is True
        assert result.stop.confirmed is True
        assert result.t17.raw_db_events_checked is True
        assert result.t17.server_logs_checked is True
        assert ws_probe.probed_urls == []

    def test_retell_pre_b14_provider_unsupported_respects_require_flag(self) -> None:
        pre_b14_listen = {
            "available": False,
            "url": None,
            "reason": "provider_unsupported",
        }
        config_optional, target = _make_lane_config(
            provider=LiveProviderName.RETELL,
            require_livekit_listen=False,
        )
        platform_optional = _StubLiveProviderPlatform(
            provider=LiveProviderName.RETELL,
            listen_payload=pre_b14_listen,
        )
        result = _make_runner(
            config_optional, http_transport=platform_optional
        ).run_provider(target)
        assert result.listen.outcome == ListenCheckOutcome.NOT_AVAILABLE_PRE_B14
        assert result.stop.confirmed is True

        config_required, target_req = _make_lane_config(
            provider=LiveProviderName.RETELL,
            require_livekit_listen=True,
        )
        platform_required = _StubLiveProviderPlatform(
            provider=LiveProviderName.RETELL,
            listen_payload=pre_b14_listen,
        )
        with pytest.raises(ListenLiveError, match="LiveKit Listen Live required"):
            _make_runner(
                config_required, http_transport=platform_required
            ).run_provider(target_req)
        assert platform_required.cancel_calls == 1


class TestLiveProviderLaneRunnerFailureDetection:
    def test_catches_missing_live_turns_before_terminal(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(
            complete_before_turns=True,
            emit_trial_turns=False,
            emit_event_turns=False,
        )
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(LiveTurnsAssertionError, match="before live turns arrived"):
            runner.run_provider(target)

    def test_catches_turns_missing_from_live_events(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(emit_event_turns=False)
        clock = [0.0]

        def tick(seconds: float) -> None:
            clock[0] += max(seconds, 6.0)

        runner = _make_runner(
            config,
            http_transport=platform,
            sleep_fn=tick,
            monotonic_fn=lambda: clock[0],
        )
        with pytest.raises(LiveTurnsAssertionError, match="Timed out"):
            runner.run_provider(target)
        assert platform.cancel_calls == 1

    def test_catches_turns_arriving_only_after_receipt_final_true(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(trial_evidence_final=True)
        clock = [0.0]

        def tick(seconds: float) -> None:
            clock[0] += max(seconds, 6.0)

        runner = _make_runner(
            config,
            http_transport=platform,
            sleep_fn=tick,
            monotonic_fn=lambda: clock[0],
        )
        with pytest.raises(LiveTurnsAssertionError):
            runner.run_provider(target)

    @pytest.mark.parametrize(
        ("final_run_status", "final_stop_status", "confirmed_by"),
        [
            (
                LiveRunStatus.STOP_UNCONFIRMED.value,
                RunStopStatus.UNCONFIRMED.value,
                "provider_call_open",
            ),
            (
                LiveRunStatus.CLEANUP_FAILED.value,
                RunStopStatus.CLEANUP_FAILED.value,
                "cleanup_failed",
            ),
            (
                LiveRunStatus.STOPPED.value,
                RunStopStatus.UNCONFIRMED.value,
                "provider_call_open",
            ),
        ],
    )
    def test_catches_unconfirmed_stop_or_cleanup_failed(
        self,
        final_run_status: str,
        final_stop_status: str,
        confirmed_by: str,
    ) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(
            stop_final_run_status=final_run_status,
            stop_final_status=final_stop_status,
            stop_final_confirmed_by=confirmed_by,
        )
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(StopConfirmationError):
            runner.run_provider(target)

    def test_catches_unfinished_trial_verdict_corruption_after_stop(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(corrupt_stopped_trial_verdict=True)
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(SnapshotInvariantError, match="verdict=None"):
            runner.run_provider(target)

    @pytest.mark.parametrize(
        ("leak_url", "unredacted"),
        [(True, False), (False, True)],
    )
    def test_catches_listen_url_leak_in_events_without_echoing_secret(
        self,
        leak_url: bool,
        unredacted: bool,
    ) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(
            leak_listen_in_events=leak_url,
            unredacted_call_monitor=unredacted,
        )
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(ListenLeakError) as exc_info:
            runner.run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)
        assert VAPI_SECRET_LISTEN_URL.split("?", 1)[0] not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("leak_url", "leak_key"),
        [(True, False), (False, True)],
    )
    def test_catches_share_payload_leak_and_still_revokes_share(
        self,
        leak_url: bool,
        leak_key: bool,
    ) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(
            leak_listen_in_share=leak_url,
            leak_forbidden_key_in_share=leak_key,
        )
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(ListenLeakError) as exc_info:
            runner.run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)
        assert platform.share_create_calls == 1
        assert platform.share_delete_calls == 1

    def test_catches_invalid_ws_scheme_and_failed_handshake_and_cancels_run(
        self,
    ) -> None:
        config, target = _make_lane_config()
        platform_bad_scheme = _StubLiveProviderPlatform(
            listen_payload={
                "available": True,
                "mode": LiveListenTransportMode.VAPI_WS.value,
                "url": "ws://insecure.vapi.example/secret-token",
                "reason": None,
            }
        )
        with pytest.raises(ListenLiveError, match="wss://"):
            _make_runner(config, http_transport=platform_bad_scheme).run_provider(
                target
            )
        assert platform_bad_scheme.cancel_calls == 1

        platform_rejected = _StubLiveProviderPlatform()
        failed_probe = _StubWebSocketProbe(
            result=WebSocketHandshakeResult(
                connected=False,
                error="InvalidStatus connecting to wss://listen.vapi.example/<redacted>",
            )
        )
        with pytest.raises(ListenLiveError) as exc_info:
            _make_runner(
                config,
                http_transport=platform_rejected,
                ws_probe=failed_probe,
            ).run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)
        assert platform_rejected.cancel_calls == 1

    @pytest.mark.parametrize(
        ("overrides", "expected_fragment"),
        [
            ({"hidden": False}, "video.hidden=True"),
            ({"can_publish": True}, "video.canPublish=False"),
            ({"can_publish_data": True}, "video.canPublishData=False"),
            ({"can_subscribe": False}, "video.canSubscribe=True"),
            ({"room_join": False}, "video.roomJoin=True"),
            ({"room": ""}, "video.room"),
            ({"exp": FIXED_NOW_EPOCH - 5}, "expired"),
            ({"exp": FIXED_NOW_EPOCH + 7200}, "TTL"),
        ],
    )
    def test_catches_invalid_livekit_jwt_claims(
        self,
        overrides: dict[str, Any],
        expected_fragment: str,
    ) -> None:
        token = _build_livekit_jwt(**overrides)
        payload = {
            "available": True,
            "mode": LiveListenTransportMode.LIVEKIT.value,
            "livekit_url": "wss://livekit.example.com",
            "livekit_token": token,
        }
        with pytest.raises(ListenLiveError, match=expected_fragment):
            validate_livekit_listen_payload(payload, now_epoch=FIXED_NOW_EPOCH)

        malformed = {
            "available": True,
            "mode": LiveListenTransportMode.LIVEKIT.value,
            "livekit_url": "wss://livekit.example.com",
            "livekit_token": "not-a-valid-jwt",
        }
        with pytest.raises(ListenLiveError, match="not a valid JWT"):
            validate_livekit_listen_payload(malformed, now_epoch=FIXED_NOW_EPOCH)

    def test_catches_provider_preflight_failure_before_creating_run(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(preflight_status=401)
        runner = _make_runner(config, http_transport=platform)
        with pytest.raises(ProviderPreflightError, match="HTTP 401"):
            runner.run_provider(target)
        assert not any(url.endswith("/run/") for _, url, _ in platform.requests_seen)

    def test_catches_run_submit_unconfirmed_and_count_invariant_violation(self) -> None:
        config, target = _make_lane_config()
        platform_unconfirmed = _StubLiveProviderPlatform(run_submit_unconfirmed=True)
        with pytest.raises(LiveProviderLaneError, match="run_submit_unconfirmed"):
            _make_runner(config, http_transport=platform_unconfirmed).run_provider(
                target
            )

        platform_bad_counts = _StubLiveProviderPlatform(corrupt_snapshot_counts=True)
        with pytest.raises(SnapshotInvariantError, match="Count invariant violated"):
            _make_runner(config, http_transport=platform_bad_counts).run_provider(
                target
            )
        assert platform_bad_counts.cancel_calls == 1

    def test_catches_secret_leak_in_logs(self) -> None:
        with pytest.raises(ListenLeakError) as exc_info:
            assert_no_secret_leak_in_logs(
                [f"connected to {VAPI_SECRET_LISTEN_URL}"],
                forbidden_secrets=[VAPI_SECRET_LISTEN_URL],
            )
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)

    def test_runner_catches_root_logger_secret_leak_during_run(self) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)

        class _LeakyWebSocketProbe:
            def verify_handshake(
                self,
                url: str,
                *,
                timeout_seconds: float = 15.0,
            ) -> WebSocketHandshakeResult:
                logging.getLogger("urllib3.connectionpool").warning(
                    "Simulated leaked url: %s", url
                )
                return WebSocketHandshakeResult(connected=True)

        runner = _make_runner(
            config,
            http_transport=platform,
            ws_probe=_LeakyWebSocketProbe(),
        )
        with pytest.raises(ListenLeakError) as exc_info:
            runner.run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)
        assert VAPI_SECRET_LISTEN_URL.split("?", 1)[0] not in str(exc_info.value)

    def test_default_websocket_probe_validates_scheme_success_and_redacts_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        probe = DefaultWebSocketProbe()
        bad_scheme = probe.verify_handshake("ws://insecure.example/secret")
        assert bad_scheme.connected is False
        assert "wss://" in (bad_scheme.error or "")

        opened: list[tuple[str, float, float]] = []

        class _FakeConnection:
            subprotocol = "vapi-audio"

        @contextmanager
        def _fake_connect(
            url: str,
            *,
            open_timeout: float,
            close_timeout: float,
        ):
            opened.append((url, open_timeout, close_timeout))
            yield _FakeConnection()

        monkeypatch.setattr(
            "simulate.testing.live_provider_lane.websocket_connect",
            _fake_connect,
        )
        ok_result = probe.verify_handshake(VAPI_SECRET_LISTEN_URL, timeout_seconds=12.0)
        assert ok_result.connected is True
        assert ok_result.subprotocol == "vapi-audio"
        assert opened == [(VAPI_SECRET_LISTEN_URL, 12.0, 5.0)]

        def _failing_connect(
            url: str,
            *,
            open_timeout: float,
            close_timeout: float,
        ):
            raise WebSocketException(f"handshake failed for {url}")

        monkeypatch.setattr(
            "simulate.testing.live_provider_lane.websocket_connect",
            _failing_connect,
        )
        failed_result = probe.verify_handshake(
            VAPI_SECRET_LISTEN_URL, timeout_seconds=5.0
        )
        assert failed_result.connected is False
        assert failed_result.error is not None
        assert "wss://listen.vapi.example/<redacted>" in failed_result.error
        assert VAPI_SECRET_LISTEN_URL not in failed_result.error
        assert "topsecret" not in failed_result.error

    def test_e2e_entrypoint_skips_when_disabled_and_fails_fast_when_misconfigured(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        e2e_case = TestLiveProviderE2ELane()
        monkeypatch.delenv(LIVE_VIEW_LIVE_ENV_VAR, raising=False)
        with pytest.raises(pytest.skip.Exception, match="LIVE_VIEW_LIVE=1"):
            e2e_case.test_live_provider_e2e_three_scenario_run(LiveProviderName.VAPI)

        monkeypatch.setenv(LIVE_VIEW_LIVE_ENV_VAR, "1")
        monkeypatch.delenv(LIVE_VIEW_BASE_URL_ENV_VAR, raising=False)
        monkeypatch.delenv(LIVE_VIEW_AUTH_TOKEN_ENV_VAR, raising=False)
        with pytest.raises(LiveProviderConfigError, match=LIVE_VIEW_BASE_URL_ENV_VAR):
            e2e_case.test_live_provider_e2e_three_scenario_run(LiveProviderName.VAPI)

        monkeypatch.setenv(LIVE_VIEW_BASE_URL_ENV_VAR, "https://staging.futureagi.com")
        monkeypatch.setenv(LIVE_VIEW_AUTH_TOKEN_ENV_VAR, "token-1")
        monkeypatch.setenv(LIVE_VIEW_PROVIDERS_ENV_VAR, "vapi")
        monkeypatch.setenv(LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR, VAPI_ENV_ID)
        monkeypatch.setenv(LIVE_VIEW_VAPI_API_KEY_ENV_VAR, "vapi-key")
        monkeypatch.setenv(LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR, "vapi-asst")
        monkeypatch.setenv(
            LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR,
            "postgresql://ro:pw@db.example:5432/futureagi",
        )
        monkeypatch.setenv(
            LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR,
            "https://logs.example/query",
        )
        monkeypatch.delenv(LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR, raising=False)
        monkeypatch.delenv(LIVE_VIEW_RETELL_API_KEY_ENV_VAR, raising=False)
        monkeypatch.delenv(LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR, raising=False)
        with pytest.raises(pytest.skip.Exception, match="not configured/selected"):
            e2e_case.test_live_provider_e2e_three_scenario_run(LiveProviderName.RETELL)

    def test_e2e_entrypoint_asserts_both_t17_flags_true(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        e2e_case = TestLiveProviderE2ELane()
        monkeypatch.setenv(LIVE_VIEW_LIVE_ENV_VAR, "1")
        monkeypatch.setenv(LIVE_VIEW_BASE_URL_ENV_VAR, "https://staging.futureagi.com")
        monkeypatch.setenv(LIVE_VIEW_AUTH_TOKEN_ENV_VAR, "token-1")
        monkeypatch.setenv(LIVE_VIEW_PROVIDERS_ENV_VAR, "vapi")
        monkeypatch.setenv(LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR, VAPI_ENV_ID)
        monkeypatch.setenv(LIVE_VIEW_VAPI_API_KEY_ENV_VAR, "vapi-key")
        monkeypatch.setenv(LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR, "vapi-asst")
        monkeypatch.setenv(
            LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR,
            "postgresql://ro:pw@db.example:5432/futureagi",
        )
        monkeypatch.setenv(
            LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR,
            "https://logs.example/query",
        )

        config, target = _make_lane_config(provider=LiveProviderName.VAPI)
        base_result = _make_runner(
            config, http_transport=_StubLiveProviderPlatform()
        ).run_provider(target)

        for bad_t17 in (
            T17AuditSummary(
                events_checked_count=4,
                share_checked=True,
                raw_db_events_checked=False,
                server_logs_checked=True,
            ),
            T17AuditSummary(
                events_checked_count=4,
                share_checked=True,
                raw_db_events_checked=True,
                server_logs_checked=False,
            ),
        ):
            bad_result = type(base_result)(
                provider=base_result.provider,
                test_execution_id=base_result.test_execution_id,
                scenario_count=base_result.scenario_count,
                turns=base_result.turns,
                listen=base_result.listen,
                stop=base_result.stop,
                t17=bad_t17,
            )
            monkeypatch.setattr(
                LiveProviderLaneRunner,
                "run_provider",
                lambda self, _target, res=bad_result: res,
            )
            with pytest.raises(AssertionError):
                e2e_case.test_live_provider_e2e_three_scenario_run(
                    LiveProviderName.VAPI
                )

    def test_t17_source_preflight_fails_fast_before_launching_any_live_calls(
        self,
    ) -> None:
        config, target = _make_lane_config()

        platform_missing_db = _StubLiveProviderPlatform()
        no_db_config = LiveProviderLaneConfig(
            **{
                **config.__dict__,
                "verify_raw_db_events": False,
                "raw_events_db_url": None,
            }
        )
        with pytest.raises(LiveProviderConfigError, match="Raw DB event T17 inspector"):
            LiveProviderLaneRunner(
                no_db_config,
                http_transport=platform_missing_db,
                ws_probe=_StubWebSocketProbe(),
                server_log_reader=_StubServerLogReader(),
            ).run_provider(target)
        assert platform_missing_db.run_post_bodies == []

        platform_missing_logs = _StubLiveProviderPlatform()
        no_log_config = LiveProviderLaneConfig(
            **{
                **config.__dict__,
                "server_log_paths": (),
                "server_log_query_url": None,
            }
        )
        with pytest.raises(LiveProviderConfigError, match="Server/worker log T17"):
            LiveProviderLaneRunner(
                no_log_config,
                http_transport=platform_missing_logs,
                ws_probe=_StubWebSocketProbe(),
                raw_event_inspector=_StubRawEventInspector(),
            ).run_provider(target)
        assert platform_missing_logs.run_post_bodies == []

        platform_db_down = _StubLiveProviderPlatform()
        with pytest.raises(LiveProviderLaneError, match="db unreachable"):
            _make_runner(
                config,
                http_transport=platform_db_down,
                raw_event_inspector=_StubRawEventInspector(
                    available_error=LiveProviderLaneError("db unreachable")
                ),
            ).run_provider(target)
        assert platform_db_down.run_post_bodies == []

        platform_logs_down = _StubLiveProviderPlatform()
        with pytest.raises(LiveProviderLaneError, match="log endpoint down"):
            _make_runner(
                config,
                http_transport=platform_logs_down,
                server_log_reader=_StubServerLogReader(
                    available_error=LiveProviderLaneError("log endpoint down")
                ),
            ).run_provider(target)
        assert platform_logs_down.run_post_bodies == []

    def test_http_server_log_reader_preflight_auth_and_leak_detection(self) -> None:
        config, target = _make_lane_config()
        log_requests: list[tuple[str, str, dict[str, str], dict[str, str]]] = []

        class _LogApiTransport:
            def __init__(
                self,
                *,
                preflight_code: int = 200,
                preflight_body: Any = None,
                preflight_text: str = "",
                query_body: Any = None,
                query_text: str = "",
                leak: bool = False,
            ) -> None:
                self._preflight_code = preflight_code
                self._preflight_body = preflight_body
                self._preflight_text = preflight_text
                self._query_body = query_body
                self._query_text = query_text
                self._leak = leak
                self._inner = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)

            def request(
                self,
                method: str,
                url: str,
                *,
                headers: Mapping[str, str] | None = None,
                json_body: Mapping[str, Any] | None = None,
                params: Mapping[str, str] | None = None,
                timeout_seconds: float = 30.0,
            ) -> HttpResponse:
                if url.startswith("https://logs.example/"):
                    log_requests.append(
                        (method, url, dict(headers or {}), dict(params or {}))
                    )
                    if (params or {}).get("execution_id") == "preflight":
                        return HttpResponse(
                            status_code=self._preflight_code,
                            body=self._preflight_body,
                            text=self._preflight_text,
                        )
                    if self._query_body is not None or self._query_text:
                        return HttpResponse(
                            status_code=200,
                            body=self._query_body,
                            text=self._query_text,
                        )
                    lines = (
                        [
                            f"WARN execution_id={TEST_EXECUTION_ID} "
                            f"leaked={VAPI_SECRET_LISTEN_URL}"
                        ]
                        if self._leak
                        else [
                            f"INFO execution_id={TEST_EXECUTION_ID} "
                            "monitor redacted=true"
                        ]
                    )
                    return HttpResponse(status_code=200, body={"lines": lines}, text="")
                return self._inner.request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    params=params,
                    timeout_seconds=timeout_seconds,
                )

        # HTTP 503, empty HTTP 200, non-JSON HTTP 200, and malformed JSON fail preflight before /run/.
        for bad_transport in (
            _LogApiTransport(preflight_code=503, preflight_body={"lines": []}),
            _LogApiTransport(
                preflight_code=200, preflight_body=None, preflight_text=""
            ),
            _LogApiTransport(
                preflight_code=200, preflight_body=None, preflight_text="plain text"
            ),
            _LogApiTransport(
                preflight_code=200, preflight_body={"unexpected": "shape"}
            ),
            _LogApiTransport(preflight_code=200, preflight_body={"lines": [123]}),
        ):
            with pytest.raises(LiveProviderLaneError):
                LiveProviderLaneRunner(
                    config,
                    http_transport=bad_transport,
                    ws_probe=_StubWebSocketProbe(),
                    raw_event_inspector=_StubRawEventInspector(),
                    sleep_fn=lambda _: None,
                    monotonic_fn=lambda: 0.0,
                    now_epoch_fn=lambda: FIXED_NOW_EPOCH,
                ).run_provider(target)
            assert bad_transport._inner.run_post_bodies == []

        # Empty lines or uncorrelated log lines fail T17 audit (never mark server_logs_checked=True).
        for empty_or_uncorrelated in (
            {"lines": []},
            {"lines": ["   ", ""]},
            {"lines": ["INFO unrelated worker heartbeat without execution id"]},
        ):
            uncorrelated_transport = _LogApiTransport(
                preflight_code=200,
                preflight_body={"lines": []},
                query_body=empty_or_uncorrelated,
            )
            with pytest.raises(LiveProviderLaneError, match="no log lines correlated"):
                LiveProviderLaneRunner(
                    config,
                    http_transport=uncorrelated_transport,
                    ws_probe=_StubWebSocketProbe(),
                    raw_event_inspector=_StubRawEventInspector(),
                    sleep_fn=lambda _: None,
                    monotonic_fn=lambda: 0.0,
                    now_epoch_fn=lambda: FIXED_NOW_EPOCH,
                ).run_provider(target)

        # Leaked listen URL in correlated HTTP log lines fails with ListenLeakError (redacted).
        leaky_transport = _LogApiTransport(
            preflight_code=200,
            preflight_body={"lines": []},
            leak=True,
        )
        with pytest.raises(ListenLeakError, match="server/worker logs") as exc_leak:
            LiveProviderLaneRunner(
                config,
                http_transport=leaky_transport,
                ws_probe=_StubWebSocketProbe(),
                raw_event_inspector=_StubRawEventInspector(),
                sleep_fn=lambda _: None,
                monotonic_fn=lambda: 0.0,
                now_epoch_fn=lambda: FIXED_NOW_EPOCH,
            ).run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_leak.value)
        assert any(
            req[2].get("Authorization") == "Bearer secret-log-query-token"
            and req[3].get("execution_id") == TEST_EXECUTION_ID
            for req in log_requests
        )

        # Clean correlated HTTP log lines succeed with server_logs_checked=True.
        clean_transport = _LogApiTransport(
            preflight_code=200,
            preflight_body={"lines": []},
            leak=False,
        )
        clean_result = LiveProviderLaneRunner(
            config,
            http_transport=clean_transport,
            ws_probe=_StubWebSocketProbe(),
            raw_event_inspector=_StubRawEventInspector(),
            sleep_fn=lambda _: None,
            monotonic_fn=lambda: 0.0,
            now_epoch_fn=lambda: FIXED_NOW_EPOCH,
        ).run_provider(target)
        assert clean_result.t17.server_logs_checked is True

    def test_psycopg_raw_event_inspector_readonly_preflight_and_traceback_redaction(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import psycopg

        secret_dsn = "postgresql://ro:super-secret-db-pass@db.example:5432/futureagi"
        inspector = PsycopgRawEventInspector(secret_dsn)

        def _failing_connect(*args: Any, **kwargs: Any) -> Any:
            raise psycopg.OperationalError(f"failed connecting to {secret_dsn}")

        monkeypatch.setattr(psycopg, "connect", _failing_connect)
        with pytest.raises(
            LiveProviderLaneError, match="OperationalError"
        ) as exc_preflight:
            inspector.check_available()
        formatted_preflight = "".join(traceback.format_exception(exc_preflight.value))
        assert exc_preflight.value.__cause__ is None
        assert secret_dsn not in formatted_preflight
        assert "super-secret-db-pass" not in formatted_preflight

        with pytest.raises(
            LiveProviderLaneError, match="OperationalError"
        ) as exc_query:
            inspector.load_raw_events(TEST_EXECUTION_ID)
        formatted_query = "".join(traceback.format_exception(exc_query.value))
        assert exc_query.value.__cause__ is None
        assert secret_dsn not in formatted_query
        assert "super-secret-db-pass" not in formatted_query

        # Permission/schema failure on real table preflight aborts BEFORE POST /run/.
        class _DeniedCursor:
            def __enter__(self) -> _DeniedCursor:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> None:
                raise psycopg.errors.InsufficientPrivilege(
                    f"permission denied for table simulate_hosted_harness_event ({secret_dsn})"
                )

        class _DeniedConn:
            def __enter__(self) -> _DeniedConn:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def cursor(self) -> _DeniedCursor:
                return _DeniedCursor()

        monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: _DeniedConn())
        config, target = _make_lane_config()
        denied_platform = _StubLiveProviderPlatform()
        with pytest.raises(
            LiveProviderLaneError, match="InsufficientPrivilege"
        ) as exc_denied:
            _make_runner(
                config,
                http_transport=denied_platform,
                raw_event_inspector=inspector,
            ).run_provider(target)
        assert denied_platform.run_post_bodies == []
        assert "super-secret-db-pass" not in "".join(
            traceback.format_exception(exc_denied.value)
        )

        captured_connect: list[dict[str, Any]] = []
        captured_sql: list[tuple[str, Any]] = []

        class _FakeCursor:
            def __enter__(self) -> _FakeCursor:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> None:
                captured_sql.append((sql, params))

            def fetchall(self) -> list[tuple[Any, ...]]:
                if "LIMIT 0" in captured_sql[-1][0]:
                    return []
                return [
                    (
                        "evt-1",
                        LiveViewEventType.CALL_MONITOR.value,
                        {"redacted": True, "provider": "vapi"},
                        None,
                    )
                ]

        class _FakeConn:
            def __enter__(self) -> _FakeConn:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def cursor(self) -> _FakeCursor:
                return _FakeCursor()

        def _ok_connect(*args: Any, **kwargs: Any) -> _FakeConn:
            captured_connect.append({"args": args, "kwargs": kwargs})
            return _FakeConn()

        monkeypatch.setattr(psycopg, "connect", _ok_connect)
        inspector.check_available()
        rows = inspector.load_raw_events(TEST_EXECUTION_ID)
        assert len(rows) == 1
        assert rows[0]["event_id"] == "evt-1"
        assert all(
            call["kwargs"]["options"] == "-c default_transaction_read_only=on"
            for call in captured_connect
        )
        # Preflight executes real table/column query with bound zero UUID + LIMIT 0 (not SELECT 1).
        preflight_sql, preflight_params = captured_sql[0]
        assert "simulate_hosted_harness_event" in preflight_sql
        assert "LIMIT 0" in preflight_sql
        assert preflight_params == (uuid.UUID(int=0),)
        assert captured_sql[1][1] == (uuid.UUID(TEST_EXECUTION_ID),)

    def test_post_start_validation_failure_cancels_already_created_run(self) -> None:
        config, target = _make_lane_config()
        platform_bad_scenario_count = _StubLiveProviderPlatform(
            run_response_scenario_count=5,
            run_response_total_calls=5,
        )
        with pytest.raises(LiveProviderLaneError, match="exact scenario_count=3"):
            _make_runner(
                config, http_transport=platform_bad_scenario_count
            ).run_provider(target)
        assert platform_bad_scenario_count.cancel_calls == 1

        platform_bad_total_calls = _StubLiveProviderPlatform(
            run_response_scenario_count=3,
            run_response_total_calls=6,
        )
        with pytest.raises(LiveProviderLaneError, match="exact total_calls=3"):
            _make_runner(config, http_transport=platform_bad_total_calls).run_provider(
                target
            )
        assert platform_bad_total_calls.cancel_calls == 1

    def test_fewer_than_three_runnable_scenarios_fails_before_post_run(self) -> None:
        config, target = _make_lane_config(scenario_ids=None)
        platform = _StubLiveProviderPlatform(
            environment_scenarios=[
                {"scenario_key": "scenario-alpha", "status": "ready"},
                {"scenario_key": "scenario-beta", "status": "ready"},
                {"scenario_key": "scenario-archived", "status": "archived"},
            ]
        )
        with pytest.raises(LiveProviderLaneError, match="need exactly 3"):
            _make_runner(config, http_transport=platform).run_provider(target)
        assert platform.run_post_bodies == []

    def test_stopped_done_trial_must_have_final_receipt_and_closed_listen(self) -> None:
        config, target = _make_lane_config()
        platform_missing_receipt = _StubLiveProviderPlatform(
            stopped_done_trial_final=False
        )
        with pytest.raises(StopConfirmationError, match="final=True receipt evidence"):
            _make_runner(config, http_transport=platform_missing_receipt).run_provider(
                target
            )

        platform_open_listen = _StubLiveProviderPlatform(
            stopped_done_trial_final=True,
            stopped_done_trial_listen_available=True,
        )
        with pytest.raises(StopConfirmationError, match="listen.available=True"):
            _make_runner(config, http_transport=platform_open_listen).run_provider(
                target
            )

    def test_t17_catches_leak_in_raw_persisted_db_events_even_when_api_redacts(
        self,
    ) -> None:
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)
        leaky_inspector = _StubRawEventInspector(
            rows=[
                {
                    "event_id": "evt-call-monitor-1",
                    "event_type": LiveViewEventType.CALL_MONITOR.value,
                    "payload": {
                        "scenario_key": "scenario-alpha__t1",
                        "provider": "vapi",
                        "listen_url": VAPI_SECRET_LISTEN_URL,
                        "redacted": True,
                    },
                    "rejection_message": None,
                }
            ]
        )
        runner = _make_runner(
            config,
            http_transport=platform,
            raw_event_inspector=leaky_inspector,
        )
        with pytest.raises(ListenLeakError) as exc_info:
            runner.run_provider(target)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)

    def test_t17_catches_leak_in_server_worker_logs(self, tmp_path: Path) -> None:
        log_file = tmp_path / "worker.log"
        log_file.write_text(
            f"INFO execution_id={TEST_EXECUTION_ID} call monitor url={VAPI_SECRET_LISTEN_URL}\n",
            encoding="utf-8",
        )
        config, target = _make_lane_config()
        platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)
        runner = _make_runner(
            config,
            http_transport=platform,
            server_log_reader=FileServerLogReader((str(log_file),)),
        )
        with pytest.raises(ListenLeakError) as exc_info:
            runner.run_provider(target)
        assert "server/worker logs" in str(exc_info.value)
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)

        empty_log = tmp_path / "worker_empty.log"
        empty_log.write_text("", encoding="utf-8")
        with pytest.raises(LiveProviderLaneError, match="no log lines correlated"):
            _make_runner(
                config,
                http_transport=_StubLiveProviderPlatform(
                    provider=LiveProviderName.VAPI
                ),
                server_log_reader=FileServerLogReader((str(empty_log),)),
            ).run_provider(target)

        clean_log = tmp_path / "worker_clean.log"
        clean_log.write_text(
            f"INFO execution_id={TEST_EXECUTION_ID} call monitor redacted=true\n",
            encoding="utf-8",
        )
        clean_platform = _StubLiveProviderPlatform(provider=LiveProviderName.VAPI)
        clean_result = _make_runner(
            config,
            http_transport=clean_platform,
            server_log_reader=FileServerLogReader((str(clean_log),)),
        ).run_provider(target)
        assert clean_result.t17.server_logs_checked is True
        assert clean_result.server_logs_checked is True

    @pytest.mark.integration
    @pytest.mark.django_db
    def test_t17_django_orm_raw_event_inspector_checks_persisted_rows(self) -> None:
        from accounts.models import Organization
        from simulate.models import (
            HostedHarnessAttempt,
            HostedHarnessEvent,
            HostedHarnessJob,
            RunTest,
            TestExecution,
        )

        organization = Organization.objects.create(name="LV-Q3 Raw DB Org")
        run_test = RunTest.objects.create(
            name="LV-Q3 Raw DB Run",
            organization=organization,
        )
        execution = TestExecution.objects.create(run_test=run_test)
        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            run_id=uuid.uuid4(),
            idempotency_key=f"lv-q3-{uuid.uuid4()}",
            request_digest="sha256:" + ("a" * 64),
            schema_version="futureagi.harness-job.v1",
            payload={},
            seed=11,
            scenario_count=3,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now(),
            run_test=run_test,
            test_execution=execution,
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=job,
            attempt_number=1,
            token_hash="b" * 64,
            fence_hash="c" * 64,
            expires_at=timezone.now(),
        )
        redacted_event = HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-ok-{uuid.uuid4().hex[:12]}",
            attempt=attempt,
            sequence=1,
            live_seq=1,
            stage="running",
            event_type=LiveViewEventType.CALL_MONITOR.value,
            payload={
                "scenario_key": "scenario-alpha__t1",
                "provider": "vapi",
                "expires_at": "2026-12-04T10:30:00.000Z",
                "redacted": True,
            },
            digest="sha256:" + ("c" * 64),
            emitted_at=timezone.now(),
        )
        inspector = DjangoOrmRawEventInspector()
        rows = inspector.load_raw_events(str(execution.id))
        assert len(rows) == 1
        assert rows[0]["event_id"] == redacted_event.event_id
        assert_no_secret_leak_in_raw_persisted_events(
            rows, forbidden_secrets=[VAPI_SECRET_LISTEN_URL]
        )

        HostedHarnessEvent.no_workspace_objects.create(
            event_id=f"evt-leak-{uuid.uuid4().hex[:12]}",
            attempt=attempt,
            sequence=2,
            live_seq=2,
            stage="running",
            event_type=LiveViewEventType.CALL_MONITOR.value,
            payload={
                "scenario_key": "scenario-alpha__t1",
                "provider": "vapi",
                "listen_url": VAPI_SECRET_LISTEN_URL,
                "redacted": False,
            },
            digest="sha256:" + ("d" * 64),
            emitted_at=timezone.now(),
        )
        leaked_rows = inspector.load_raw_events(str(execution.id))
        with pytest.raises(ListenLeakError) as exc_info:
            assert_no_secret_leak_in_raw_persisted_events(
                leaked_rows, forbidden_secrets=[VAPI_SECRET_LISTEN_URL]
            )
        assert VAPI_SECRET_LISTEN_URL not in str(exc_info.value)

    def test_nightly_workflow_gating_and_provider_mapping_expressions(self) -> None:
        workflow_path = (
            Path(__file__).resolve().parents[3]
            / ".github"
            / "workflows"
            / "simulate-live-view-nightly.yml"
        )
        if not workflow_path.is_file():
            pytest.skip("Repository .github/workflows directory is not present")

        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        triggers = workflow.get("on") or workflow.get(True)
        assert isinstance(triggers, Mapping)
        assert "schedule" in triggers
        assert "workflow_dispatch" in triggers
        assert "pull_request" not in triggers
        assert "push" not in triggers
        assert workflow["concurrency"]["cancel-in-progress"] is False

        job = workflow["jobs"]["live-providers"]
        job_if = " ".join(str(job["if"]).split())
        assert "github.repository == 'future-agi/future-agi'" in job_if
        assert "vars.LIVE_VIEW_LIVE_ENABLED == 'true'" in job_if
        # Both schedule and workflow_dispatch must require LIVE_VIEW_LIVE_ENABLED.
        assert "workflow_dispatch" not in job_if
        assert "||" not in job_if

        def _eval_job_if(*, repository: str, enabled_var: str) -> bool:
            return repository == "future-agi/future-agi" and enabled_var == "true"

        assert _eval_job_if(repository="future-agi/future-agi", enabled_var="") is False
        assert (
            _eval_job_if(repository="future-agi/future-agi", enabled_var="false")
            is False
        )
        assert _eval_job_if(repository="fork/future-agi", enabled_var="true") is False
        assert (
            _eval_job_if(repository="future-agi/future-agi", enabled_var="true") is True
        )

        live_steps = [
            step
            for step in job["steps"]
            if (step.get("env") or {}).get("LIVE_VIEW_LIVE") == "1"
        ]
        assert len(live_steps) == 1
        live_env = live_steps[0]["env"]
        assert live_env["LIVE_VIEW_VERIFY_RAW_DB_EVENTS"] == "1"
        assert (
            live_env["LIVE_VIEW_RAW_EVENTS_DB_URL"]
            == "${{ secrets.LIVE_VIEW_RAW_EVENTS_DB_URL }}"
        )
        assert (
            live_env["LIVE_VIEW_SERVER_LOG_QUERY_URL"]
            == "${{ vars.LIVE_VIEW_SERVER_LOG_QUERY_URL }}"
        )
        assert (
            live_env["LIVE_VIEW_SERVER_LOG_AUTH_TOKEN"]
            == "${{ secrets.LIVE_VIEW_SERVER_LOG_AUTH_TOKEN }}"
        )
        providers_expr = str(live_env["LIVE_VIEW_PROVIDERS"])
        assert (
            "(!inputs.providers || inputs.providers == 'all') && 'vapi,retell' || inputs.providers"
            in providers_expr
        )

        def _eval_providers_expr(raw_input: str) -> str:
            if (not raw_input) or raw_input == "all":
                return "vapi,retell"
            return raw_input

        base_dual_env = {
            LIVE_VIEW_LIVE_ENV_VAR: "1",
            LIVE_VIEW_BASE_URL_ENV_VAR: "https://staging.futureagi.com",
            LIVE_VIEW_AUTH_TOKEN_ENV_VAR: "token-1",
            LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR: VAPI_ENV_ID,
            LIVE_VIEW_VAPI_API_KEY_ENV_VAR: "vapi-key",
            LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR: "vapi-asst",
            LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR: RETELL_ENV_ID,
            LIVE_VIEW_RETELL_API_KEY_ENV_VAR: "retell-key",
            LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR: "retell-agent",
            LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR: "postgresql://ro:pw@db.example:5432/futureagi",
            LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR: "https://logs.example/query",
            LIVE_VIEW_SERVER_LOG_AUTH_TOKEN_ENV_VAR: "log-token",
        }
        expected_sets = {
            "": {LiveProviderName.VAPI, LiveProviderName.RETELL},
            "all": {LiveProviderName.VAPI, LiveProviderName.RETELL},
            "vapi": {LiveProviderName.VAPI},
            "retell": {LiveProviderName.RETELL},
        }
        for dispatch_input, expected_providers in expected_sets.items():
            resolved = _eval_providers_expr(dispatch_input)
            parsed = load_live_provider_lane_config(
                {**base_dual_env, LIVE_VIEW_PROVIDERS_ENV_VAR: resolved}
            )
            assert parsed is not None
            assert set(parsed.providers.keys()) == expected_providers


class TestLiveProviderE2ELane:
    """Opt-in nightly E2E suite gated strictly behind LIVE_VIEW_LIVE=1."""

    @pytest.mark.external
    @pytest.mark.parametrize(
        "provider",
        [LiveProviderName.VAPI, LiveProviderName.RETELL],
        ids=[LiveProviderName.VAPI.value, LiveProviderName.RETELL.value],
    )
    def test_live_provider_e2e_three_scenario_run(
        self,
        provider: LiveProviderName,
    ) -> None:
        if not is_live_provider_lane_enabled():
            pytest.skip(
                f"Opt-in live provider E2E lane disabled; set {LIVE_VIEW_LIVE_ENV_VAR}=1 to enable."
            )

        config = load_live_provider_lane_config()
        assert config is not None
        target = config.providers.get(provider)
        if target is None:
            pytest.skip(
                f"Live provider {provider.value!r} is not configured/selected for this run."
            )

        result = LiveProviderLaneRunner(config).run_provider(target)
        assert uuid.UUID(result.test_execution_id)
        assert result.scenario_count == config.scenario_count
        assert result.turns.observed_while_running is True
        assert result.turns.final_was_false is True
        assert result.turns.trial_turns_count >= 1
        assert result.turns.event_turns_count >= 1
        assert result.stop.confirmed is True
        assert result.stop.final_status == LiveRunStatus.STOPPED.value
        assert (
            result.stop.verified_final_receipt_count == result.stop.finished_trial_count
        )
        assert result.t17.raw_db_events_checked is True
        assert result.t17.server_logs_checked is True
        assert result.t17.share_checked is True
        if provider == LiveProviderName.VAPI:
            assert result.listen.outcome in {
                ListenCheckOutcome.VAPI_WS_VERIFIED,
                ListenCheckOutcome.LIVEKIT_TOKEN_VERIFIED,
            }
        elif result.listen.outcome == ListenCheckOutcome.LIVEKIT_TOKEN_VERIFIED:
            assert result.listen.livekit_hidden is True
            assert result.listen.livekit_subscribe_only is True
