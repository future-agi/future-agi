from __future__ import annotations

import hashlib
import json
import logging
import struct
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from django.utils import timezone

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.canonical_json import canonical_digest, canonical_json_bytes
from simulate.services.harness_cancel import (
    Confirmation,
    cancel_status,
    record_confirmation,
)
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    AttemptCapability,
    record_cleanup,
    register_attempt,
    request_cancellation,
)
from simulate.testing.fake_guest.constants import (
    ATTEMPT_API_PREFIX,
    EVENT_SCHEMA_VERSION,
    MANIFEST_SCHEMA_VERSION,
    MAX_EVENT_BATCH_SIZE,
    MAX_EVENT_PAYLOAD_BYTES,
    REQUIRED_COMPLETE_MANIFEST_KINDS,
    RESULT_SCHEMA_VERSION,
    ArtifactKind,
    CancelReason,
    CleanupOutcome,
    EventType,
    FailureDomain,
    HarnessStage,
    Modality,
    ReceiptStatus,
    StopConfirmationOutcome,
    TurnRole,
)
from simulate.testing.fake_guest.schema import (
    ArtifactStep,
    AwaitCancelStep,
    CleanupStep,
    DelayStep,
    EventStep,
    FailureSpec,
    FakeGuestScript,
    ManifestStep,
    ReceiptSpec,
    ReceiptStep,
    TrialStep,
    TurnSpec,
    load_script,
    parse_turn_payload,
)
from simulate.testing.fake_guest.transport import (
    DjangoClientTransport,
    GuestTransport,
    HttpTransport,
    TransportResponse,
)

logger = logging.getLogger(__name__)

_ALLOWED_ARTIFACTS_BY_LEVEL: dict[str, frozenset[ArtifactKind]] = {
    "metadata-only": frozenset(
        {ArtifactKind.BUILD, ArtifactKind.RESULT, ArtifactKind.LOG}
    ),
    "traces": frozenset(
        {
            ArtifactKind.BUILD,
            ArtifactKind.RESULT,
            ArtifactKind.LOG,
            ArtifactKind.TRACE,
            ArtifactKind.TOOL_TRACE,
            ArtifactKind.TRANSCRIPT,
            ArtifactKind.WORLD_STATE,
        }
    ),
    "traces-and-recordings": frozenset(ArtifactKind) - {ArtifactKind.OTHER},
    "full": frozenset(ArtifactKind),
}


class FakeGuestReplayError(RuntimeError):
    """Raised when the platform rejects a non-best-effort fake guest request."""


class _StepOutcome(StrEnum):
    CONTINUE = "continue"
    CANCELLED_EXTERNALLY = "cancelled_externally"
    AWAIT_CANCEL_TIMED_OUT = "await_cancel_timed_out"


@dataclass(frozen=True)
class TrialTarget:
    scenario_key: str
    scenario_id: str


@dataclass(frozen=True)
class UploadedArtifact:
    artifact_id: str
    kind: ArtifactKind
    size: int
    scenario_key: str | None


@dataclass
class _ActiveTrialState:
    step: TrialStep
    started_at: datetime
    emitted_turns: list[TurnSpec]


@dataclass(frozen=True)
class ReplayReport:
    script_name: str
    job_id: str
    attempt_id: str
    attempt_number: int
    events_sent: int
    events_accepted: int
    rejected_events: tuple[dict[str, object], ...]
    receipts_sent: int
    artifacts_uploaded: int
    manifest_sent: bool
    final_job_state: str
    final_cancel_status: str | None
    simulated_elapsed_s: float
    max_event_gap_s: float
    emitted_event_types: tuple[str, ...]
    stopped_externally: bool
    cancel_received: bool


def _rfc3339(value: datetime) -> str:
    utc_value = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return utc_value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _silent_wav_bytes(sample_count: int = 80) -> bytes:
    """Minimal valid RIFF/WAVE PCM payload for voice recording artifact uploads."""
    data_size = sample_count * 2
    riff_size = 36 + data_size
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00" * data_size)


def _transcript_role(role: TurnRole) -> str:
    if role == TurnRole.CALLER:
        return "user"
    if role in {TurnRole.AGENT, TurnRole.WORKER}:
        return "assistant"
    return "system"


_HEALTHY_HEARTBEAT_INTERVAL_S = 5.0


class FakeGuestReplayer:
    """Replays a YAML script against hosted-harness attempt ingestion endpoints."""

    def __init__(
        self,
        job: HostedHarnessJob,
        script: FakeGuestScript,
        *,
        transport: GuestTransport | None = None,
        capability: AttemptCapability | None = None,
        endpoint_base_url: str = "https://platform.example",
        speed: float = 0.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        start_time: datetime | None = None,
        cancel_event: threading.Event | None = None,
        poll_db_cancel: bool = False,
        on_await_cancel: Callable[[HostedHarnessJob, threading.Event], None]
        | None = None,
        cancel_wait_timeout_s: float = 0.0,
        cancel_poll_interval_s: float = 0.2,
        resume_launched: bool = True,
        auto_provision_if_empty: bool = False,
        pre_terminal_delay_s: float = 0.0,
        post_cancel_delay_s: float = 0.0,
        listen_url_override: str | None = None,
        trial_active_delay_s: float = 0.0,
        trial_active_delay_ref: int | None = None,
        trial_grading_delay_s: float = 0.0,
        trial_grading_delay_ref: int | None = None,
        emit_usage_report: bool = False,
    ) -> None:
        self._job = job
        self._script = script
        self._transport = transport or DjangoClientTransport()
        self._capability = capability
        self._endpoint_base_url = endpoint_base_url
        self._speed = speed
        self._sleep_fn = sleep_fn
        self._start_time = start_time or timezone.now()
        self._now = self._start_time
        self._cancel_event = cancel_event
        self._poll_db_cancel = poll_db_cancel
        self._on_await_cancel = on_await_cancel
        self._cancel_wait_timeout_s = cancel_wait_timeout_s
        self._cancel_poll_interval_s = max(0.01, cancel_poll_interval_s)
        self._resume_launched = resume_launched
        self._auto_provision_if_empty = auto_provision_if_empty
        self._pre_terminal_delay_s = max(0.0, float(pre_terminal_delay_s))
        self._post_cancel_delay_s = max(0.0, float(post_cancel_delay_s))
        self._listen_url_override = (
            listen_url_override.strip()
            if isinstance(listen_url_override, str) and listen_url_override.strip()
            else None
        )
        self._trial_active_delay_s = max(0.0, float(trial_active_delay_s))
        self._trial_active_delay_ref = trial_active_delay_ref
        self._trial_grading_delay_s = max(0.0, float(trial_grading_delay_s))
        self._trial_grading_delay_ref = trial_grading_delay_ref
        self._emit_usage_report = bool(emit_usage_report)
        self._billable_trial_keys: list[str] = []

        self._sequence = 0
        self._events_sent = 0
        self._events_accepted = 0
        self._rejected_events: list[dict[str, object]] = []
        self._emitted_event_types: list[str] = []
        self._receipts_sent = 0
        self._manifest_sent = False
        self._uploaded_artifacts: dict[str, UploadedArtifact] = {}
        self._last_event_at: datetime | None = None
        self._max_event_gap_s = 0.0
        self._active_trials: dict[int, _ActiveTrialState] = {}
        self._completed_trials: set[int] = set()
        self._receipt_counts: dict[ReceiptStatus, int] = {
            ReceiptStatus.PASSED: 0,
            ReceiptStatus.FAILED: 0,
            ReceiptStatus.ERRORED: 0,
            ReceiptStatus.SKIPPED: 0,
        }
        self._terminal_sent = False
        self._stopped_externally = False
        self._cancel_received = False
        self._in_post_cancel_phase = False
        self._script_has_await_cancel = any(
            isinstance(step, AwaitCancelStep) for step in script.steps
        )
        self._attempt: HostedHarnessAttempt | None = None
        self._token = ""
        self._fence = ""
        self._targets: list[TrialTarget] = []
        self._selected_trial_refs: set[int] = set()
        self._is_rerun = False
        self._is_resumed_stop_script = False

    def run(self) -> ReplayReport:
        self._prepare_attempt()
        self._targets = self._resolve_targets()
        self._validate_target_capacity()

        for step_index, step in enumerate(self._script.steps):
            if not self._in_post_cancel_phase and self._cancel_requested():
                self._handle_external_cancel()
                break
            outcome = self._execute_step(step, step_index=step_index)
            if outcome == _StepOutcome.CANCELLED_EXTERNALLY:
                self._handle_external_cancel()
                break
            if outcome == _StepOutcome.AWAIT_CANCEL_TIMED_OUT:
                break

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

    def _prepare_attempt(self) -> None:
        capability = self._capability
        if capability is None:
            provider_ref = f"fake-guest-{uuid.uuid4().hex[:12]}"
            capability = register_attempt(
                self._job.id,
                endpoint_base_url=self._endpoint_base_url,
                provider_ref=provider_ref,
                resume_launched=self._resume_launched,
            )
        self._capability = capability
        self._attempt = capability.attempt
        self._token = capability.token
        self._fence = capability.fence

        update_fields = ["state", "heartbeat_at", "updated_at"]
        self._attempt.state = HostedHarnessAttempt.State.RUNNING
        self._attempt.heartbeat_at = timezone.now()
        if not self._attempt.provider_ref:
            self._attempt.provider_ref = f"fake-guest-{self._attempt.id}"
            update_fields.append("provider_ref")
        self._attempt.save(update_fields=update_fields)

        self._job.refresh_from_db()
        if self._job.state == HostedHarnessJob.State.PROVISIONING:
            self._job.state = HostedHarnessJob.State.RUNNING
            self._job.save(update_fields=["state", "updated_at"])

    def _attempt_path(self, suffix: str) -> str:
        assert self._attempt is not None
        return f"{ATTEMPT_API_PREFIX}/{self._attempt.id}/{suffix.lstrip('/')}"

    def _resolve_targets(self) -> list[TrialTarget]:
        executions = list(
            HostedHarnessExecution.no_workspace_objects.filter(job=self._job)
            .select_related("source_scenario")
            .order_by("created_at", "id")
        )
        if executions:
            all_targets = [
                TrialTarget(
                    scenario_key=execution.execution_key,
                    scenario_id=str(execution.source_scenario.scenario_id),
                )
                for execution in executions
            ]
        else:
            registrations = list(
                HostedHarnessScenario.no_workspace_objects.filter(
                    job=self._job, scenario__isnull=False
                ).order_by("created_at", "id")
            )
            if registrations:
                all_targets = [
                    TrialTarget(
                        scenario_key=reg.scenario_key,
                        scenario_id=str(reg.scenario_id),
                    )
                    for reg in registrations
                ]
            elif self._auto_provision_if_empty:
                all_targets = self._provision_synthetic_scenarios()
            else:
                raise FakeGuestReplayError(
                    f"Job {self._job.id} has no registered HostedHarnessExecution or "
                    "HostedHarnessScenario rows"
                )

        rerun_keys = (self._job.payload.get("metadata") or {}).get(RERUN_EXECUTION_KEYS)
        if rerun_keys:
            allowed = set(rerun_keys)
            present = {target.scenario_key for target in all_targets}
            missing = sorted(allowed - present)
            if missing:
                raise FakeGuestReplayError(
                    f"Job {self._job.id} rerun_execution_keys reference unknown "
                    f"executions: {missing}"
                )
            self._is_rerun = True
            self._selected_trial_refs = {
                index
                for index, target in enumerate(all_targets)
                if target.scenario_key in allowed
            }
        else:
            self._is_rerun = False
            self._selected_trial_refs = set(range(len(all_targets)))

        self._is_resumed_stop_script = self._is_rerun and self._script_has_await_cancel
        return all_targets

    def _provision_synthetic_scenarios(self) -> list[TrialTarget]:
        count = self._job.scenario_count or self._script.scenario_count
        personas = [
            {
                "scenario_key": f"{self._script.name}-scenario-{index + 1:03d}",
                "name": f"Scenario {index + 1}",
                "situation": f"Synthetic scenario {index + 1} for {self._script.name}",
                "outcome": "Agent handles request according to policy",
            }
            for index in range(count)
        ]
        provision_resp = self._post_json(
            "scenarios/",
            {
                "operation": "provision",
                "name": f"Fake guest {self._script.name}",
                "modality": str(self._script.modality),
                "personas": personas,
            },
        )
        result = (provision_resp.body or {}).get("result")
        if not isinstance(result, dict):
            raise FakeGuestReplayError("Scenario provision returned invalid result")
        run_test_id = result["run_test_id"]
        scenarios = result["scenarios"]
        self._post_json(
            "scenarios/",
            {
                "operation": "begin",
                "run_test_id": run_test_id,
                "scenario_keys": [item["scenario_key"] for item in scenarios],
            },
        )
        self._job.refresh_from_db()
        return [
            TrialTarget(
                scenario_key=str(item["scenario_key"]),
                scenario_id=str(item["scenario_id"]),
            )
            for item in scenarios
        ]

    def _validate_target_capacity(self) -> None:
        max_ref = -1
        for step in self._script.steps:
            if isinstance(step, (TrialStep, ReceiptStep)):
                max_ref = max(max_ref, step.trial_ref)
            elif isinstance(step, EventStep):
                if step.trial_ref is not None:
                    max_ref = max(max_ref, step.trial_ref)
                for active_ref in step.active_trials:
                    max_ref = max(max_ref, active_ref)
            elif isinstance(step, ArtifactStep) and step.trial_ref is not None:
                max_ref = max(max_ref, step.trial_ref)
        if max_ref >= len(self._targets):
            raise FakeGuestReplayError(
                f"Script {self._script.name!r} references trial index {max_ref}, "
                f"but job {self._job.id} only has {len(self._targets)} executions"
            )

    def _target(self, trial_ref: int) -> TrialTarget:
        return self._targets[trial_ref]

    def _current_scenario_counts(self) -> dict[str, int]:
        return {
            "passed": self._receipt_counts[ReceiptStatus.PASSED],
            "failed": self._receipt_counts[ReceiptStatus.FAILED],
            "errored": self._receipt_counts[ReceiptStatus.ERRORED],
            "skipped": self._receipt_counts[ReceiptStatus.SKIPPED],
        }

    def _configured_stop_cleanup(
        self,
    ) -> tuple[CleanupOutcome, StopConfirmationOutcome]:
        if self._script_has_await_cancel:
            for step in reversed(self._script.steps):
                if isinstance(step, CleanupStep):
                    return step.outcome, step.stop_confirmation
        return CleanupOutcome.VERIFIED_ABSENT, StopConfirmationOutcome.SANDBOX_ABSENT

    def _emit_healthy_heartbeat(self) -> None:
        active_keys = [
            self._target(ref).scenario_key for ref in sorted(self._active_trials)
        ]
        queued = max(
            0,
            len(self._selected_trial_refs)
            - len(self._completed_trials)
            - len(self._active_trials),
        )
        self._emit_event(
            HarnessStage.RUNNING,
            EventType.HEARTBEAT,
            {"active": active_keys, "queued": queued},
        )

    def _wait_wall_seconds(
        self,
        wall_seconds: float,
        *,
        interrupt_on_cancel: bool,
        emit_heartbeats: bool = False,
    ) -> None:
        if wall_seconds <= 0:
            return
        if not emit_heartbeats or wall_seconds < _HEALTHY_HEARTBEAT_INTERVAL_S:
            self._now = self._now + timedelta(seconds=wall_seconds)
            if self._sleep_fn is not time.sleep:
                self._sleep_fn(wall_seconds)
            elif interrupt_on_cancel and self._cancel_event is not None:
                self._cancel_event.wait(timeout=wall_seconds)
            else:
                self._sleep_fn(wall_seconds)
            if self._sleep_fn is time.sleep:
                self._now = max(self._now, timezone.now())
            return

        remaining = wall_seconds
        while remaining > 0:
            slice_s = min(_HEALTHY_HEARTBEAT_INTERVAL_S, remaining)
            if self._sleep_fn is not time.sleep:
                self._sleep_fn(slice_s)
            elif interrupt_on_cancel and self._cancel_event is not None:
                self._cancel_event.wait(timeout=slice_s)
            else:
                self._sleep_fn(slice_s)
            self._now = self._now + timedelta(seconds=slice_s)
            if self._sleep_fn is time.sleep:
                self._now = max(self._now, timezone.now())
            remaining -= slice_s
            if interrupt_on_cancel and self._cancel_requested(check_db=True):
                return
            if remaining > 0:
                self._emit_healthy_heartbeat()

    def _advance_delay(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._now = self._now + timedelta(seconds=seconds)
        if self._speed > 0:
            wall_seconds = seconds / self._speed
            if self._sleep_fn is not time.sleep:
                self._sleep_fn(wall_seconds)
            elif self._cancel_event is not None:
                self._cancel_event.wait(timeout=wall_seconds)
            else:
                self._sleep_fn(wall_seconds)

    def _cancel_requested(self, *, check_db: bool = False) -> bool:
        if self._cancel_event is not None and self._cancel_event.is_set():
            return True
        if check_db or self._poll_db_cancel:
            return HostedHarnessJob.no_workspace_objects.filter(
                id=self._job.id, cancel_requested_at__isnull=False
            ).exists()
        return False

    def _post_json(self, suffix: str, payload: dict[str, object]) -> TransportResponse:
        response = self._transport.post_json(
            self._attempt_path(suffix),
            payload,
            token=self._token,
            fence=self._fence,
        )
        if response.status_code != 200:
            raise FakeGuestReplayError(
                f"POST {suffix} failed with HTTP {response.status_code}: {response.text}"
            )
        return response

    def _emit_events(
        self, items: list[tuple[HarnessStage, EventType, dict[str, object]]]
    ) -> None:
        assert self._attempt is not None
        if not items:
            return
        for offset in range(0, len(items), MAX_EVENT_BATCH_SIZE):
            chunk = items[offset : offset + MAX_EVENT_BATCH_SIZE]
            envelopes: list[dict[str, object]] = []
            for stage, event_type, payload in chunk:
                payload_bytes = canonical_json_bytes(payload)
                if len(payload_bytes) > MAX_EVENT_PAYLOAD_BYTES:
                    raise FakeGuestReplayError(
                        f"Event {event_type} payload ({len(payload_bytes)} bytes) "
                        "exceeds 32 KB limit"
                    )
                if self._last_event_at is not None:
                    gap = (self._now - self._last_event_at).total_seconds()
                    if gap > self._max_event_gap_s:
                        self._max_event_gap_s = gap
                self._last_event_at = self._now
                self._sequence += 1
                envelopes.append(
                    {
                        "event_id": f"event_{uuid.uuid4().hex}",
                        "job_id": str(self._job.id),
                        "attempt_id": str(self._attempt.id),
                        "attempt_number": self._attempt.attempt_number,
                        "sequence": self._sequence,
                        "emitted_at": _rfc3339(self._now),
                        "stage": str(stage),
                        "type": str(event_type),
                        "payload": payload,
                        "digest": canonical_digest(payload),
                    }
                )
                self._emitted_event_types.append(str(event_type))
                if event_type == EventType.TERMINAL:
                    self._terminal_sent = True

            response = self._post_json(
                "events/",
                {
                    "schema_version": EVENT_SCHEMA_VERSION,
                    "events": envelopes,
                },
            )
            body = response.body or {}
            rejected_raw = body.get("rejected")
            rejected = (
                [item for item in rejected_raw if isinstance(item, dict)]
                if isinstance(rejected_raw, list)
                else []
            )
            self._events_sent += len(envelopes)
            self._events_accepted += len(envelopes) - len(rejected)
            self._rejected_events.extend(rejected)
            for item in rejected:
                if item.get("code") != "event_type_unknown":
                    logger.warning(
                        "fake_guest_event_rejected script=%s job=%s rejection=%s",
                        self._script.name,
                        self._job.id,
                        item,
                    )

    def _emit_event(
        self, stage: HarnessStage, event_type: EventType, payload: dict[str, object]
    ) -> None:
        self._emit_events([(stage, event_type, payload)])

    def _artifact_allowed(self, kind: ArtifactKind) -> bool:
        allowed = _ALLOWED_ARTIFACTS_BY_LEVEL.get(
            self._job.artifact_level, frozenset(ArtifactKind)
        )
        return kind in allowed

    def _upload_artifact(
        self,
        *,
        kind: ArtifactKind,
        raw_bytes: bytes,
        content_type: str,
        scenario_key: str | None = None,
    ) -> UploadedArtifact | None:
        if not self._artifact_allowed(kind):
            return None
        digest = hashlib.sha256(raw_bytes).hexdigest()
        artifact_id = f"sha256:{digest}"
        existing = self._uploaded_artifacts.get(artifact_id)
        if existing is not None:
            return existing
        headers: dict[str, str] = {
            "X-Artifact-Kind": str(kind),
            "X-Artifact-Size": str(len(raw_bytes)),
        }
        if scenario_key is not None:
            headers["X-Scenario-Key"] = scenario_key
        response = self._transport.put_bytes(
            self._attempt_path(f"artifacts/{digest}/"),
            raw_bytes,
            token=self._token,
            fence=self._fence,
            content_type=content_type,
            headers=headers,
        )
        if response.status_code not in {200, 201}:
            raise FakeGuestReplayError(
                f"PUT artifacts/{digest}/ ({kind}) failed with HTTP "
                f"{response.status_code}: {response.text}"
            )
        uploaded = UploadedArtifact(
            artifact_id=artifact_id,
            kind=kind,
            size=len(raw_bytes),
            scenario_key=scenario_key,
        )
        self._uploaded_artifacts[artifact_id] = uploaded
        return uploaded

    def _build_transcript_bytes(
        self, turns: tuple[TurnSpec, ...], call_started_at: datetime
    ) -> bytes:
        base_epoch = call_started_at.timestamp()
        messages: list[dict[str, object]] = []
        for turn in turns:
            role = _transcript_role(turn.role)
            if self._script.modality == Modality.VOICE:
                start_epoch = base_epoch + (turn.start_ms / 1000.0)
                end_ms = (
                    turn.end_ms if turn.end_ms is not None else turn.start_ms + 1000
                )
                stop_epoch = base_epoch + (end_ms / 1000.0)
                messages.append(
                    {
                        "role": role,
                        "content": turn.text,
                        "started_speaking_at": start_epoch,
                        "stopped_speaking_at": stop_epoch,
                    }
                )
            else:
                msg: dict[str, object] = {
                    "role": role,
                    "content": turn.text,
                    "at": base_epoch + (turn.start_ms / 1000.0),
                }
                if turn.tool_calls:
                    msg["tool_calls"] = [tc.to_payload() for tc in turn.tool_calls]
                messages.append(msg)
        document: dict[str, object] = {"messages": messages}
        if self._script.modality == Modality.VOICE:
            document["recording_offset_ms"] = 0
        return json.dumps(document, ensure_ascii=False).encode("utf-8")

    def _build_tool_trace_bytes(
        self, turns: tuple[TurnSpec, ...], call_started_at: datetime
    ) -> bytes | None:
        base_epoch = call_started_at.timestamp()
        lines: list[str] = []
        for turn in turns:
            for tc in turn.tool_calls:
                entry: dict[str, object] = {
                    "id": tc.id,
                    "name": tc.name,
                    "status": str(tc.status),
                    "latency_ms": tc.latency_ms,
                    "arguments": tc.args_preview,
                    "result": tc.result_preview,
                    "at": base_epoch + (turn.start_ms / 1000.0),
                }
                if turn.role == TurnRole.WORKER:
                    entry["worker"] = turn.participant
                lines.append(json.dumps(entry, ensure_ascii=False))
        if not lines:
            return None
        return ("\n".join(lines) + "\n").encode("utf-8")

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
        assert self._attempt is not None
        if check_cancel and not self._in_post_cancel_phase and self._cancel_requested():
            return False
        target = self._target(trial_ref)
        call_payload: dict[str, object] | None = None

        if receipt_spec.has_call and receipt_spec.status != ReceiptStatus.SKIPPED:
            transcript_id: str | None = None
            recording_ids: list[str] = []
            if upload_transcript and turns:
                uploaded = self._upload_artifact(
                    kind=ArtifactKind.TRANSCRIPT,
                    raw_bytes=self._build_transcript_bytes(turns, call_started_at),
                    content_type="application/json",
                    scenario_key=target.scenario_key,
                )
                if uploaded is not None:
                    transcript_id = uploaded.artifact_id
                if (
                    check_cancel
                    and not self._in_post_cancel_phase
                    and self._cancel_requested()
                ):
                    return False
            if upload_tool_trace or any(turn.tool_calls for turn in turns):
                trace_bytes = self._build_tool_trace_bytes(turns, call_started_at)
                if trace_bytes is not None:
                    self._upload_artifact(
                        kind=ArtifactKind.TOOL_TRACE,
                        raw_bytes=trace_bytes,
                        content_type="application/x-ndjson",
                        scenario_key=target.scenario_key,
                    )
                    if (
                        check_cancel
                        and not self._in_post_cancel_phase
                        and self._cancel_requested()
                    ):
                        return False
            if upload_recording:
                rec = self._upload_artifact(
                    kind=ArtifactKind.RECORDING_COMBINED,
                    raw_bytes=_silent_wav_bytes(),
                    content_type="audio/wav",
                    scenario_key=target.scenario_key,
                )
                if rec is not None:
                    recording_ids.append(rec.artifact_id)
                if (
                    check_cancel
                    and not self._in_post_cancel_phase
                    and self._cancel_requested()
                ):
                    return False

            ended_at = self._now
            if ended_at <= call_started_at:
                ended_at = call_started_at + timedelta(milliseconds=500)
                self._now = ended_at
            duration_ms = (
                receipt_spec.duration_ms
                if receipt_spec.duration_ms is not None
                else max(1, int((ended_at - call_started_at).total_seconds() * 1000))
            )
            call_payload = {
                "started_at": _rfc3339(call_started_at),
                "ended_at": _rfc3339(ended_at),
                "duration_ms": duration_ms,
                "turns": len(turns),
                "transcript_artifact": transcript_id,
                "recording_artifacts": recording_ids,
            }
            if receipt_spec.stop_reason is not None:
                call_payload["stop_reason"] = receipt_spec.stop_reason
            if receipt_spec.script_completed is not None:
                call_payload["script_completed"] = receipt_spec.script_completed
            if receipt_spec.target_metrics is not None:
                call_payload["target_metrics"] = (
                    receipt_spec.target_metrics.to_payload()
                )

        if check_cancel and not self._in_post_cancel_phase and self._cancel_requested():
            return False

        body: dict[str, object] = {
            "schema_version": RESULT_SCHEMA_VERSION,
            "job_id": str(self._job.id),
            "attempt_id": str(self._attempt.id),
            "attempt_number": self._attempt.attempt_number,
            "scenario_key": target.scenario_key,
            "scenario_id": target.scenario_id,
            "scenario_attempt": receipt_spec.scenario_attempt,
            "world_index": receipt_spec.world_index,
            "status": str(receipt_spec.status),
            "sub_goals": [goal.to_payload() for goal in receipt_spec.sub_goals],
            "evaluations": [ev.to_payload() for ev in receipt_spec.evaluations],
            "call": call_payload,
            "failure": (
                receipt_spec.failure.to_payload()
                if receipt_spec.failure is not None
                else None
            ),
        }
        if receipt_spec.reason is not None:
            body["reason"] = receipt_spec.reason
        body["digest"] = canonical_digest(body)
        self._post_json("results/", body)
        self._receipts_sent += 1
        self._completed_trials.add(trial_ref)
        self._active_trials.pop(trial_ref, None)
        self._receipt_counts[receipt_spec.status] += 1
        if receipt_spec.status in {ReceiptStatus.PASSED, ReceiptStatus.FAILED}:
            self._billable_trial_keys.append(target.scenario_key)
        return True

    def _send_usage_report(self) -> None:
        assert self._attempt is not None
        if not self._emit_usage_report or not self._billable_trial_keys:
            return
        is_voice = str(self._script.modality).lower() == "voice"
        action = "voice_call" if is_voice else "text_call"
        amount = 1.0 if is_voice else 1000.0
        occurred_at = _rfc3339(self._now)
        records = [
            {
                "id": str(
                    uuid.uuid5(self._attempt.id, f"fake-guest-usage:{scenario_key}")
                ),
                "action": action,
                "scenario_key": scenario_key,
                "amount": amount,
                "occurred_at": occurred_at,
                "funding": "platform",
                "outcome": "completed",
            }
            for scenario_key in dict.fromkeys(self._billable_trial_keys)
        ]
        self._post_json(
            "usage/",
            {
                "operation": "report",
                "schema_version": "futureagi.harness-usage.v1",
                "records": records,
            },
        )

    def _send_manifest(self, *, complete: bool) -> None:
        assert self._attempt is not None
        self._send_usage_report()
        if complete:
            present_kinds = {item.kind for item in self._uploaded_artifacts.values()}
            for required_kind in sorted(
                REQUIRED_COMPLETE_MANIFEST_KINDS - present_kinds, key=str
            ):
                summary = {
                    "script": self._script.name,
                    "kind": str(required_kind),
                    "job_id": str(self._job.id),
                }
                self._upload_artifact(
                    kind=required_kind,
                    raw_bytes=json.dumps(summary, sort_keys=True).encode("utf-8"),
                    content_type="application/json",
                )
        entries = [
            {
                "artifact_id": artifact.artifact_id,
                "kind": str(artifact.kind),
                "size": artifact.size,
                "scenario_key": artifact.scenario_key,
            }
            for artifact in self._uploaded_artifacts.values()
        ]
        manifest: dict[str, object] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "job_id": str(self._job.id),
            "attempt_id": str(self._attempt.id),
            "attempt_number": self._attempt.attempt_number,
            "entries": entries,
            "complete": complete,
        }
        manifest["digest"] = canonical_digest(manifest)
        self._post_json("artifacts/manifest/", manifest)
        self._manifest_sent = True

    def _apply_cleanup(
        self,
        *,
        outcome: CleanupOutcome,
        stop_confirmation: StopConfirmationOutcome,
    ) -> None:
        assert self._attempt is not None
        if outcome == CleanupOutcome.SKIP:
            return
        if outcome == CleanupOutcome.CLEANUP_FAILED:
            record_confirmation(self._job.id, Confirmation.CLEANUP_FAILED)
            return

        record_cleanup(
            self._attempt.id,
            provider_ref=self._attempt.provider_ref or f"fake-guest-{self._attempt.id}",
            verified_absent=True,
        )
        confirmation_map = {
            StopConfirmationOutcome.SANDBOX_ABSENT: Confirmation.SANDBOX_ABSENT,
            StopConfirmationOutcome.PROVIDER_CALL_ENDED: Confirmation.PROVIDER_CALL_ENDED,
            StopConfirmationOutcome.PROVIDER_CALL_OPEN: Confirmation.PROVIDER_CALL_OPEN,
            StopConfirmationOutcome.CLEANUP_FAILED: Confirmation.CLEANUP_FAILED,
        }
        chosen = confirmation_map.get(stop_confirmation)
        if chosen is not None:
            record_confirmation(self._job.id, chosen)

    def _projected_rerun_counts(self, step_index: int) -> dict[str, int]:
        counts = self._current_scenario_counts()
        status_keys = {
            ReceiptStatus.PASSED: "passed",
            ReceiptStatus.FAILED: "failed",
            ReceiptStatus.ERRORED: "errored",
            ReceiptStatus.SKIPPED: "skipped",
        }
        for trailing_step in self._script.steps[step_index + 1 :]:
            if (
                isinstance(trailing_step, ReceiptStep)
                and trailing_step.trial_ref in self._selected_trial_refs
                and trailing_step.trial_ref not in self._completed_trials
            ):
                counts[status_keys[trailing_step.receipt.status]] += 1
        return counts

    def _execute_step(self, step: Any, *, step_index: int) -> _StepOutcome:
        if isinstance(step, DelayStep):
            self._advance_delay(step.seconds)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            return _StepOutcome.CONTINUE

        if isinstance(step, EventStep):
            if (
                step.trial_ref is not None
                and step.trial_ref not in self._selected_trial_refs
            ):
                return _StepOutcome.CONTINUE
            if self._is_resumed_stop_script and step.event_type == EventType.TERMINAL:
                return _StepOutcome.CONTINUE
            self._advance_delay(step.delay_before_s)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            payload = dict(step.payload)
            if step.trial_ref is not None:
                payload["scenario_key"] = self._target(step.trial_ref).scenario_key
            if step.event_type == EventType.HEARTBEAT:
                if step.active_trials:
                    active_refs = [
                        ref
                        for ref in step.active_trials
                        if ref in self._selected_trial_refs
                    ]
                    if self._is_rerun and not active_refs:
                        return _StepOutcome.CONTINUE
                    payload["active"] = [
                        self._target(ref).scenario_key for ref in active_refs
                    ]
                if self._is_rerun and "queued" in payload:
                    payload["queued"] = max(
                        0,
                        len(self._selected_trial_refs)
                        - len(self._completed_trials)
                        - len(self._active_trials),
                    )
            if (
                step.event_type == EventType.TERMINAL
                and not self._in_post_cancel_phase
                and self._pre_terminal_delay_s > 0
            ):
                self._wait_wall_seconds(
                    self._pre_terminal_delay_s,
                    interrupt_on_cancel=True,
                    emit_heartbeats=True,
                )
                if self._cancel_requested():
                    return _StepOutcome.CANCELLED_EXTERNALLY
            if step.event_type == EventType.TERMINAL and self._is_rerun:
                payload["scenario_counts"] = self._projected_rerun_counts(step_index)
            self._emit_event(step.stage, step.event_type, payload)
            self._record_standalone_trial_event(step, step_index=step_index)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            return _StepOutcome.CONTINUE

        if isinstance(step, TrialStep):
            if step.trial_ref not in self._selected_trial_refs:
                return _StepOutcome.CONTINUE
            effective_step = step
            if self._is_resumed_stop_script and step.receipt is None:
                effective_step = replace(
                    step,
                    emit_grading=True,
                    upload_transcript=bool(step.turns),
                    receipt=ReceiptSpec(
                        status=ReceiptStatus.PASSED,
                        world_index=step.world_index,
                        scenario_attempt=step.scenario_attempt,
                        stop_reason="script_completed",
                        has_call=True,
                    ),
                )
            interrupted = self._execute_trial_step(effective_step)
            return (
                _StepOutcome.CANCELLED_EXTERNALLY
                if interrupted
                else _StepOutcome.CONTINUE
            )

        if isinstance(step, ArtifactStep):
            if (
                step.trial_ref is not None
                and step.trial_ref not in self._selected_trial_refs
            ):
                return _StepOutcome.CONTINUE
            self._advance_delay(step.delay_before_s)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            raw_bytes = (
                step.content.encode("utf-8")
                if isinstance(step.content, str)
                else json.dumps(step.content, ensure_ascii=False).encode("utf-8")
            )
            scenario_key = (
                self._target(step.trial_ref).scenario_key
                if step.trial_ref is not None
                else None
            )
            self._upload_artifact(
                kind=step.kind,
                raw_bytes=raw_bytes,
                content_type=step.content_type,
                scenario_key=scenario_key,
            )
            return _StepOutcome.CONTINUE

        if isinstance(step, ReceiptStep):
            if step.trial_ref not in self._selected_trial_refs:
                return _StepOutcome.CONTINUE
            if self._is_resumed_stop_script:
                return _StepOutcome.CONTINUE
            self._advance_delay(step.delay_before_s)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            active = self._active_trials.get(step.trial_ref)
            call_started_at = active.started_at if active is not None else self._now
            turns = step.turns or (
                tuple(active.emitted_turns) if active is not None else ()
            )
            sent = self._send_receipt(
                trial_ref=step.trial_ref,
                receipt_spec=step.receipt,
                call_started_at=call_started_at,
                turns=turns,
                upload_transcript=step.upload_transcript,
                upload_tool_trace=step.upload_tool_trace,
                upload_recording=False,
                check_cancel=not self._in_post_cancel_phase,
            )
            return _StepOutcome.CONTINUE if sent else _StepOutcome.CANCELLED_EXTERNALLY

        if isinstance(step, AwaitCancelStep):
            if self._is_rerun:
                return _StepOutcome.CONTINUE
            received = self._execute_await_cancel(step)
            return (
                _StepOutcome.CONTINUE
                if received
                else _StepOutcome.AWAIT_CANCEL_TIMED_OUT
            )

        if isinstance(step, ManifestStep):
            if self._is_resumed_stop_script:
                return _StepOutcome.CONTINUE
            self._advance_delay(step.delay_before_s)
            if not self._in_post_cancel_phase and self._cancel_requested():
                return _StepOutcome.CANCELLED_EXTERNALLY
            self._send_manifest(complete=step.complete)
            return _StepOutcome.CONTINUE

        if isinstance(step, CleanupStep):
            if self._is_resumed_stop_script:
                return _StepOutcome.CONTINUE
            self._advance_delay(step.delay_before_s)
            self._apply_cleanup(
                outcome=step.outcome,
                stop_confirmation=step.stop_confirmation,
            )
            return _StepOutcome.CONTINUE

        return _StepOutcome.CONTINUE

    def _execute_await_cancel(self, step: AwaitCancelStep) -> bool:
        self._advance_delay(step.delay_before_s)
        received = self._cancel_requested(check_db=True)

        if not received and self._on_await_cancel is not None:
            if self._cancel_event is None:
                self._cancel_event = threading.Event()
            self._on_await_cancel(self._job, self._cancel_event)
            received = self._cancel_requested(check_db=True)

        if not received and self._cancel_wait_timeout_s > 0:
            deadline = time.monotonic() + self._cancel_wait_timeout_s
            elapsed_since_heartbeat_s = 0.0
            while not received:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_slice = min(self._cancel_poll_interval_s, remaining)
                slice_started = time.monotonic()
                if self._cancel_event is not None and self._sleep_fn is time.sleep:
                    self._cancel_event.wait(timeout=wait_slice)
                else:
                    self._sleep_fn(wait_slice)
                actual_elapsed = (
                    max(wait_slice, time.monotonic() - slice_started)
                    if self._sleep_fn is time.sleep
                    else wait_slice
                )
                self._now = self._now + timedelta(seconds=actual_elapsed)
                if self._sleep_fn is time.sleep:
                    self._now = max(self._now, timezone.now())
                elapsed_since_heartbeat_s += actual_elapsed
                received = self._cancel_requested(check_db=True)
                if (
                    not received
                    and elapsed_since_heartbeat_s >= _HEALTHY_HEARTBEAT_INTERVAL_S
                ):
                    self._emit_healthy_heartbeat()
                    elapsed_since_heartbeat_s = 0.0

        if not received:
            self._cancel_received = False
            return False

        self._cancel_received = True
        self._in_post_cancel_phase = True
        self._job.refresh_from_db()
        if self._post_cancel_delay_s > 0:
            self._wait_wall_seconds(
                self._post_cancel_delay_s, interrupt_on_cancel=False
            )
        if self._job.cancel_requested_at is None:
            request_cancellation(self._job, str(step.reason))
        return True

    def _execute_trial_step(self, step: TrialStep) -> bool:
        if self._cancel_requested():
            return True
        self._advance_delay(step.delay_before_s)
        if self._cancel_requested():
            return True

        target = self._target(step.trial_ref)
        call_started_at = self._now
        active_state = _ActiveTrialState(
            step=step,
            started_at=call_started_at,
            emitted_turns=[],
        )
        self._active_trials[step.trial_ref] = active_state

        if step.emit_started:
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.SCENARIO_STARTED,
                {
                    "scenario_key": target.scenario_key,
                    "world_index": step.world_index,
                    "scenario_attempt": step.scenario_attempt,
                },
            )
        if step.provider_call_id is not None:
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.CALL_CONNECTED,
                {
                    "scenario_key": target.scenario_key,
                    "provider_call_id": step.provider_call_id,
                },
            )
        if step.listen_url is not None:
            expires_at = (
                _rfc3339(self._now + timedelta(seconds=step.listen_expires_in_s))
                if step.listen_expires_in_s is not None
                else None
            )
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.CALL_MONITOR,
                {
                    "scenario_key": target.scenario_key,
                    "provider": "vapi",
                    "listen_url": self._listen_url_override or step.listen_url,
                    "expires_at": expires_at,
                },
            )
        if step.emit_heartbeat:
            queued = (
                step.queued_after_start
                if step.queued_after_start is not None and not self._is_rerun
                else max(
                    0,
                    len(self._selected_trial_refs)
                    - len(self._completed_trials)
                    - len(self._active_trials),
                )
            )
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.HEARTBEAT,
                {
                    "active": [target.scenario_key],
                    "queued": queued,
                },
            )

        if self._cancel_requested():
            return True
        if self._trial_active_delay_s > 0 and (
            self._trial_active_delay_ref is None
            or step.trial_ref == self._trial_active_delay_ref
        ):
            self._wait_wall_seconds(
                self._trial_active_delay_s,
                interrupt_on_cancel=True,
                emit_heartbeats=True,
            )
            if self._cancel_requested():
                return True

        for turn_index, turn in enumerate(step.turns):
            if self._cancel_requested():
                return True
            self._advance_delay(turn.delay_s)
            if self._cancel_requested():
                return True
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.SCENARIO_TURN,
                {
                    "scenario_key": target.scenario_key,
                    "turn": turn_index,
                    "role": str(turn.role),
                    "participant": turn.participant,
                    "start_ms": turn.start_ms,
                    "end_ms": turn.end_ms,
                    "text": turn.text,
                    "truncated": turn.truncated,
                    "interrupted": turn.interrupted,
                    "tool_calls": [tc.to_payload() for tc in turn.tool_calls],
                    "handoff": turn.handoff.to_payload() if turn.handoff else None,
                },
            )
            active_state.emitted_turns.append(turn)
            if self._cancel_requested():
                return True

        if step.emit_grading:
            if self._cancel_requested():
                return True
            self._advance_delay(step.grading_delay_s)
            if self._cancel_requested():
                return True
            self._emit_event(
                HarnessStage.RUNNING,
                EventType.SCENARIO_GRADING,
                {"scenario_key": target.scenario_key},
            )
            if self._trial_grading_delay_s > 0 and (
                self._trial_grading_delay_ref is None
                or step.trial_ref == self._trial_grading_delay_ref
            ):
                self._wait_wall_seconds(
                    self._trial_grading_delay_s,
                    interrupt_on_cancel=True,
                    emit_heartbeats=True,
                )
                if self._cancel_requested():
                    return True

        if step.receipt is not None:
            sent = self._send_receipt(
                trial_ref=step.trial_ref,
                receipt_spec=step.receipt,
                call_started_at=call_started_at,
                turns=tuple(active_state.emitted_turns),
                upload_transcript=step.upload_transcript,
                upload_tool_trace=step.upload_tool_trace,
                upload_recording=step.upload_recording,
                check_cancel=True,
            )
            if not sent:
                return True

        return False

    def _record_standalone_trial_event(
        self, step: EventStep, *, step_index: int
    ) -> None:
        if step.trial_ref is None:
            return
        if step.event_type == EventType.SCENARIO_STARTED:
            if step.trial_ref not in self._active_trials:
                world_index_raw = step.payload.get("world_index", 0)
                attempt_raw = step.payload.get("scenario_attempt", 1)
                self._active_trials[step.trial_ref] = _ActiveTrialState(
                    step=TrialStep(
                        trial_ref=step.trial_ref,
                        world_index=int(world_index_raw)
                        if isinstance(world_index_raw, int)
                        else 0,
                        scenario_attempt=int(attempt_raw)
                        if isinstance(attempt_raw, int)
                        else 1,
                        delay_before_s=0.0,
                        provider_call_id=None,
                        listen_url=None,
                        listen_expires_in_s=None,
                        emit_started=False,
                        emit_heartbeat=False,
                        queued_after_start=None,
                        turns=(),
                        emit_grading=False,
                        grading_delay_s=0.0,
                        upload_transcript=False,
                        upload_tool_trace=False,
                        upload_recording=False,
                        receipt=None,
                    ),
                    started_at=self._now,
                    emitted_turns=[],
                )
            return
        if step.event_type == EventType.SCENARIO_TURN:
            active_state = self._active_trials.get(step.trial_ref)
            if active_state is None:
                active_state = _ActiveTrialState(
                    step=TrialStep(
                        trial_ref=step.trial_ref,
                        world_index=0,
                        scenario_attempt=1,
                        delay_before_s=0.0,
                        provider_call_id=None,
                        listen_url=None,
                        listen_expires_in_s=None,
                        emit_started=False,
                        emit_heartbeat=False,
                        queued_after_start=None,
                        turns=(),
                        emit_grading=False,
                        grading_delay_s=0.0,
                        upload_transcript=False,
                        upload_tool_trace=False,
                        upload_recording=False,
                        receipt=None,
                    ),
                    started_at=self._now,
                    emitted_turns=[],
                )
                self._active_trials[step.trial_ref] = active_state
            turn = parse_turn_payload(
                step.payload,
                field=f"steps[{step_index}].payload",
                default_start_ms=len(active_state.emitted_turns) * 2000,
            )
            active_state.emitted_turns.append(turn)

    def _build_resume_trial_step(self, trial_ref: int) -> TrialStep:
        is_voice = self._script.modality == Modality.VOICE
        turns = (
            TurnSpec(
                role=TurnRole.CALLER,
                participant="Caller" if is_voice else "Customer",
                start_ms=0,
                end_ms=200,
                text=f"Resumed scenario request for trial {trial_ref + 1}.",
                delay_s=0.05,
            ),
            TurnSpec(
                role=TurnRole.AGENT,
                participant="Support Agent" if is_voice else "Code Agent",
                start_ms=300,
                end_ms=900,
                text=f"Completed resumed scenario for trial {trial_ref + 1}.",
                delay_s=0.05,
            ),
        )
        return TrialStep(
            trial_ref=trial_ref,
            world_index=0,
            scenario_attempt=1,
            delay_before_s=0.0,
            provider_call_id=(
                f"fake-resume-call-{trial_ref + 1:03d}" if is_voice else None
            ),
            listen_url=None,
            listen_expires_in_s=None,
            emit_started=True,
            emit_heartbeat=False,
            queued_after_start=None,
            turns=turns,
            emit_grading=True,
            grading_delay_s=0.05,
            upload_transcript=True,
            upload_tool_trace=False,
            upload_recording=False,
            receipt=ReceiptSpec(
                status=ReceiptStatus.PASSED,
                world_index=0,
                scenario_attempt=1,
                stop_reason="script_completed",
                has_call=True,
            ),
        )

    def _complete_resumed_stop_script(self) -> None:
        for trial_ref in sorted(self._selected_trial_refs):
            if trial_ref in self._completed_trials:
                continue
            if self._cancel_requested():
                self._handle_external_cancel()
                return
            interrupted = self._execute_trial_step(
                self._build_resume_trial_step(trial_ref)
            )
            if interrupted:
                self._handle_external_cancel()
                return

        if not self._terminal_sent:
            self._emit_event(
                HarnessStage.COMPLETED,
                EventType.TERMINAL,
                {
                    "stage": str(HarnessStage.COMPLETED),
                    "reason": None,
                    "failure": None,
                    "scenario_counts": self._current_scenario_counts(),
                },
            )
        if not self._manifest_sent:
            self._send_manifest(complete=True)
        self._apply_cleanup(
            outcome=CleanupOutcome.VERIFIED_ABSENT,
            stop_confirmation=StopConfirmationOutcome.NONE,
        )

    def _handle_external_cancel(self) -> None:
        self._stopped_externally = True
        self._cancel_received = True
        self._in_post_cancel_phase = True
        self._job.refresh_from_db()
        if self._job.cancel_requested_at is None:
            request_cancellation(self._job, str(CancelReason.USER_CANCELED))
        if self._post_cancel_delay_s > 0:
            self._wait_wall_seconds(
                self._post_cancel_delay_s, interrupt_on_cancel=False
            )

        for trial_ref, active_state in list(self._active_trials.items()):
            emitted_turns = tuple(active_state.emitted_turns)
            self._send_receipt(
                trial_ref=trial_ref,
                receipt_spec=ReceiptSpec(
                    status=ReceiptStatus.ERRORED,
                    world_index=active_state.step.world_index,
                    scenario_attempt=active_state.step.scenario_attempt,
                    stop_reason=str(CancelReason.USER_CANCELED),
                    failure=FailureSpec(
                        domain=FailureDomain.PLATFORM_SYNC,
                        stage=HarnessStage.RUNNING,
                        code=str(CancelReason.USER_CANCELED),
                        message="Run stopped by user",
                    ),
                    has_call=True,
                ),
                call_started_at=active_state.started_at,
                turns=emitted_turns,
                upload_transcript=bool(emitted_turns),
                upload_tool_trace=any(turn.tool_calls for turn in emitted_turns),
                upload_recording=False,
            )

        unstarted = [
            idx
            for idx in sorted(self._selected_trial_refs)
            if idx not in self._completed_trials
        ]
        if not self._terminal_sent:
            self._emit_event(
                HarnessStage.CANCELED,
                EventType.TERMINAL,
                {
                    "stage": str(HarnessStage.CANCELED),
                    "reason": str(CancelReason.USER_CANCELED),
                    "failure": None,
                    "scenario_counts": {
                        "passed": self._receipt_counts[ReceiptStatus.PASSED],
                        "failed": self._receipt_counts[ReceiptStatus.FAILED],
                        "errored": self._receipt_counts[ReceiptStatus.ERRORED],
                        "skipped": self._receipt_counts[ReceiptStatus.SKIPPED]
                        + len(unstarted),
                    },
                },
            )

        for trial_ref in unstarted:
            self._send_receipt(
                trial_ref=trial_ref,
                receipt_spec=ReceiptSpec(
                    status=ReceiptStatus.SKIPPED,
                    world_index=None,
                    scenario_attempt=1,
                    has_call=False,
                ),
                call_started_at=self._now,
                turns=(),
                upload_transcript=False,
                upload_tool_trace=False,
                upload_recording=False,
            )

        if not self._manifest_sent:
            self._send_manifest(complete=False)
        cleanup_outcome, stop_confirmation = self._configured_stop_cleanup()
        self._apply_cleanup(
            outcome=cleanup_outcome,
            stop_confirmation=stop_confirmation,
        )


def replay_fake_guest(
    job: HostedHarnessJob | str | uuid.UUID,
    script: FakeGuestScript | str | Path,
    *,
    base_url: str | None = None,
    transport: GuestTransport | None = None,
    capability: AttemptCapability | None = None,
    endpoint_base_url: str = "https://platform.example",
    speed: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    start_time: datetime | None = None,
    cancel_event: threading.Event | None = None,
    poll_db_cancel: bool = False,
    on_await_cancel: Callable[[HostedHarnessJob, threading.Event], None] | None = None,
    cancel_wait_timeout_s: float = 0.0,
    cancel_poll_interval_s: float = 0.2,
    resume_launched: bool = True,
    auto_provision_if_empty: bool = False,
    pre_terminal_delay_s: float = 0.0,
    post_cancel_delay_s: float = 0.0,
    listen_url_override: str | None = None,
    trial_active_delay_s: float = 0.0,
    trial_active_delay_ref: int | None = None,
    trial_grading_delay_s: float = 0.0,
    trial_grading_delay_ref: int | None = None,
    emit_usage_report: bool = False,
) -> ReplayReport:
    job_obj = (
        job
        if isinstance(job, HostedHarnessJob)
        else HostedHarnessJob.no_workspace_objects.get(id=job)
    )
    script_obj = script if isinstance(script, FakeGuestScript) else load_script(script)
    resolved_transport: GuestTransport
    if transport is not None:
        resolved_transport = transport
    elif base_url:
        resolved_transport = HttpTransport(base_url)
    else:
        resolved_transport = DjangoClientTransport()
    resolved_endpoint_base = base_url or endpoint_base_url
    return FakeGuestReplayer(
        job_obj,
        script_obj,
        transport=resolved_transport,
        capability=capability,
        endpoint_base_url=resolved_endpoint_base,
        speed=speed,
        sleep_fn=sleep_fn,
        start_time=start_time,
        cancel_event=cancel_event,
        poll_db_cancel=poll_db_cancel,
        on_await_cancel=on_await_cancel,
        cancel_wait_timeout_s=cancel_wait_timeout_s,
        cancel_poll_interval_s=cancel_poll_interval_s,
        resume_launched=resume_launched,
        auto_provision_if_empty=auto_provision_if_empty,
        pre_terminal_delay_s=pre_terminal_delay_s,
        post_cancel_delay_s=post_cancel_delay_s,
        listen_url_override=listen_url_override,
        trial_active_delay_s=trial_active_delay_s,
        trial_active_delay_ref=trial_active_delay_ref,
        trial_grading_delay_s=trial_grading_delay_s,
        trial_grading_delay_ref=trial_grading_delay_ref,
        emit_usage_report=emit_usage_report,
    ).run()
