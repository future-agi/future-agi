from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

import yaml

from simulate.testing.fake_guest.constants import (
    MAX_PARTICIPANT_CHARS,
    MAX_TOOL_PREVIEW_CHARS,
    MAX_TURN_TEXT_CHARS,
    TERMINAL_STAGES,
    AgentConnector,
    ArtifactKind,
    CancelReason,
    CleanupOutcome,
    EvaluationKind,
    EventType,
    ExpectedCancelStatus,
    ExpectedJobState,
    FailureDomain,
    HarnessStage,
    LogLevel,
    Modality,
    ReceiptStatus,
    SourceKind,
    StepAction,
    StopConfirmationOutcome,
    SubGoalVerdict,
    TargetProvider,
    ToolCallStatus,
    TurnRole,
)

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"


class ScriptValidationError(ValueError):
    """Raised when a fake-guest YAML script violates the schema or wire contract."""


@dataclass(frozen=True)
class ToolCallSpec:
    id: str
    name: str
    status: ToolCallStatus
    latency_ms: int | None
    args_preview: str
    result_preview: str

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "status": str(self.status),
            "latency_ms": self.latency_ms,
            "args_preview": self.args_preview,
            "result_preview": self.result_preview,
        }


@dataclass(frozen=True)
class HandoffSpec:
    from_participant: str
    to_participant: str

    def to_payload(self) -> dict[str, str]:
        return {"from": self.from_participant, "to": self.to_participant}


@dataclass(frozen=True)
class TurnSpec:
    role: TurnRole
    participant: str
    start_ms: int
    end_ms: int | None
    text: str
    truncated: bool = False
    interrupted: bool = False
    tool_calls: tuple[ToolCallSpec, ...] = ()
    handoff: HandoffSpec | None = None
    delay_s: float = 0.0


@dataclass(frozen=True)
class SubGoalSpec:
    name: str
    held: bool | None
    judged: bool
    verdict: SubGoalVerdict | None = None
    reason: str | None = None
    evidence: tuple[str, ...] = ()
    subject: str | None = None

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "held": self.held,
            "reason": self.reason,
            "judged": self.judged,
        }
        if self.verdict is not None:
            payload["verdict"] = str(self.verdict)
        if self.evidence:
            payload["evidence"] = list(self.evidence)
        if self.subject is not None:
            payload["subject"] = self.subject
        return payload


@dataclass(frozen=True)
class EvaluationSpec:
    name: str
    kind: EvaluationKind
    score: float | None = None
    passed: bool | None = None
    reason: str | None = None
    grading_error: bool = False

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "kind": str(self.kind),
            "reason": self.reason,
        }
        if self.kind == EvaluationKind.METRIC:
            payload["score"] = self.score
        else:
            payload["passed"] = self.passed
        if self.grading_error:
            payload["grading_error"] = True
        return payload


@dataclass(frozen=True)
class FailureSpec:
    domain: FailureDomain
    stage: HarnessStage
    code: str
    message: str

    def to_payload(self) -> dict[str, str]:
        return {
            "domain": str(self.domain),
            "stage": str(self.stage),
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class TargetMetricsSpec:
    provider: TargetProvider
    provider_call_id: str | None = None
    provider_end_reason: str | None = None
    cost_cents: int | None = None
    usage: dict[str, int] | None = None
    latency: dict[str, object] | None = None

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"provider": str(self.provider)}
        if self.usage is not None:
            payload["usage"] = dict(self.usage)
        if self.cost_cents is not None:
            payload["cost_cents"] = self.cost_cents
        if self.latency is not None:
            payload["latency"] = dict(self.latency)
        if self.provider_call_id is not None:
            payload["provider_call_id"] = self.provider_call_id
        if self.provider_end_reason is not None:
            payload["provider_end_reason"] = self.provider_end_reason
        return payload


@dataclass(frozen=True)
class ReceiptSpec:
    status: ReceiptStatus
    world_index: int | None = 0
    scenario_attempt: int = 1
    stop_reason: str | None = None
    script_completed: bool | None = None
    duration_ms: int | None = None
    sub_goals: tuple[SubGoalSpec, ...] = ()
    evaluations: tuple[EvaluationSpec, ...] = ()
    failure: FailureSpec | None = None
    target_metrics: TargetMetricsSpec | None = None
    reason: str | None = None
    has_call: bool = True


@dataclass(frozen=True)
class DelayStep:
    seconds: float


@dataclass(frozen=True)
class EventStep:
    stage: HarnessStage
    event_type: EventType
    payload: dict[str, object]
    delay_before_s: float = 0.0
    trial_ref: int | None = None
    active_trials: tuple[int, ...] = ()


@dataclass(frozen=True)
class TrialStep:
    trial_ref: int
    world_index: int = 0
    scenario_attempt: int = 1
    delay_before_s: float = 0.0
    emit_started: bool = True
    provider_call_id: str | None = None
    listen_url: str | None = None
    listen_expires_in_s: int | None = 3600
    emit_heartbeat: bool = False
    queued_after_start: int | None = None
    turns: tuple[TurnSpec, ...] = ()
    emit_grading: bool = False
    grading_delay_s: float = 0.0
    upload_transcript: bool = True
    upload_tool_trace: bool = False
    upload_recording: bool = False
    receipt: ReceiptSpec | None = None


@dataclass(frozen=True)
class ArtifactStep:
    kind: ArtifactKind
    content: str | dict[str, object] | list[object]
    content_type: str = "application/json"
    trial_ref: int | None = None
    delay_before_s: float = 0.0


@dataclass(frozen=True)
class ReceiptStep:
    trial_ref: int
    receipt: ReceiptSpec
    upload_transcript: bool = False
    upload_tool_trace: bool = False
    turns: tuple[TurnSpec, ...] = ()
    delay_before_s: float = 0.0


@dataclass(frozen=True)
class RequestCancelStep:
    reason: CancelReason = CancelReason.USER_CANCELED
    delay_before_s: float = 0.0


@dataclass(frozen=True)
class ManifestStep:
    complete: bool = True
    delay_before_s: float = 0.0


@dataclass(frozen=True)
class CleanupStep:
    outcome: CleanupOutcome = CleanupOutcome.VERIFIED_ABSENT
    stop_confirmation: StopConfirmationOutcome = StopConfirmationOutcome.NONE
    delay_before_s: float = 0.0


ScriptStep = (
    DelayStep
    | EventStep
    | TrialStep
    | ArtifactStep
    | ReceiptStep
    | RequestCancelStep
    | ManifestStep
    | CleanupStep
)


@dataclass(frozen=True)
class ExpectedCounts:
    total: int
    passed: int
    failed: int
    errored: int
    skipped: int


@dataclass(frozen=True)
class FakeGuestScript:
    name: str
    description: str
    modality: Modality
    source_kind: SourceKind
    agent_connector: AgentConnector
    scenario_count: int
    expected_job_state: ExpectedJobState
    expected_cancel_status: ExpectedCancelStatus | None
    expected_counts: ExpectedCounts
    steps: tuple[ScriptStep, ...]
    multi_agent: bool = False
    provider_name: TargetProvider | None = None
    source_path: Path | None = None


_EnumT = TypeVar("_EnumT", bound=StrEnum)


def _enum_value(enum_cls: type[_EnumT], raw: Any, *, field: str) -> _EnumT:
    try:
        return enum_cls(raw)
    except ValueError as exc:
        valid = ", ".join(str(member) for member in enum_cls)
        raise ScriptValidationError(
            f"{field}: invalid value {raw!r}; expected one of [{valid}]"
        ) from exc


def _require_mapping(raw: Any, *, field: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise ScriptValidationError(
            f"{field}: expected mapping, got {type(raw).__name__}"
        )
    return raw


def _require_nonempty_str(
    raw: Any, *, field: str, max_length: int | None = None
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ScriptValidationError(f"{field}: expected non-empty string")
    if max_length is not None and len(raw) > max_length:
        raise ScriptValidationError(
            f"{field}: length {len(raw)} exceeds maximum {max_length}"
        )
    return raw


def _require_int(
    raw: Any, *, field: str, minimum: int | None = None, maximum: int | None = None
) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ScriptValidationError(f"{field}: expected integer, got {raw!r}")
    value = int(raw)
    if minimum is not None and value < minimum:
        raise ScriptValidationError(f"{field}: {value} is below minimum {minimum}")
    if maximum is not None and value > maximum:
        raise ScriptValidationError(f"{field}: {value} exceeds maximum {maximum}")
    return value


def _require_non_negative_float(raw: Any, *, field: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ScriptValidationError(f"{field}: expected number, got {raw!r}")
    value = float(raw)
    if value < 0:
        raise ScriptValidationError(f"{field}: must be non-negative, got {value}")
    return value


def _parse_tool_call(raw: Any, *, field: str) -> ToolCallSpec:
    data = _require_mapping(raw, field=field)
    latency = data.get("latency_ms")
    latency_ms = (
        None
        if latency is None
        else _require_int(latency, field=f"{field}.latency_ms", minimum=0)
    )
    args_preview = str(data.get("args_preview") or "")
    result_preview = str(data.get("result_preview") or "")
    if len(args_preview) > MAX_TOOL_PREVIEW_CHARS:
        raise ScriptValidationError(
            f"{field}.args_preview: exceeds {MAX_TOOL_PREVIEW_CHARS} chars"
        )
    if len(result_preview) > MAX_TOOL_PREVIEW_CHARS:
        raise ScriptValidationError(
            f"{field}.result_preview: exceeds {MAX_TOOL_PREVIEW_CHARS} chars"
        )
    return ToolCallSpec(
        id=_require_nonempty_str(data.get("id"), field=f"{field}.id", max_length=128),
        name=_require_nonempty_str(
            data.get("name"), field=f"{field}.name", max_length=128
        ),
        status=_enum_value(ToolCallStatus, data.get("status"), field=f"{field}.status"),
        latency_ms=latency_ms,
        args_preview=args_preview,
        result_preview=result_preview,
    )


def _parse_handoff(raw: Any, *, field: str) -> HandoffSpec | None:
    if raw is None:
        return None
    data = _require_mapping(raw, field=field)
    return HandoffSpec(
        from_participant=_require_nonempty_str(
            data.get("from"), field=f"{field}.from", max_length=MAX_PARTICIPANT_CHARS
        ),
        to_participant=_require_nonempty_str(
            data.get("to"), field=f"{field}.to", max_length=MAX_PARTICIPANT_CHARS
        ),
    )


def _parse_turns(raw: Any, *, field: str) -> tuple[TurnSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScriptValidationError(f"{field}: expected list")
    parsed: list[TurnSpec] = []
    for index, item in enumerate(raw):
        item_field = f"{field}[{index}]"
        data = _require_mapping(item, field=item_field)
        end_raw = data.get("end_ms")
        end_ms = (
            None
            if end_raw is None
            else _require_int(end_raw, field=f"{item_field}.end_ms", minimum=0)
        )
        text = data.get("text")
        if not isinstance(text, str):
            raise ScriptValidationError(f"{item_field}.text: expected string")
        if len(text) > MAX_TURN_TEXT_CHARS:
            raise ScriptValidationError(
                f"{item_field}.text: exceeds {MAX_TURN_TEXT_CHARS} chars"
            )
        tool_calls_raw = data.get("tool_calls") or []
        if not isinstance(tool_calls_raw, list):
            raise ScriptValidationError(f"{item_field}.tool_calls: expected list")
        tool_calls = tuple(
            _parse_tool_call(tc, field=f"{item_field}.tool_calls[{tc_idx}]")
            for tc_idx, tc in enumerate(tool_calls_raw)
        )
        parsed.append(
            TurnSpec(
                role=_enum_value(
                    TurnRole, data.get("role"), field=f"{item_field}.role"
                ),
                participant=_require_nonempty_str(
                    data.get("participant"),
                    field=f"{item_field}.participant",
                    max_length=MAX_PARTICIPANT_CHARS,
                ),
                start_ms=_require_int(
                    data.get("start_ms", index * 2000),
                    field=f"{item_field}.start_ms",
                    minimum=0,
                ),
                end_ms=end_ms,
                text=text,
                truncated=bool(data.get("truncated", False)),
                interrupted=bool(data.get("interrupted", False)),
                tool_calls=tool_calls,
                handoff=_parse_handoff(
                    data.get("handoff"), field=f"{item_field}.handoff"
                ),
                delay_s=_require_non_negative_float(
                    data.get("delay_s", 0.0), field=f"{item_field}.delay_s"
                ),
            )
        )
    return tuple(parsed)


def _parse_sub_goals(raw: Any, *, field: str) -> tuple[SubGoalSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScriptValidationError(f"{field}: expected list")
    goals: list[SubGoalSpec] = []
    for index, item in enumerate(raw):
        item_field = f"{field}[{index}]"
        data = _require_mapping(item, field=item_field)
        held = data.get("held")
        if held is not None and not isinstance(held, bool):
            raise ScriptValidationError(f"{item_field}.held: expected bool or null")
        verdict_raw = data.get("verdict")
        verdict = (
            None
            if verdict_raw is None
            else _enum_value(SubGoalVerdict, verdict_raw, field=f"{item_field}.verdict")
        )
        evidence_raw = data.get("evidence") or []
        if not isinstance(evidence_raw, list) or not all(
            isinstance(entry, str) for entry in evidence_raw
        ):
            raise ScriptValidationError(
                f"{item_field}.evidence: expected list of strings"
            )
        subject = data.get("subject")
        if subject is not None:
            subject = _require_nonempty_str(
                subject, field=f"{item_field}.subject", max_length=255
            )
        goals.append(
            SubGoalSpec(
                name=_require_nonempty_str(
                    data.get("name"), field=f"{item_field}.name", max_length=255
                ),
                held=held,
                judged=bool(data.get("judged", False)),
                verdict=verdict,
                reason=None if data.get("reason") is None else str(data.get("reason")),
                evidence=tuple(evidence_raw),
                subject=subject,
            )
        )
    return tuple(goals)


def _parse_evaluations(raw: Any, *, field: str) -> tuple[EvaluationSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScriptValidationError(f"{field}: expected list")
    evals: list[EvaluationSpec] = []
    for index, item in enumerate(raw):
        item_field = f"{field}[{index}]"
        data = _require_mapping(item, field=item_field)
        kind = _enum_value(EvaluationKind, data.get("kind"), field=f"{item_field}.kind")
        score: float | None = None
        passed: bool | None = None
        if kind == EvaluationKind.METRIC:
            score_raw = data.get("score")
            if isinstance(score_raw, bool) or not isinstance(score_raw, (int, float)):
                raise ScriptValidationError(
                    f"{item_field}.score: expected float 0.0..1.0"
                )
            score = float(score_raw)
            if not 0.0 <= score <= 1.0:
                raise ScriptValidationError(
                    f"{item_field}.score: {score} outside 0.0..1.0"
                )
        else:
            passed_raw = data.get("passed")
            if not isinstance(passed_raw, bool):
                raise ScriptValidationError(f"{item_field}.passed: expected boolean")
            passed = passed_raw
        evals.append(
            EvaluationSpec(
                name=_require_nonempty_str(
                    data.get("name"), field=f"{item_field}.name", max_length=255
                ),
                kind=kind,
                score=score,
                passed=passed,
                reason=None if data.get("reason") is None else str(data.get("reason")),
                grading_error=bool(data.get("grading_error", False)),
            )
        )
    return tuple(evals)


def _parse_failure(raw: Any, *, field: str) -> FailureSpec | None:
    if raw is None:
        return None
    data = _require_mapping(raw, field=field)
    return FailureSpec(
        domain=_enum_value(FailureDomain, data.get("domain"), field=f"{field}.domain"),
        stage=_enum_value(HarnessStage, data.get("stage"), field=f"{field}.stage"),
        code=_require_nonempty_str(
            data.get("code"), field=f"{field}.code", max_length=128
        ),
        message=_require_nonempty_str(
            data.get("message"), field=f"{field}.message", max_length=2000
        ),
    )


def _parse_target_metrics(raw: Any, *, field: str) -> TargetMetricsSpec | None:
    if raw is None:
        return None
    data = _require_mapping(raw, field=field)
    provider = _enum_value(
        TargetProvider, data.get("provider"), field=f"{field}.provider"
    )
    cost_raw = data.get("cost_cents")
    cost_cents = (
        None
        if cost_raw is None
        else _require_int(cost_raw, field=f"{field}.cost_cents", minimum=0)
    )
    usage_raw = data.get("usage")
    usage = None
    if usage_raw is not None:
        usage_map = _require_mapping(usage_raw, field=f"{field}.usage")
        usage = {
            str(k): _require_int(v, field=f"{field}.usage.{k}", minimum=0)
            for k, v in usage_map.items()
        }
    latency_raw = data.get("latency")
    latency = (
        dict(_require_mapping(latency_raw, field=f"{field}.latency"))
        if latency_raw is not None
        else None
    )
    return TargetMetricsSpec(
        provider=provider,
        provider_call_id=(
            None
            if data.get("provider_call_id") is None
            else _require_nonempty_str(
                data.get("provider_call_id"),
                field=f"{field}.provider_call_id",
                max_length=255,
            )
        ),
        provider_end_reason=(
            None
            if data.get("provider_end_reason") is None
            else _require_nonempty_str(
                data.get("provider_end_reason"),
                field=f"{field}.provider_end_reason",
                max_length=255,
            )
        ),
        cost_cents=cost_cents,
        usage=usage,
        latency=latency,
    )


def _parse_receipt(raw: Any, *, field: str) -> ReceiptSpec:
    data = _require_mapping(raw, field=field)
    status = _enum_value(ReceiptStatus, data.get("status"), field=f"{field}.status")
    failure = _parse_failure(data.get("failure"), field=f"{field}.failure")
    sub_goals = _parse_sub_goals(data.get("sub_goals"), field=f"{field}.sub_goals")
    evaluations = _parse_evaluations(
        data.get("evaluations"), field=f"{field}.evaluations"
    )
    target_metrics = _parse_target_metrics(
        data.get("target_metrics"), field=f"{field}.target_metrics"
    )
    scenario_attempt = _require_int(
        data.get("scenario_attempt", 1),
        field=f"{field}.scenario_attempt",
        minimum=1,
        maximum=2,
    )

    if status == ReceiptStatus.SKIPPED:
        world_index = None
        has_call = False
        if failure is not None or sub_goals or evaluations:
            raise ScriptValidationError(
                f"{field}: skipped receipt must not include failure, sub_goals, or evaluations"
            )
        if scenario_attempt != 1:
            raise ScriptValidationError(
                f"{field}: skipped receipt must use scenario_attempt=1"
            )
    else:
        world_index = _require_int(
            data.get("world_index", 0),
            field=f"{field}.world_index",
            minimum=0,
            maximum=7,
        )
        if status == ReceiptStatus.ERRORED and failure is None:
            raise ScriptValidationError(f"{field}: errored receipt requires failure")
        if (
            status in {ReceiptStatus.PASSED, ReceiptStatus.FAILED}
            and failure is not None
        ):
            raise ScriptValidationError(
                f"{field}: passed/failed receipt must not include failure"
            )
        default_has_call = status in {ReceiptStatus.PASSED, ReceiptStatus.FAILED}
        has_call = bool(data.get("has_call", default_has_call))

    duration_raw = data.get("duration_ms")
    duration_ms = (
        None
        if duration_raw is None
        else _require_int(duration_raw, field=f"{field}.duration_ms", minimum=0)
    )
    stop_reason = data.get("stop_reason")
    if stop_reason is not None:
        stop_reason = _require_nonempty_str(
            stop_reason, field=f"{field}.stop_reason", max_length=128
        )
    reason = data.get("reason")
    if reason is not None:
        reason = _require_nonempty_str(reason, field=f"{field}.reason", max_length=500)
    script_completed = data.get("script_completed")
    if script_completed is not None and not isinstance(script_completed, bool):
        raise ScriptValidationError(f"{field}.script_completed: expected bool")

    return ReceiptSpec(
        status=status,
        world_index=world_index,
        scenario_attempt=scenario_attempt,
        stop_reason=stop_reason,
        script_completed=script_completed,
        duration_ms=duration_ms,
        sub_goals=sub_goals,
        evaluations=evaluations,
        failure=failure,
        target_metrics=target_metrics,
        reason=reason,
        has_call=has_call,
    )


def _validate_event_payload(
    event_type: EventType,
    stage: HarnessStage,
    payload: Mapping[str, Any],
    *,
    trial_ref: int | None,
    active_trials: tuple[int, ...],
    field: str,
) -> None:
    if event_type == EventType.STAGE_CHANGED:
        if set(payload) != {"from", "to"} or payload.get("to") != str(stage):
            raise ScriptValidationError(
                f"{field}: stage_changed payload requires from/to and to == stage"
            )
    elif event_type == EventType.TERMINAL:
        terminal_stage = payload.get("stage")
        if terminal_stage != str(stage) or stage not in TERMINAL_STAGES:
            raise ScriptValidationError(
                f"{field}: terminal event stage must match payload.stage in terminal stages"
            )
        if payload.get("reason") not in {
            None,
            str(CancelReason.USER_CANCELED),
            str(CancelReason.TTL_EXCEEDED),
        }:
            raise ScriptValidationError(f"{field}: invalid terminal reason")
        counts = payload.get("scenario_counts")
        if not isinstance(counts, Mapping) or set(counts) != {
            "passed",
            "failed",
            "errored",
            "skipped",
        }:
            raise ScriptValidationError(
                f"{field}: terminal payload requires scenario_counts(passed/failed/errored/skipped)"
            )
        if payload.get("failure") is not None:
            _parse_failure(payload.get("failure"), field=f"{field}.payload.failure")
    elif event_type == EventType.HEARTBEAT:
        queued = _require_int(
            payload.get("queued", 0), field=f"{field}.payload.queued", minimum=0
        )
        active = payload.get("active", [])
        if not isinstance(active, list) and not active_trials:
            raise ScriptValidationError(f"{field}.payload.active: expected list")
        _ = queued
    elif event_type == EventType.PROVIDER_PAUSED:
        _require_nonempty_str(
            payload.get("provider"), field=f"{field}.payload.provider"
        )
        _require_int(
            payload.get("status_code"),
            field=f"{field}.payload.status_code",
            minimum=400,
            maximum=599,
        )
        _require_non_negative_float(
            payload.get("retry_after_s"), field=f"{field}.payload.retry_after_s"
        )
        _require_int(payload.get("queued"), field=f"{field}.payload.queued", minimum=0)
    elif event_type == EventType.PROVIDER_RESUMED:
        _require_nonempty_str(
            payload.get("provider"), field=f"{field}.payload.provider"
        )
    elif event_type == EventType.CALL_MONITOR:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: call_monitor requires trial_ref or scenario_key"
            )
        if payload.get("provider") != str(TargetProvider.VAPI):
            raise ScriptValidationError(
                f"{field}: call_monitor provider must be 'vapi'"
            )
        _require_nonempty_str(
            payload.get("listen_url"), field=f"{field}.payload.listen_url"
        )
    elif event_type == EventType.SCENARIO_GRADING:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: scenario_grading requires trial_ref or scenario_key"
            )
    elif event_type == EventType.SCENARIO_STARTED:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: scenario_started requires trial_ref or scenario_key"
            )
    elif event_type == EventType.CALL_CONNECTED:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: call_connected requires trial_ref or scenario_key"
            )
        _require_nonempty_str(
            payload.get("provider_call_id"),
            field=f"{field}.payload.provider_call_id",
            max_length=255,
        )
    elif event_type == EventType.SCENARIO_RETRIED:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: scenario_retried requires trial_ref or scenario_key"
            )
        _require_int(
            payload.get("from_world", 0),
            field=f"{field}.payload.from_world",
            minimum=0,
            maximum=7,
        )
        _require_int(
            payload.get("to_world", 1),
            field=f"{field}.payload.to_world",
            minimum=0,
            maximum=7,
        )
    elif event_type == EventType.WORLD_UNHEALTHY:
        _require_int(
            payload.get("world_index", 0),
            field=f"{field}.payload.world_index",
            minimum=0,
            maximum=7,
        )
        _require_nonempty_str(
            payload.get("cause"), field=f"{field}.payload.cause", max_length=200
        )
    elif event_type == EventType.LOG:
        _enum_value(LogLevel, payload.get("level"), field=f"{field}.payload.level")
        if not isinstance(payload.get("message"), str):
            raise ScriptValidationError(f"{field}.payload.message: expected string")
    elif event_type == EventType.SCENARIO_TURN:
        if trial_ref is None and not payload.get("scenario_key"):
            raise ScriptValidationError(
                f"{field}: scenario_turn requires trial_ref or scenario_key"
            )
        _require_int(payload.get("turn", 0), field=f"{field}.payload.turn", minimum=0)
        _enum_value(TurnRole, payload.get("role"), field=f"{field}.payload.role")
        _require_nonempty_str(
            payload.get("participant"),
            field=f"{field}.payload.participant",
            max_length=MAX_PARTICIPANT_CHARS,
        )
        _require_int(
            payload.get("start_ms", 0), field=f"{field}.payload.start_ms", minimum=0
        )
        if not isinstance(payload.get("text"), str):
            raise ScriptValidationError(f"{field}.payload.text: expected string")


def _expand_trial_group(
    data: Mapping[str, Any], *, field: str, scenario_count: int
) -> list[TrialStep]:
    start_index = _require_int(
        data.get("start_index", 0), field=f"{field}.start_index", minimum=0
    )
    count = _require_int(data.get("count"), field=f"{field}.count", minimum=1)
    if start_index + count > scenario_count:
        raise ScriptValidationError(
            f"{field}: trial_group range [{start_index}, {start_index + count}) "
            f"exceeds scenario_count={scenario_count}"
        )
    world_slots = _require_int(
        data.get("world_slots", 4), field=f"{field}.world_slots", minimum=1, maximum=8
    )
    fail_indices_raw = data.get("fail_indices") or []
    if not isinstance(fail_indices_raw, list):
        raise ScriptValidationError(f"{field}.fail_indices: expected list of ints")
    fail_indices = {
        _require_int(idx, field=f"{field}.fail_indices[{i}]", minimum=0)
        for i, idx in enumerate(fail_indices_raw)
    }
    turns = _parse_turns(data.get("turns"), field=f"{field}.turns")
    passed_receipt = _parse_receipt(
        data.get("passed_receipt"), field=f"{field}.passed_receipt"
    )
    failed_receipt_raw = data.get("failed_receipt")
    failed_receipt = (
        _parse_receipt(failed_receipt_raw, field=f"{field}.failed_receipt")
        if failed_receipt_raw is not None
        else passed_receipt
    )
    provider_call_id_prefix = data.get("provider_call_id_prefix")
    listen_url_prefix = data.get("listen_url_prefix")
    heartbeat_every = _require_int(
        data.get("heartbeat_every", 0), field=f"{field}.heartbeat_every", minimum=0
    )
    emit_grading = bool(data.get("emit_grading", True))
    grading_delay_s = _require_non_negative_float(
        data.get("grading_delay_s", 0.05), field=f"{field}.grading_delay_s"
    )
    delay_before_s = _require_non_negative_float(
        data.get("delay_before_s", 0.05), field=f"{field}.delay_before_s"
    )
    upload_transcript = bool(data.get("upload_transcript", True))
    upload_tool_trace = bool(data.get("upload_tool_trace", False))
    upload_recording = bool(data.get("upload_recording", False))

    expanded: list[TrialStep] = []
    for offset in range(count):
        trial_ref = start_index + offset
        world_index = offset % world_slots
        call_id = (
            f"{provider_call_id_prefix}{trial_ref + 1:04d}"
            if provider_call_id_prefix
            else None
        )
        listen_url = (
            f"{listen_url_prefix}{call_id}" if listen_url_prefix and call_id else None
        )
        template_receipt = (
            failed_receipt if trial_ref in fail_indices else passed_receipt
        )
        target_metrics = template_receipt.target_metrics
        if target_metrics is not None and call_id is not None:
            target_metrics = TargetMetricsSpec(
                provider=target_metrics.provider,
                provider_call_id=call_id,
                provider_end_reason=target_metrics.provider_end_reason,
                cost_cents=target_metrics.cost_cents,
                usage=target_metrics.usage,
                latency=target_metrics.latency,
            )
        trial_receipt = ReceiptSpec(
            status=template_receipt.status,
            world_index=world_index,
            scenario_attempt=template_receipt.scenario_attempt,
            stop_reason=template_receipt.stop_reason,
            script_completed=template_receipt.script_completed,
            duration_ms=template_receipt.duration_ms,
            sub_goals=template_receipt.sub_goals,
            evaluations=template_receipt.evaluations,
            failure=template_receipt.failure,
            target_metrics=target_metrics,
            reason=template_receipt.reason,
            has_call=template_receipt.has_call,
        )
        emit_heartbeat = heartbeat_every > 0 and (offset % heartbeat_every == 0)
        expanded.append(
            TrialStep(
                trial_ref=trial_ref,
                world_index=world_index,
                scenario_attempt=1,
                delay_before_s=delay_before_s,
                emit_started=True,
                provider_call_id=call_id,
                listen_url=listen_url,
                emit_heartbeat=emit_heartbeat,
                queued_after_start=max(0, scenario_count - trial_ref - 1),
                turns=turns,
                emit_grading=emit_grading,
                grading_delay_s=grading_delay_s,
                upload_transcript=upload_transcript,
                upload_tool_trace=upload_tool_trace,
                upload_recording=upload_recording,
                receipt=trial_receipt,
            )
        )
    return expanded


def _parse_step(raw: Any, *, field: str, scenario_count: int) -> list[ScriptStep]:
    data = _require_mapping(raw, field=field)
    action = _enum_value(StepAction, data.get("action"), field=f"{field}.action")

    if action == StepAction.DELAY:
        return [
            DelayStep(
                seconds=_require_non_negative_float(
                    data.get("seconds"), field=f"{field}.seconds"
                )
            )
        ]

    if action == StepAction.EVENT:
        stage = _enum_value(HarnessStage, data.get("stage"), field=f"{field}.stage")
        event_type = _enum_value(EventType, data.get("type"), field=f"{field}.type")
        payload = dict(
            _require_mapping(data.get("payload", {}), field=f"{field}.payload")
        )
        trial_ref_raw = data.get("trial_ref")
        trial_ref = (
            None
            if trial_ref_raw is None
            else _require_int(
                trial_ref_raw,
                field=f"{field}.trial_ref",
                minimum=0,
                maximum=scenario_count - 1,
            )
        )
        active_raw = data.get("active_trials") or []
        if not isinstance(active_raw, list):
            raise ScriptValidationError(f"{field}.active_trials: expected list")
        active_trials = tuple(
            _require_int(
                item,
                field=f"{field}.active_trials[{idx}]",
                minimum=0,
                maximum=scenario_count - 1,
            )
            for idx, item in enumerate(active_raw)
        )
        _validate_event_payload(
            event_type,
            stage,
            payload,
            trial_ref=trial_ref,
            active_trials=active_trials,
            field=field,
        )
        return [
            EventStep(
                stage=stage,
                event_type=event_type,
                payload=payload,
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
                trial_ref=trial_ref,
                active_trials=active_trials,
            )
        ]

    if action == StepAction.TRIAL:
        trial_ref = _require_int(
            data.get("trial_ref"),
            field=f"{field}.trial_ref",
            minimum=0,
            maximum=scenario_count - 1,
        )
        receipt_raw = data.get("receipt")
        receipt = (
            None
            if receipt_raw is None
            else _parse_receipt(receipt_raw, field=f"{field}.receipt")
        )
        provider_call_id = data.get("provider_call_id")
        if provider_call_id is not None:
            provider_call_id = _require_nonempty_str(
                provider_call_id, field=f"{field}.provider_call_id", max_length=255
            )
        listen_url = data.get("listen_url")
        if listen_url is not None:
            listen_url = _require_nonempty_str(listen_url, field=f"{field}.listen_url")
        queued_after_raw = data.get("queued_after_start")
        queued_after = (
            None
            if queued_after_raw is None
            else _require_int(
                queued_after_raw, field=f"{field}.queued_after_start", minimum=0
            )
        )
        return [
            TrialStep(
                trial_ref=trial_ref,
                world_index=_require_int(
                    data.get("world_index", 0),
                    field=f"{field}.world_index",
                    minimum=0,
                    maximum=7,
                ),
                scenario_attempt=_require_int(
                    data.get("scenario_attempt", 1),
                    field=f"{field}.scenario_attempt",
                    minimum=1,
                    maximum=2,
                ),
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
                emit_started=bool(data.get("emit_started", True)),
                provider_call_id=provider_call_id,
                listen_url=listen_url,
                listen_expires_in_s=(
                    None
                    if data.get("listen_expires_in_s", 3600) is None
                    else _require_int(
                        data.get("listen_expires_in_s", 3600),
                        field=f"{field}.listen_expires_in_s",
                        minimum=1,
                    )
                ),
                emit_heartbeat=bool(data.get("emit_heartbeat", False)),
                queued_after_start=queued_after,
                turns=_parse_turns(data.get("turns"), field=f"{field}.turns"),
                emit_grading=bool(data.get("emit_grading", False)),
                grading_delay_s=_require_non_negative_float(
                    data.get("grading_delay_s", 0.0), field=f"{field}.grading_delay_s"
                ),
                upload_transcript=bool(data.get("upload_transcript", True)),
                upload_tool_trace=bool(data.get("upload_tool_trace", False)),
                upload_recording=bool(data.get("upload_recording", False)),
                receipt=receipt,
            )
        ]

    if action == StepAction.TRIAL_GROUP:
        return list(
            _expand_trial_group(data, field=field, scenario_count=scenario_count)
        )

    if action == StepAction.ARTIFACT:
        trial_ref_raw = data.get("trial_ref")
        trial_ref = (
            None
            if trial_ref_raw is None
            else _require_int(
                trial_ref_raw,
                field=f"{field}.trial_ref",
                minimum=0,
                maximum=scenario_count - 1,
            )
        )
        content = data.get("content")
        if not isinstance(content, (str, dict, list)):
            raise ScriptValidationError(f"{field}.content: expected str, dict, or list")
        return [
            ArtifactStep(
                kind=_enum_value(ArtifactKind, data.get("kind"), field=f"{field}.kind"),
                content=content,
                content_type=_require_nonempty_str(
                    data.get("content_type", "application/json"),
                    field=f"{field}.content_type",
                ),
                trial_ref=trial_ref,
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
            )
        ]

    if action == StepAction.RECEIPT:
        trial_ref = _require_int(
            data.get("trial_ref"),
            field=f"{field}.trial_ref",
            minimum=0,
            maximum=scenario_count - 1,
        )
        return [
            ReceiptStep(
                trial_ref=trial_ref,
                receipt=_parse_receipt(data.get("receipt"), field=f"{field}.receipt"),
                upload_transcript=bool(data.get("upload_transcript", False)),
                upload_tool_trace=bool(data.get("upload_tool_trace", False)),
                turns=_parse_turns(data.get("turns"), field=f"{field}.turns"),
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
            )
        ]

    if action == StepAction.REQUEST_CANCEL:
        return [
            RequestCancelStep(
                reason=_enum_value(
                    CancelReason,
                    data.get("reason", str(CancelReason.USER_CANCELED)),
                    field=f"{field}.reason",
                ),
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
            )
        ]

    if action == StepAction.MANIFEST:
        return [
            ManifestStep(
                complete=bool(data.get("complete", True)),
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
            )
        ]

    if action == StepAction.CLEANUP:
        return [
            CleanupStep(
                outcome=_enum_value(
                    CleanupOutcome,
                    data.get("outcome", str(CleanupOutcome.VERIFIED_ABSENT)),
                    field=f"{field}.outcome",
                ),
                stop_confirmation=_enum_value(
                    StopConfirmationOutcome,
                    data.get("stop_confirmation", str(StopConfirmationOutcome.NONE)),
                    field=f"{field}.stop_confirmation",
                ),
                delay_before_s=_require_non_negative_float(
                    data.get("delay_before_s", 0.0), field=f"{field}.delay_before_s"
                ),
            )
        ]

    raise ScriptValidationError(f"{field}: unsupported action {action!r}")


def parse_script_dict(
    raw: Mapping[str, Any], *, source_path: Path | None = None
) -> FakeGuestScript:
    data = _require_mapping(raw, field="script")
    name = _require_nonempty_str(data.get("name"), field="name", max_length=128)
    description = _require_nonempty_str(
        data.get("description"), field="description", max_length=500
    )
    modality = _enum_value(Modality, data.get("modality"), field="modality")
    source_kind = _enum_value(SourceKind, data.get("source_kind"), field="source_kind")
    agent_connector = _enum_value(
        AgentConnector, data.get("agent_connector"), field="agent_connector"
    )
    scenario_count = _require_int(
        data.get("scenario_count"), field="scenario_count", minimum=1, maximum=5000
    )
    expected_job_state = _enum_value(
        ExpectedJobState, data.get("expected_job_state"), field="expected_job_state"
    )
    cancel_status_raw = data.get("expected_cancel_status")
    expected_cancel_status = (
        None
        if cancel_status_raw is None
        else _enum_value(
            ExpectedCancelStatus, cancel_status_raw, field="expected_cancel_status"
        )
    )
    provider_raw = data.get("provider_name")
    provider_name = (
        None
        if provider_raw is None
        else _enum_value(TargetProvider, provider_raw, field="provider_name")
    )

    counts_map = _require_mapping(data.get("expected_counts"), field="expected_counts")
    expected_counts = ExpectedCounts(
        total=_require_int(
            counts_map.get("total"), field="expected_counts.total", minimum=1
        ),
        passed=_require_int(
            counts_map.get("passed", 0), field="expected_counts.passed", minimum=0
        ),
        failed=_require_int(
            counts_map.get("failed", 0), field="expected_counts.failed", minimum=0
        ),
        errored=_require_int(
            counts_map.get("errored", 0), field="expected_counts.errored", minimum=0
        ),
        skipped=_require_int(
            counts_map.get("skipped", 0), field="expected_counts.skipped", minimum=0
        ),
    )
    receipt_sum = (
        expected_counts.passed
        + expected_counts.failed
        + expected_counts.errored
        + expected_counts.skipped
    )
    if expected_counts.total != scenario_count or receipt_sum != scenario_count:
        raise ScriptValidationError(
            f"{name}: expected_counts ({expected_counts}) must sum to scenario_count={scenario_count}"
        )

    steps_raw = data.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise ScriptValidationError(f"{name}.steps: expected non-empty list")

    expanded_steps: list[ScriptStep] = []
    for index, step_raw in enumerate(steps_raw):
        expanded_steps.extend(
            _parse_step(
                step_raw, field=f"{name}.steps[{index}]", scenario_count=scenario_count
            )
        )

    return FakeGuestScript(
        name=name,
        description=description,
        modality=modality,
        source_kind=source_kind,
        agent_connector=agent_connector,
        scenario_count=scenario_count,
        expected_job_state=expected_job_state,
        expected_cancel_status=expected_cancel_status,
        expected_counts=expected_counts,
        steps=tuple(expanded_steps),
        multi_agent=bool(data.get("multi_agent", False)),
        provider_name=provider_name,
        source_path=source_path,
    )


def list_scripts() -> list[str]:
    if not SCRIPTS_DIR.is_dir():
        return []
    return sorted(path.stem for path in SCRIPTS_DIR.glob("*.yaml"))


def resolve_script_path(name_or_path: str | Path) -> Path:
    candidate = Path(name_or_path)
    if candidate.is_file():
        return candidate
    stem = str(name_or_path).removesuffix(".yaml")
    bundled = SCRIPTS_DIR / f"{stem}.yaml"
    if bundled.is_file():
        return bundled
    available = ", ".join(list_scripts())
    raise FileNotFoundError(
        f"Fake guest script {name_or_path!r} not found. Available scripts: [{available}]"
    )


def load_script(name_or_path: str | Path) -> FakeGuestScript:
    path = resolve_script_path(name_or_path)
    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return parse_script_dict(raw, source_path=path)
