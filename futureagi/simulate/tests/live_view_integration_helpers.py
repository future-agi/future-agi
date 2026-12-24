"""Shared step-by-step backend integration harness for Simulation Live View fake-guest scripts."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import quote

from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from accounts.models.workspace import WorkspaceMembership
from accounts.services.token_service import issue_tokens
from conftest import WorkspaceAwareAPIClient
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.constants.live_view import (
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveViewEventType,
    LiveWsFrameType,
    RunCostState,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunStopRecord,
    TestExecution,
)
from simulate.serializers.live_view import (
    LiveRunEventsResponseSerializer,
    LiveRunSnapshotSerializer,
    LiveTrialEvidenceResponseSerializer,
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
    RunCostResponseSerializer,
    RunResumePlanResponseSerializer,
    RunShareResponseSerializer,
    SharedRunReportResponseSerializer,
)
from simulate.services.harness_cancel import cancel_status, stop_history
from simulate.services.harness_usage import record_harness_usage
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
    request_cancellation,
)
from simulate.testing.fake_guest import (
    DjangoClientTransport,
    EventType,
    FakeGuestReplayer,
    FakeGuestScript,
    ReplayReport,
    load_script,
)
from simulate.testing.fake_guest.replayer import _StepOutcome
from simulate.testing.fake_guest.schema import (
    AwaitCancelStep,
    CleanupStep,
    DelayStep,
    HarnessStage,
    ManifestStep,
    ReceiptSpec,
    ReceiptStep,
    TrialStep,
    TurnRole,
    TurnSpec,
)
from simulate.testing.fake_guest.transport import TransportResponse
from simulate.tests.test_harness_provider import _v1_payload
from sockets.routing import websocket_urlpatterns
from tfc.middleware.workspace_context import set_workspace_context

BASE_URL = "https://platform.example"

_LIVE_EVENT_TYPES = frozenset(LiveViewEventType.values)
_FORBIDDEN_LISTEN_KEY_NORM = "listenurl"
_DEFAULT_LISTEN_HOST_MARKER = "listen.vapi.example"
_TERMINAL_DONE_VERDICTS = frozenset(
    {
        LiveTrialVerdict.PASSED.value,
        LiveTrialVerdict.FAILED.value,
        LiveTrialVerdict.UNMEASURED.value,
    }
)


def _ws_application():
    from tfc.middleware.jwt_auth import JWTAuthMiddleware

    return JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


def live_snapshot_url(execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/"


def live_events_url(execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/live/events/"


def live_trial_url(
    execution_id: uuid.UUID | str,
    call_execution_id: uuid.UUID | str,
) -> str:
    return (
        f"/simulate/v3/test-executions/{execution_id}/live/trials/{call_execution_id}/"
    )


def run_cost_url(execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/cost/"


def run_resume_plan_url(execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/resume-plan/"


def run_share_url(execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{execution_id}/share/"


def shared_run_public_url(token: str) -> str:
    return f"/simulate/v3/shared-runs/{token}/"


class VirtualClock:
    """Deterministic UTC clock synchronized with FakeGuestReplayer delays."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    @property
    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        if seconds > 0:
            self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def __call__(self) -> datetime:
        return self._now

    @contextmanager
    def patch_timezone_now(self):
        with patch.object(timezone, "now", side_effect=self):
            yield self


def _forbid_real_sleep(seconds: float) -> None:
    raise AssertionError(f"Unexpected real sleep of {seconds}s in integration test")


def _extract_sensitive_keys_and_urls(
    value: Any,
    *,
    forbidden_urls: Sequence[str],
    allow_listen_url_key: bool = False,
) -> list[str]:
    violations: list[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for raw_key, child in node.items():
                key_str = str(raw_key)
                normalized = key_str.lower().replace("_", "").replace("-", "")
                if (
                    not allow_listen_url_key
                    and normalized == _FORBIDDEN_LISTEN_KEY_NORM
                ):
                    violations.append(f"forbidden key {path}.{key_str}")
                _walk(child, f"{path}.{key_str}")
        elif isinstance(node, (list, tuple)):
            for index, child in enumerate(node):
                _walk(child, f"{path}[{index}]")
        elif isinstance(node, str):
            lowered = node.lower()
            if _DEFAULT_LISTEN_HOST_MARKER in lowered:
                violations.append(f"listen host marker leaked at {path}")
            for secret in forbidden_urls:
                if secret and secret in node:
                    violations.append(f"secret listen_url leaked at {path}")

    _walk(value, "$")
    return violations


def assert_no_listen_url_leak(
    payload: Any,
    *,
    forbidden_urls: Sequence[str] = (),
    surface: str = "payload",
) -> None:
    violations = _extract_sensitive_keys_and_urls(
        payload,
        forbidden_urls=forbidden_urls,
        allow_listen_url_key=False,
    )
    assert not violations, f"listen_url leak on {surface}: {violations}"


_STANDARD_LOG_RECORD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
)
_SENSITIVE_LOG_MARKERS = (_DEFAULT_LISTEN_HOST_MARKER, "livekit_token")


class _ApplicationLogCaptureHandler(logging.Handler):
    """Collect formatted application log records and extra fields for leak assertions."""

    def __init__(self, level: int = logging.DEBUG) -> None:
        super().__init__(level=level)
        self.entries: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        parts = [record.getMessage()]
        if record.exc_text:
            parts.append(record.exc_text)
        extras = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _STANDARD_LOG_RECORD_ATTRS
        }
        if extras:
            parts.append(repr(extras))
        self.entries.append(" ".join(parts))


@contextmanager
def capture_application_logs(level: int = logging.DEBUG) -> Iterator[list[str]]:
    """Attach a temporary root-logger handler capturing all application logs."""
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    handler = _ApplicationLogCaptureHandler(level=level)
    root_logger.addHandler(handler)
    if previous_level == logging.NOTSET or previous_level > level:
        root_logger.setLevel(level)
    try:
        yield handler.entries
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(previous_level)


def assert_no_listen_leak_in_logs(
    log_entries: Sequence[str],
    *,
    forbidden_secrets: Sequence[str] = (),
    surface: str = "application logs",
) -> None:
    violations: list[str] = []
    secrets = tuple(secret for secret in forbidden_secrets if secret)
    for index, entry in enumerate(log_entries):
        lowered = entry.lower()
        for marker in _SENSITIVE_LOG_MARKERS:
            if marker in lowered:
                violations.append(f"marker {marker!r} leaked at log[{index}]")
        for secret in secrets:
            if secret in entry:
                violations.append(f"secret leaked at log[{index}]")
    assert not violations, f"listen secret leak in {surface}: {violations}"


def create_cross_org_client(
    *,
    name_prefix: str = "other-live-view",
) -> WorkspaceAwareAPIClient:
    """Create an authenticated API client belonging to a completely different organization."""
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"{name_prefix}-org-{suffix}")
    other_user = User.objects.create_user(
        email=f"{name_prefix}-{suffix}@example.com",
        password="test-password-123",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"{name_prefix}-ws-{suffix}",
        organization=other_org,
        created_by=other_user,
        is_default=True,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=other_workspace,
        user=other_user,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_user)
    client.set_workspace(other_workspace)
    return client


def create_other_workspace_member_client(
    organization: Organization,
    *,
    name_prefix: str = "other-ws-member",
) -> WorkspaceAwareAPIClient:
    """Create an authenticated API client in the same org scoped to a different workspace."""
    suffix = uuid.uuid4().hex[:8]
    other_user = User.objects.create_user(
        email=f"{name_prefix}-{suffix}@example.com",
        password="test-password-123",
        organization=organization,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"{name_prefix}-ws-{suffix}",
        organization=organization,
        created_by=other_user,
        is_default=False,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=other_workspace,
        user=other_user,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_user)
    client.set_workspace(other_workspace)
    return client


def assert_snapshot_invariants(
    snapshot: Mapping[str, Any],
    *,
    job: HostedHarnessJob,
    expected_total: int,
    previous_cursor: int | None = None,
    forbidden_listen_urls: Sequence[str] = (),
    current_attempt_id: uuid.UUID | None = None,
) -> int:
    """Assert T1 count invariants, T2 receipt authority, T17 redaction, and schema validity."""
    serializer = LiveRunSnapshotSerializer(data=dict(snapshot))
    assert serializer.is_valid(), serializer.errors

    assert_no_listen_url_leak(
        snapshot,
        forbidden_urls=forbidden_listen_urls,
        surface="GET /live/ snapshot",
    )

    raw_cursor = str(snapshot["cursor"])
    cursor_value = int(raw_cursor) if raw_cursor else 0
    if previous_cursor is not None:
        assert cursor_value >= previous_cursor, (
            f"Live snapshot cursor regressed from {previous_cursor} to {cursor_value}"
        )

    run = snapshot["run"]
    counts = run["counts"]
    critical = run["critical"]
    trials = snapshot["trials"]

    for field_name, field_value in counts.items():
        assert isinstance(field_value, int) and not isinstance(field_value, bool)
        assert 0 <= field_value <= expected_total, (
            f"Invalid count {field_name}={field_value} (expected 0..{expected_total})"
        )

    assert counts["total"] == expected_total == len(trials)
    assert counts["done"] == (
        counts["passed"] + counts["failed"] + counts["not_scored"]
    )
    assert counts["total"] == (
        counts["queued"]
        + counts["running"]
        + counts["grading"]
        + counts["done"]
        + counts["interrupted"]
        + counts["not_started"]
    )
    assert 0 <= critical["total"] <= counts["total"]
    assert critical["passed"] >= 0 and critical["failed"] >= 0
    assert critical["passed"] + critical["failed"] <= critical["total"]

    state_counter = Counter(trial["state"] for trial in trials)
    assert counts["queued"] == state_counter[LiveTrialState.QUEUED.value]
    assert counts["running"] == state_counter[LiveTrialState.RUNNING.value]
    assert counts["grading"] == state_counter[LiveTrialState.GRADING.value]
    assert counts["done"] == state_counter[LiveTrialState.DONE.value]
    assert counts["interrupted"] == state_counter[LiveTrialState.INTERRUPTED.value]
    assert counts["not_started"] == state_counter[LiveTrialState.NOT_STARTED.value]

    done_verdicts = Counter(
        trial["verdict"]
        for trial in trials
        if trial["state"] == LiveTrialState.DONE.value
    )
    assert counts["passed"] == done_verdicts[LiveTrialVerdict.PASSED.value]
    assert counts["failed"] == done_verdicts[LiveTrialVerdict.FAILED.value]
    assert counts["not_scored"] == done_verdicts[LiveTrialVerdict.UNMEASURED.value]

    for trial in trials:
        trial_state = trial["state"]
        verdict = trial["verdict"]
        assert trial["turn_count"] >= 0
        if trial_state == LiveTrialState.DONE.value:
            assert verdict in _TERMINAL_DONE_VERDICTS, (
                f"Done trial {trial['scenario_key']} had invalid verdict {verdict!r}"
            )
        else:
            assert verdict is None, (
                f"Non-done trial {trial['scenario_key']} ({trial_state}) had verdict {verdict!r}"
            )

    receipt_qs = HostedHarnessReceipt.no_workspace_objects.filter(
        job=job,
        execution__isnull=False,
    )
    if current_attempt_id is not None:
        receipt_qs = receipt_qs.filter(attempt_id=current_attempt_id)
    receipt_keys = set(receipt_qs.values_list("execution__execution_key", flat=True))
    for trial in trials:
        if trial["scenario_key"] in receipt_keys:
            assert trial["state"] != LiveTrialState.RUNNING.value, (
                f"T2 violation: trial {trial['scenario_key']} has a receipt but shows running"
            )

    return cursor_value


def create_run_for_script(
    organization: Organization,
    workspace: Workspace,
    script: FakeGuestScript,
    *,
    key_prefix: str = "lv-q1",
    extra_metadata: dict[str, Any] | None = None,
    connector_override: str | None = None,
    source_override: dict[str, Any] | None = None,
    critical_scenario_indices: Sequence[int] = (),
    external_action_tools: Sequence[str] = (),
) -> HostedHarnessJob:
    """Create an authored environment and selected HostedHarnessJob for a fake-guest script."""
    payload = _v1_payload(scenario_count=script.scenario_count)
    if source_override is not None:
        payload["source"] = dict(source_override)
    else:
        payload["source"] = {
            "kind": str(script.source_kind),
            **(
                {"repository": "future-agi/sample-agent", "ref": "main"}
                if str(script.source_kind) == "github"
                else {"endpoint": "https://agent.example.com", "visibility": "public"}
                if str(script.source_kind) == "remote"
                else {"provider": str(script.provider_name or "vapi")}
            ),
        }

    effective_connector = connector_override or str(script.agent_connector)
    agent_config: dict[str, Any] = {}
    if effective_connector == "vapi":
        agent_config["assistant_id"] = "asst-fake-vapi-1"
    payload["agent"] = {
        "connector": effective_connector,
        "config": agent_config,
        "secret_refs": {},
    }
    payload["artifacts"]["level"] = "full"
    payload["artifacts"]["max_artifact_bytes"] = 64 * 1024 * 1024

    suffix = uuid.uuid4().hex[:8]
    environment, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"{key_prefix}-env-{script.name}-{suffix}",
        workspace=workspace,
    )
    authoring_attempt = register_attempt(
        environment.id, endpoint_base_url=BASE_URL
    ).attempt
    scenario_keys = [f"case-{index + 1:03d}" for index in range(script.scenario_count)]
    provision_scenarios(
        authoring_attempt,
        {
            "operation": "provision",
            "name": f"Suite for {script.name}",
            "modality": str(script.modality),
            "personas": [
                {
                    "scenario_key": key,
                    "name": f"Persona {idx + 1}",
                    "situation": f"Test situation for {key}",
                    "outcome": "Follow policy accurately",
                }
                for idx, key in enumerate(scenario_keys)
            ],
        },
    )
    environment.refresh_from_db()
    env_metadata: dict[str, Any] = {
        **(environment.payload.get("metadata") or {}),
        "authoring_object_key": f"harness/environments/{script.name}.tar.gz",
    }
    if script.multi_agent:
        env_metadata["multi_agent"] = True
    environment.payload = {
        **environment.payload,
        "metadata": env_metadata,
    }
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run_job, _ = create_selected_harness_run(
        environment,
        scenario_keys=scenario_keys,
        trials=1,
        idempotency_key=f"{key_prefix}-run-{script.name}-{suffix}",
    )

    run_metadata: dict[str, Any] = dict(run_job.payload.get("metadata") or {})
    if script.multi_agent:
        run_metadata["multi_agent"] = True

    if extra_metadata:
        run_metadata.update(extra_metadata)

    update_fields = ["updated_at"]
    if run_metadata != (run_job.payload.get("metadata") or {}):
        run_job.payload = {**run_job.payload, "metadata": run_metadata}
        update_fields.append("payload")
    if external_action_tools:
        run_job.capability_snapshot = {
            "rows": [
                {
                    "reason_code": "production_only",
                    "targets": [
                        {"kind": "tool", "name": tool_name}
                        for tool_name in external_action_tools
                    ],
                }
            ]
        }
        update_fields.append("capability_snapshot")
    if len(update_fields) > 1:
        run_job.save(update_fields=update_fields)

    if critical_scenario_indices:
        ordered_executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("call_execution")
            .order_by("created_at", "id")
        )
        for index in critical_scenario_indices:
            execution_row = ordered_executions[index]
            if execution_row.call_execution is not None:
                call_exec = execution_row.call_execution
                call_exec.call_metadata = {
                    **(call_exec.call_metadata or {}),
                    "must_pass": True,
                }
                call_exec.save(update_fields=["call_metadata", "updated_at"])

    return run_job


class _ObservingDjangoTransport(DjangoClientTransport):
    """DjangoClientTransport wrapper that observes every posted event/receipt and listen_url."""

    def __init__(
        self,
        *,
        on_after_post: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        super().__init__()
        self._on_after_post = on_after_post
        self.observed_listen_urls: list[str] = []
        self.posted_event_batches: list[list[dict[str, Any]]] = []
        self.posted_results: list[dict[str, Any]] = []

    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        token: str,
        fence: str,
    ) -> TransportResponse:
        if path.endswith("/events/"):
            raw_events = payload.get("events")
            if isinstance(raw_events, list):
                batch = [item for item in raw_events if isinstance(item, dict)]
                self.posted_event_batches.append(batch)
                for envelope in batch:
                    if envelope.get("type") == str(EventType.CALL_MONITOR):
                        inner = envelope.get("payload")
                        if isinstance(inner, dict):
                            listen_url = inner.get("listen_url")
                            if isinstance(listen_url, str) and listen_url:
                                self.observed_listen_urls.append(listen_url)
        elif path.endswith("/results/"):
            self.posted_results.append(dict(payload))

        response = super().post_json(path, payload, token=token, fence=fence)
        if self._on_after_post is not None:
            self._on_after_post(path, payload)
        return response


class SteppingFakeGuestReplayer(FakeGuestReplayer):
    """FakeGuestReplayer with virtual clock stepping and single-step execution hooks."""

    def __init__(
        self,
        job: HostedHarnessJob,
        script: FakeGuestScript,
        *,
        clock: VirtualClock,
        transport: _ObservingDjangoTransport,
        on_await_cancel: Callable[[HostedHarnessJob, threading.Event], None]
        | None = None,
        cancel_event: threading.Event | None = None,
        resume_launched: bool = True,
        receipt_transcript_overrides: Mapping[int, tuple[TurnSpec, ...]] | None = None,
        strip_target_cost_trial_refs: Sequence[int] = (),
    ) -> None:
        super().__init__(
            job,
            script,
            transport=transport,
            endpoint_base_url=BASE_URL,
            speed=0.0,
            sleep_fn=_forbid_real_sleep,
            start_time=clock.now,
            cancel_event=cancel_event,
            on_await_cancel=on_await_cancel,
            resume_launched=resume_launched,
        )
        self._clock = clock
        self._receipt_transcript_overrides = dict(receipt_transcript_overrides or {})
        self._strip_target_cost_trial_refs = frozenset(strip_target_cost_trial_refs)

    def _send_receipt(
        self,
        *,
        trial_ref: int,
        receipt_spec: ReceiptSpec,
        call_started_at: datetime,
        turns: tuple[TurnSpec, ...],
        upload_transcript: bool,
        upload_tool_trace: bool,
        upload_recording: bool,
        check_cancel: bool = False,
    ) -> bool:
        effective_turns = self._receipt_transcript_overrides.get(trial_ref, turns)
        effective_receipt = receipt_spec
        if (
            trial_ref in self._strip_target_cost_trial_refs
            and receipt_spec.target_metrics is not None
        ):
            effective_receipt = replace(
                receipt_spec,
                target_metrics=replace(receipt_spec.target_metrics, cost_cents=None),
            )
        return super()._send_receipt(
            trial_ref=trial_ref,
            receipt_spec=effective_receipt,
            call_started_at=call_started_at,
            turns=effective_turns,
            upload_transcript=upload_transcript,
            upload_tool_trace=upload_tool_trace,
            upload_recording=upload_recording,
            check_cancel=check_cancel,
        )

    def emit_late_live_turn(
        self,
        *,
        scenario_key: str,
        turn_index: int,
        text: str,
        role: TurnRole = TurnRole.AGENT,
        participant: str = "Support Agent",
        start_ms: int = 12000,
        end_ms: int = 13500,
    ) -> None:
        """Emit a late live scenario_turn event on the active attempt."""
        self._emit_event(
            HarnessStage.RUNNING,
            EventType.SCENARIO_TURN,
            {
                "scenario_key": scenario_key,
                "turn": turn_index,
                "role": str(role),
                "participant": participant,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            },
        )

    def _advance_delay(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._clock.advance(seconds)
        self._now = self._clock.now

    def prepare(self) -> None:
        self._prepare_attempt()
        self._targets = self._resolve_targets()
        self._validate_target_capacity()

    def execute_step_at(self, step_index: int, step: Any) -> _StepOutcome:
        if not self._in_post_cancel_phase and self._cancel_requested():
            self._handle_external_cancel()
            return _StepOutcome.CANCELLED_EXTERNALLY
        outcome = self._execute_step(step, step_index=step_index)
        if outcome == _StepOutcome.CANCELLED_EXTERNALLY:
            self._handle_external_cancel()
        return outcome

    def finish(self) -> ReplayReport:
        if (
            self._is_resumed_stop_script
            and not self._stopped_externally
            and not self._in_post_cancel_phase
        ):
            self._complete_resumed_stop_script()
        self._job.refresh_from_db()
        assert self._attempt is not None
        elapsed = (self._now - self._start_time).total_seconds()
        return ReplayReport(
            script_name=self._script.name,
            job_id=str(self._job.id),
            attempt_id=str(self._attempt.id),
            attempt_number=self._attempt.attempt_number,
            events_sent=self._events_sent,
            events_accepted=self._events_accepted,
            rejected_events=tuple(self._rejected_events),
            receipts_sent=self._receipts_sent,
            artifacts_uploaded=len(self._uploaded_artifacts),
            manifest_sent=self._manifest_sent,
            final_job_state=self._job.state,
            final_cancel_status=cancel_status(self._job),
            simulated_elapsed_s=elapsed,
            max_event_gap_s=self._max_event_gap_s,
            emitted_event_types=tuple(self._emitted_event_types),
            stopped_externally=self._stopped_externally,
            cancel_received=self._cancel_received,
        )

    @property
    def current_attempt(self) -> HostedHarnessAttempt:
        assert self._attempt is not None
        return self._attempt


@dataclass
class StepObservation:
    trigger: str
    step_index: int | None
    snapshot: dict[str, Any]
    server_now: datetime


@dataclass
class IntegrationRunResult:
    script: FakeGuestScript
    job: HostedHarnessJob
    execution: TestExecution
    attempt: HostedHarnessAttempt
    report: ReplayReport
    initial_snapshot: dict[str, Any]
    observations: list[StepObservation]
    final_snapshot: dict[str, Any]
    rest_events: list[dict[str, Any]]
    ws_event_frames: list[dict[str, Any]]
    ws_resync_count: int
    pre_receipt_trial_evidence: dict[str, list[dict[str, Any]]]
    final_trial_evidence: dict[str, dict[str, Any]]
    observed_listen_urls: tuple[str, ...]
    execution_keys: list[str]
    call_ids_by_key: dict[str, str]
    clock: VirtualClock
    step_snapshots: dict[int, dict[str, Any]] = field(default_factory=dict)
    captured_logs: tuple[str, ...] = ()


def trigger_real_stop(job: HostedHarnessJob, cancel_event: threading.Event) -> None:
    request_cancellation(job, "user_canceled")
    cancel_event.set()


def ordered_execution_keys_and_calls(
    job: HostedHarnessJob,
) -> tuple[list[str], dict[str, str]]:
    rows = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=job)
        .order_by("created_at", "id")
        .values_list("execution_key", "call_execution_id")
    )
    keys = [key for key, _ in rows]
    call_ids = {key: str(call_id) for key, call_id in rows if call_id is not None}
    return keys, call_ids


def _default_sample_trial_refs(script: FakeGuestScript) -> frozenset[int]:
    if script.scenario_count <= 8:
        return frozenset(range(script.scenario_count))
    return frozenset({0, 1, 2, 3, 10, script.scenario_count - 1})


async def _connect_live_ws(
    user: User,
    execution_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> WebsocketCommunicator:
    access_token = await sync_to_async(lambda: issue_tokens(user)["access"])()
    path = f"/ws/simulate/runs/{execution_id}/?workspace_id={workspace_id}"
    communicator = WebsocketCommunicator(
        _ws_application(),
        path,
        subprotocols=["fi.auth.v1", f"bearer.{quote(access_token, safe='')}"],
    )
    connected, close_code = await communicator.connect(timeout=10)
    assert connected is True, (
        f"LiveRunConsumer refused connection: close_code={close_code}"
    )
    return communicator


async def _drain_ws_frames(
    communicator: WebsocketCommunicator,
    *,
    settle_timeout: float = 0.05,
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    while not await communicator.receive_nothing(timeout=settle_timeout):
        raw = await communicator.receive_output(timeout=5)
        assert raw["type"] == "websocket.send", f"Unexpected WS output: {raw}"
        frames.append(json.loads(raw["text"]))
    return frames


def seed_sim_plan_pricing(
    *,
    organization: Organization | None = None,
    voice_usd_per_min: str = "0.025",
    text_usd_per_token: str = "0.00001",
) -> None:
    """Seed deterministic PlanPricing tiers for voice minutes and text tokens."""
    from ee.usage.models.usage import PlanPricing

    PlanPricing.no_workspace_objects.filter(
        dimension__in=("voice_sim_minutes", "text_sim_tokens"),
        organization=organization,
    ).delete()
    PlanPricing.no_workspace_objects.bulk_create(
        [
            PlanPricing(
                dimension="voice_sim_minutes",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal(voice_usd_per_min),
                display_unit="minutes",
                organization=organization,
            ),
            PlanPricing(
                dimension="text_sim_tokens",
                tier_start=Decimal("0"),
                tier_end=None,
                price_per_unit=Decimal(text_usd_per_token),
                display_unit="tokens",
                organization=organization,
            ),
        ]
    )


def build_usage_record(
    *,
    action: str,
    execution_key: str,
    amount: float,
    occurred_at: datetime,
    funding: str = "platform",
    outcome: str = "completed",
    failure_domain: str | None = None,
    record_id: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": record_id or str(uuid.uuid4()),
        "action": action,
        "scenario_key": execution_key,
        "amount": amount,
        "funding": funding,
        "occurred_at": occurred_at.isoformat(),
        "outcome": outcome,
    }
    if failure_domain is not None:
        record["failure_domain"] = failure_domain
    return record


def report_attempt_usage(
    attempt: HostedHarnessAttempt,
    records: Sequence[Mapping[str, Any]],
) -> None:
    """Record a hosted harness usage snapshot through the real service contract."""
    record_harness_usage(
        attempt,
        {
            "schema_version": "futureagi.harness-usage.v1",
            "records": [dict(item) for item in records],
        },
        emit=False,
    )
    attempt.refresh_from_db()


def seal_attempt_cleanup_usage(
    attempt: HostedHarnessAttempt,
    *,
    sealed_at: datetime,
) -> HostedHarnessCleanupReceipt:
    """Mark an attempt cleanup receipt as usage-sealed at the given timestamp."""
    cleanup_receipt = HostedHarnessCleanupReceipt.no_workspace_objects.get(
        attempt=attempt
    )
    details = dict(cleanup_receipt.details or {})
    details["usage_sealed_at"] = sealed_at.isoformat()
    cleanup_receipt.details = details
    cleanup_receipt.save(update_fields=["details", "updated_at"])
    return cleanup_receipt


def assert_cost_contract(
    auth_client: WorkspaceAwareAPIClient,
    execution_id: uuid.UUID | str,
    *,
    expected_state: str,
    expected_credits_total: float | None = None,
    expected_final_reason_substring: str | None = None,
    expect_not_in_total_substrings: Sequence[str] = (),
) -> dict[str, Any]:
    response = auth_client.get(run_cost_url(execution_id))
    assert response.status_code == status.HTTP_200_OK, response.content
    payload = cast(dict[str, Any], response.json())
    serializer = RunCostResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors

    assert payload["state"] in {
        RunCostState.PROVISIONAL.value,
        RunCostState.FINAL.value,
    }
    assert payload["state"] == expected_state, (
        f"Expected cost state {expected_state!r}, got {payload['state']!r} "
        f"(final_reason={payload.get('final_reason')!r})"
    )
    if expected_credits_total is not None:
        assert Decimal(str(payload["credits_total"])) == Decimal(
            str(expected_credits_total)
        ), (
            f"Expected credits_total={expected_credits_total}, "
            f"got {payload['credits_total']} (by_action={payload['by_action']})"
        )
    if expected_final_reason_substring is not None:
        final_reason = (payload.get("final_reason") or "").lower()
        assert expected_final_reason_substring.lower() in final_reason, (
            f"Expected {expected_final_reason_substring!r} in final_reason: "
            f"{payload.get('final_reason')!r}"
        )

    credits_sum = sum(
        (Decimal(str(row["credits"])) for row in payload["by_action"]),
        Decimal("0"),
    )
    assert credits_sum == Decimal(str(payload["credits_total"]))
    if payload["credits_total"] > 0:
        share_sum = sum(
            (Decimal(str(row["share"])) for row in payload["by_action"]),
            Decimal("0"),
        )
        assert share_sum == Decimal("1.0000")
    else:
        assert all(row["share"] == 0.0 for row in payload["by_action"])

    history_timestamps = [row["at"] for row in payload["history"]]
    assert history_timestamps == sorted(history_timestamps)

    if expect_not_in_total_substrings:
        rendered = json.dumps(payload["not_in_total"]).lower()
        for expected in expect_not_in_total_substrings:
            assert expected.lower() in rendered, (
                f"Expected {expected!r} in cost.not_in_total: {payload['not_in_total']}"
            )
    return payload


def assert_resume_plan_resumable(
    auth_client: WorkspaceAwareAPIClient,
    execution_id: uuid.UUID | str,
    *,
    expected_finished_count: int,
    expected_unfinished_keys: Sequence[str],
    expected_external_tools: Sequence[str] | None = None,
) -> dict[str, Any]:
    response = auth_client.get(run_resume_plan_url(execution_id))
    assert response.status_code == status.HTTP_200_OK, response.content
    payload = cast(dict[str, Any], response.json())
    serializer = RunResumePlanResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert payload["finished_count"] == expected_finished_count
    actual_keys = [item["scenario_key"] for item in payload["unfinished"]]
    assert len(actual_keys) == len(expected_unfinished_keys)
    assert sorted(actual_keys) == sorted(expected_unfinished_keys)
    if expected_external_tools is not None:
        assert payload["external_action_tools"] == list(expected_external_tools)
    return payload


def assert_resume_plan_refused(
    auth_client: WorkspaceAwareAPIClient,
    execution_id: uuid.UUID | str,
) -> dict[str, Any]:
    response = auth_client.get(run_resume_plan_url(execution_id))
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    return cast(dict[str, Any], response.json())


def assert_share_lifecycle(
    auth_client: WorkspaceAwareAPIClient,
    execution_id: uuid.UUID | str,
    *,
    expected_status: str,
    expected_counts: Mapping[str, int],
    forbidden_listen_urls: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify POST -> GET -> public read-only report (zero leaks) -> DELETE -> 404."""
    create_response = auth_client.post(
        run_share_url(execution_id),
        {},
        format="json",
    )
    assert create_response.status_code == status.HTTP_201_CREATED, (
        create_response.content
    )
    share_payload = create_response.json()
    share_serializer = RunShareResponseSerializer(data=share_payload)
    assert share_serializer.is_valid(), share_serializer.errors

    get_response = auth_client.get(run_share_url(execution_id))
    assert get_response.status_code == status.HTTP_200_OK, get_response.content
    assert get_response.json()["token"] == share_payload["token"]

    anonymous_client = APIClient()
    public_response = anonymous_client.get(
        shared_run_public_url(share_payload["token"])
    )
    assert public_response.status_code == status.HTTP_200_OK, public_response.content
    assert public_response["Cache-Control"] == "no-store"
    report = cast(dict[str, Any], public_response.json())
    report_serializer = SharedRunReportResponseSerializer(data=report)
    assert report_serializer.is_valid(), report_serializer.errors
    assert report["status"] == expected_status
    report_counts = report["counts"]
    assert report_counts["done"] == (
        report_counts["passed"] + report_counts["failed"] + report_counts["not_scored"]
    )
    assert report_counts["total"] == (
        report_counts["queued"]
        + report_counts["running"]
        + report_counts["grading"]
        + report_counts["done"]
        + report_counts["interrupted"]
        + report_counts["not_started"]
    )
    assert report_counts == dict(expected_counts), (
        f"report_counts={report_counts} != expected_counts={dict(expected_counts)}"
    )
    assert_no_listen_url_leak(
        report,
        forbidden_urls=forbidden_listen_urls,
        surface="GET /shared-runs/{token}/",
    )

    delete_response = auth_client.delete(run_share_url(execution_id))
    assert delete_response.status_code == status.HTTP_204_NO_CONTENT

    after_revoke_get = auth_client.get(run_share_url(execution_id))
    assert after_revoke_get.status_code == status.HTTP_404_NOT_FOUND

    after_revoke_public = anonymous_client.get(
        shared_run_public_url(share_payload["token"])
    )
    assert after_revoke_public.status_code == status.HTTP_404_NOT_FOUND
    return report


def run_fake_guest_integration(
    script_name: str,
    *,
    organization: Organization,
    user: User,
    workspace: Workspace,
    auth_client: WorkspaceAwareAPIClient,
    job: HostedHarnessJob | None = None,
    cancel_at_await: bool = False,
    on_await_cancel: Callable[[HostedHarnessJob, threading.Event], None] | None = None,
    on_step_complete: Callable[
        [int, Any, dict[str, Any], SteppingFakeGuestReplayer], None
    ]
    | None = None,
    on_after_post: Callable[[str, dict[str, object], dict[str, Any]], None]
    | None = None,
    sample_trial_refs: Sequence[int] | None = None,
    extra_metadata: dict[str, Any] | None = None,
    connector_override: str | None = None,
    source_override: dict[str, Any] | None = None,
    critical_scenario_indices: Sequence[int] = (),
    external_action_tools: Sequence[str] = (),
    clock: VirtualClock | None = None,
    check_share_blocked_mid_run: bool = True,
    assert_t6_gap_resync: bool = True,
    receipt_transcript_overrides: Mapping[int, tuple[TurnSpec, ...]] | None = None,
    strip_target_cost_trial_refs: Sequence[int] = (),
) -> IntegrationRunResult:
    """Drive a fake-guest YAML script step-by-step against the full live-view stack."""
    script = load_script(script_name)
    active_clock = clock or VirtualClock()
    cache.clear()

    settings_override = override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=True,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer",
                "CONFIG": {"expiry": 600, "capacity": 10000},
            }
        },
        FRONTEND_BASE_URL="https://app.futureagi.com",
    )

    with (
        capture_application_logs() as captured_logs,
        settings_override,
        active_clock.patch_timezone_now(),
        patch("simulate.services.hosted_harness_ingestion.dispatch_worker_read"),
        patch("simulate.services.alk_simulate_ingestion._dispatch_csat_once"),
        patch("simulate.tasks.eval_summary_tasks.run_eval_summary_task.apply_async"),
        patch(
            "simulate.tasks.hosted_harness_usage.seal_hosted_harness_usage.apply_async"
        ),
    ):
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        run_job = job or create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix=f"lv-q1-{script.name}",
            extra_metadata=extra_metadata,
            connector_override=connector_override,
            source_override=source_override,
            critical_scenario_indices=critical_scenario_indices,
            external_action_tools=external_action_tools,
        )
        assert run_job.test_execution_id is not None
        execution_id = run_job.test_execution_id
        execution_keys, call_ids_by_key = ordered_execution_keys_and_calls(run_job)
        sampled_refs = (
            frozenset(sample_trial_refs)
            if sample_trial_refs is not None
            else _default_sample_trial_refs(script)
        )
        sampled_keys = {
            execution_keys[index]
            for index in sampled_refs
            if 0 <= index < len(execution_keys)
        }

        observations: list[StepObservation] = []
        step_snapshots: dict[int, dict[str, Any]] = {}
        rest_events: list[dict[str, Any]] = []
        ws_event_frames: list[dict[str, Any]] = []
        ws_resync_count = 0
        pre_receipt_trial_evidence: dict[str, list[dict[str, Any]]] = {}
        final_trial_evidence: dict[str, dict[str, Any]] = {}
        receipted_keys: set[str] = set()
        rest_cursor_value = 0
        snapshot_cursor_value = 0
        current_step_index: int | None = None
        share_blocked_checked = False
        replayer_holder: list[SteppingFakeGuestReplayer] = []

        def _fetch_snapshot(trigger: str) -> dict[str, Any]:
            nonlocal snapshot_cursor_value
            set_workspace_context(
                workspace=workspace, organization=organization, user=user
            )
            response = auth_client.get(live_snapshot_url(execution_id))
            assert response.status_code == status.HTTP_200_OK, response.content
            snapshot = cast(dict[str, Any], response.json())
            attempt_id = (
                replayer_holder[0].current_attempt.id
                if replayer_holder and replayer_holder[0]._attempt is not None
                else None
            )
            snapshot_cursor_value = assert_snapshot_invariants(
                snapshot,
                job=run_job,
                expected_total=script.scenario_count,
                previous_cursor=snapshot_cursor_value,
                forbidden_listen_urls=transport.observed_listen_urls,
                current_attempt_id=attempt_id,
            )
            observations.append(
                StepObservation(
                    trigger=trigger,
                    step_index=current_step_index,
                    snapshot=snapshot,
                    server_now=active_clock.now,
                )
            )
            return snapshot

        def _catch_up_rest_events(expected_cursor: str) -> None:
            nonlocal rest_cursor_value
            while True:
                params: dict[str, Any] = {"limit": 200}
                if rest_cursor_value > 0:
                    params["after"] = str(rest_cursor_value)
                response = auth_client.get(live_events_url(execution_id), params)
                assert response.status_code == status.HTTP_200_OK, response.content
                page = response.json()
                serializer = LiveRunEventsResponseSerializer(data=page)
                assert serializer.is_valid(), serializer.errors
                assert_no_listen_url_leak(
                    page,
                    forbidden_urls=transport.observed_listen_urls,
                    surface="GET /live/events/",
                )
                for item in page["events"]:
                    assert item["type"] in _LIVE_EVENT_TYPES
                    assert item["type"] != "log"
                    assert item["seq"] > rest_cursor_value
                    rest_cursor_value = item["seq"]
                    rest_events.append(item)
                if page["cursor"]:
                    assert int(page["cursor"]) >= rest_cursor_value
                if not page["has_more"]:
                    break
            expected_cursor_int = int(expected_cursor) if expected_cursor else 0
            assert rest_cursor_value == expected_cursor_int, (
                f"REST /live/events cursor ({rest_cursor_value}) != snapshot cursor ({expected_cursor_int})"
            )

        def _sample_trial_evidence(
            scenario_key: str,
            *,
            expect_final: bool,
        ) -> dict[str, Any]:
            call_id = call_ids_by_key[scenario_key]
            response = auth_client.get(live_trial_url(execution_id, call_id))
            assert response.status_code == status.HTTP_200_OK, response.content
            assert response["Cache-Control"] == "no-store"
            evidence = cast(dict[str, Any], response.json())
            serializer = LiveTrialEvidenceResponseSerializer(data=evidence)
            assert serializer.is_valid(), serializer.errors
            assert evidence["final"] is expect_final
            if expect_final:
                assert evidence["listen"]["available"] is False
                assert evidence["listen"]["url"] is None
                assert_no_listen_url_leak(
                    evidence,
                    forbidden_urls=transport.observed_listen_urls,
                    surface=f"GET /live/trials/{call_id}/ (final)",
                )
                final_trial_evidence[scenario_key] = evidence
            else:
                pre_receipt_trial_evidence.setdefault(scenario_key, []).append(evidence)
            return evidence

        def _handle_after_post(path: str, payload: dict[str, object]) -> None:
            nonlocal share_blocked_checked
            if path.endswith("/events/"):
                snapshot = _fetch_snapshot("post_events")
                _catch_up_rest_events(snapshot["cursor"])
                if (
                    check_share_blocked_mid_run
                    and not share_blocked_checked
                    and snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
                ):
                    share_resp = auth_client.post(
                        run_share_url(execution_id), {}, format="json"
                    )
                    assert share_resp.status_code == status.HTTP_409_CONFLICT
                    share_blocked_checked = True

                raw_events = payload.get("events")
                if isinstance(raw_events, list):
                    for envelope in raw_events:
                        if not isinstance(envelope, dict):
                            continue
                        event_type = envelope.get("type")
                        inner = envelope.get("payload")
                        if not isinstance(inner, dict):
                            continue
                        scenario_key = inner.get("scenario_key")
                        if (
                            isinstance(scenario_key, str)
                            and scenario_key in sampled_keys
                            and event_type
                            in {
                                str(EventType.SCENARIO_STARTED),
                                str(EventType.SCENARIO_TURN),
                                str(EventType.SCENARIO_GRADING),
                            }
                        ):
                            _sample_trial_evidence(
                                scenario_key,
                                expect_final=(scenario_key in receipted_keys),
                            )
                if on_after_post is not None:
                    on_after_post(path, payload, snapshot)
            elif path.endswith("/results/"):
                scenario_key = payload.get("scenario_key")
                if isinstance(scenario_key, str):
                    receipted_keys.add(scenario_key)
                snapshot = _fetch_snapshot("post_results")
                if isinstance(scenario_key, str) and scenario_key in sampled_keys:
                    _sample_trial_evidence(scenario_key, expect_final=True)
                if on_after_post is not None:
                    on_after_post(path, payload, snapshot)

        transport = _ObservingDjangoTransport(on_after_post=_handle_after_post)
        resolved_cancel_hook = on_await_cancel or (
            trigger_real_stop if cancel_at_await else None
        )
        replayer = SteppingFakeGuestReplayer(
            run_job,
            script,
            clock=active_clock,
            transport=transport,
            on_await_cancel=resolved_cancel_hook,
            cancel_event=threading.Event(),
            receipt_transcript_overrides=receipt_transcript_overrides,
            strip_target_cost_trial_refs=strip_target_cost_trial_refs,
        )
        replayer_holder.append(replayer)

        def _check_initial_state() -> dict[str, Any]:
            nonlocal rest_cursor_value
            initial = _fetch_snapshot("initial")
            rest_cursor_value = int(initial["cursor"]) if initial["cursor"] else 0
            return initial

        def _run_step(
            step_index: int, step: Any
        ) -> tuple[_StepOutcome, dict[str, Any]]:
            nonlocal current_step_index
            set_workspace_context(
                workspace=workspace, organization=organization, user=user
            )
            current_step_index = step_index
            outcome = replayer.execute_step_at(step_index, step)
            if isinstance(
                step,
                (
                    DelayStep,
                    AwaitCancelStep,
                    ManifestStep,
                    CleanupStep,
                    ReceiptStep,
                    TrialStep,
                ),
            ):
                latest = _fetch_snapshot(
                    f"after_step_{step_index}_{type(step).__name__}"
                )
                _catch_up_rest_events(latest["cursor"])
            else:
                latest = observations[-1].snapshot
            step_snapshots[step_index] = latest
            if on_step_complete is not None:
                on_step_complete(step_index, step, latest, replayer)
            return outcome, latest

        def _finish_replay() -> tuple[ReplayReport, dict[str, Any]]:
            nonlocal current_step_index
            set_workspace_context(
                workspace=workspace, organization=organization, user=user
            )
            current_step_index = None
            report = replayer.finish()
            final_snap = _fetch_snapshot("final")
            _catch_up_rest_events(final_snap["cursor"])
            return report, final_snap

        def _record_ws_frames(frames: list[dict[str, Any]]) -> None:
            nonlocal ws_resync_count
            for frame in frames:
                assert_no_listen_url_leak(
                    frame,
                    forbidden_urls=transport.observed_listen_urls,
                    surface="WebSocket LiveRunConsumer frame",
                )
                frame_type = frame.get("type")
                if frame_type == LiveWsFrameType.EVENT.value:
                    serializer = LiveWsEventFrameSerializer(data=frame)
                    assert serializer.is_valid(), serializer.errors
                    assert frame["event"]["type"] in _LIVE_EVENT_TYPES
                    assert frame["event"]["type"] != "log"
                    ws_event_frames.append(frame)
                elif frame_type == LiveWsFrameType.RESYNC.value:
                    resync_serializer = LiveWsResyncFrameSerializer(data=frame)
                    assert resync_serializer.is_valid(), resync_serializer.errors
                    ws_resync_count += 1
                else:
                    raise AssertionError(
                        f"Unexpected LiveRunConsumer WS frame: {frame}"
                    )

        async def _drive_async() -> tuple[dict[str, Any], ReplayReport, dict[str, Any]]:
            socket = await _connect_live_ws(user, execution_id, workspace.id)
            try:
                initial_snap = await sync_to_async(_check_initial_state)()
                await sync_to_async(replayer.prepare)()
                for step_index, step in enumerate(script.steps):
                    outcome, _ = await sync_to_async(_run_step)(step_index, step)
                    _record_ws_frames(await _drain_ws_frames(socket))
                    if outcome in {
                        _StepOutcome.CANCELLED_EXTERNALLY,
                        _StepOutcome.AWAIT_CANCEL_TIMED_OUT,
                    }:
                        break
                report, final_snap = await sync_to_async(_finish_replay)()
                deadline = asyncio.get_running_loop().time() + 5.0
                while len(ws_event_frames) < len(rest_events) or (
                    report.receipts_sent > 0 and ws_resync_count == 0
                ):
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    if await socket.receive_nothing(timeout=min(0.25, remaining)):
                        continue
                    raw = await socket.receive_output(timeout=5)
                    assert raw["type"] == "websocket.send", (
                        f"Unexpected WS output: {raw}"
                    )
                    _record_ws_frames([json.loads(raw["text"])])
                _record_ws_frames(await _drain_ws_frames(socket, settle_timeout=0.2))
                return initial_snap, report, final_snap
            finally:
                await socket.disconnect()

        initial_snapshot, report, final_snapshot = asyncio.run(_drive_async())

        # Assert exact 1:1 parity between LiveRunConsumer WS stream and REST /live/events/.
        ws_projected = [frame["event"] for frame in ws_event_frames]
        assert len(ws_projected) == len(rest_events), (
            f"WS pushed {len(ws_projected)} events ({[e['seq'] for e in ws_projected]}) "
            f"vs REST {len(rest_events)} ({[e['seq'] for e in rest_events]})"
        )
        for ws_event, rest_event in zip(ws_projected, rest_events, strict=True):
            assert ws_event["seq"] == rest_event["seq"]
            assert ws_event["type"] == rest_event["type"]
            assert ws_event["scenario_key"] == rest_event["scenario_key"]
            assert ws_event["payload"] == rest_event["payload"]
        if report.receipts_sent > 0:
            assert ws_resync_count >= 1

        # T6 gap resync check: simulate dropping a middle WS sequence and resyncing via ?after=.
        if assert_t6_gap_resync and len(ws_event_frames) >= 3:
            midpoint = len(ws_event_frames) // 2
            seq_before_gap = ws_event_frames[midpoint - 1]["seq"]
            expected_after_gap = [
                frame["event"] for frame in ws_event_frames[midpoint:]
            ]
            recovered: list[dict[str, Any]] = []
            cursor_after = str(seq_before_gap)
            while True:
                gap_response = auth_client.get(
                    live_events_url(execution_id),
                    {"after": cursor_after, "limit": 200},
                )
                assert gap_response.status_code == status.HTTP_200_OK
                gap_page = gap_response.json()
                recovered.extend(gap_page["events"])
                cursor_after = gap_page["cursor"]
                if not gap_page["has_more"]:
                    break
            assert [item["seq"] for item in recovered] == [
                item["seq"] for item in expected_after_gap
            ]
            assert len({item["seq"] for item in recovered}) == len(recovered)

        # T17 DB check: zero listen_url stored in HostedHarnessEvent rows.
        stored_events = list(
            HostedHarnessEvent.no_workspace_objects.filter(attempt__job=run_job).values(
                "event_type", "payload"
            )
        )
        assert_no_listen_url_leak(
            stored_events,
            forbidden_urls=transport.observed_listen_urls,
            surface="HostedHarnessEvent DB rows",
        )
        assert captured_logs, (
            f"Expected application log capture to record events during {script.name}"
        )
        assert_no_listen_leak_in_logs(
            captured_logs,
            forbidden_secrets=transport.observed_listen_urls,
            surface=f"application logs ({script.name})",
        )

        run_job.refresh_from_db()
        execution = TestExecution.no_workspace_objects.get(id=execution_id)
        return IntegrationRunResult(
            script=script,
            job=run_job,
            execution=execution,
            attempt=replayer.current_attempt,
            report=report,
            initial_snapshot=initial_snapshot,
            observations=observations,
            final_snapshot=final_snapshot,
            rest_events=rest_events,
            ws_event_frames=ws_event_frames,
            ws_resync_count=ws_resync_count,
            pre_receipt_trial_evidence=pre_receipt_trial_evidence,
            final_trial_evidence=final_trial_evidence,
            observed_listen_urls=tuple(transport.observed_listen_urls),
            execution_keys=execution_keys,
            call_ids_by_key=call_ids_by_key,
            clock=active_clock,
            step_snapshots=step_snapshots,
            captured_logs=tuple(captured_logs),
        )


def assert_stop_record_matches(
    job: HostedHarnessJob,
    snapshot: Mapping[str, Any],
    *,
    expected_kind: str,
    expected_status: str,
    expected_confirmed_by: str | None,
    expected_provider: str | None = None,
    expected_history_len: int = 1,
) -> list[dict[str, Any]]:
    stop = snapshot["run"]["stop"]
    stops = cast(list[dict[str, Any]], snapshot["run"]["stops"])
    assert stop is not None
    assert stop["kind"] == expected_kind
    assert stop["status"] == expected_status
    assert stop["confirmed_by"] == expected_confirmed_by
    assert stop["provider"] == expected_provider
    assert len(stops) == expected_history_len
    assert stops[0]["kind"] == expected_kind
    assert stops[0]["status"] == expected_status
    assert stops[0]["confirmed_by"] == expected_confirmed_by
    db_records = list(
        RunStopRecord.no_workspace_objects.filter(job=job).order_by(
            "-requested_at", "-stop_number"
        )
    )
    assert len(db_records) == expected_history_len
    assert db_records[0].kind == expected_kind
    assert db_records[0].status == expected_status
    assert (db_records[0].confirmed_by or None) == expected_confirmed_by
    assert len(stop_history(job)) == expected_history_len
    return stops
