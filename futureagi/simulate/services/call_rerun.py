import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.db import DatabaseError, OperationalError, transaction
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import CallExecution
from simulate.models.run_test import CreateCallExecution
from simulate.models.test_execution import CallExecutionSnapshot, TestExecution
from simulate.selectors.call_transcripts import with_speakers
from simulate.services.harness_worker_states import (
    ATTEMPT_END_KEY,
    ATTEMPTS_KEY,
    MAX_KEPT_ATTEMPTS,
)
from simulate.services.harness_workers import (
    READ_KEY,
    WORKERS_KEY,
    attempt_end,
    timed_messages,
)
from simulate.services.hosted_harness_ingestion import WORLD_ACTIONS_KEY
from simulate.utils.verdicts import is_harness_result, is_pending_placeholder

logger = structlog.get_logger(__name__)

# What an earlier attempt's worker answer and its trial view read, kept per attempt (`keep_attempt`); the receipt and
# the world's actions only in the fields they read.
_ATTEMPT_KEYS = (WORKERS_KEY, READ_KEY, TRIAL_STATE_KEY, "sub_goals")
_RECEIPT_FIELDS = ("sub_goals", "failure")
_WORLD_ACTION_FIELDS = ("actor_id", "action", "name", "refusal_code", "handoff")
# The closing attempt's own keys, gone from the call on a call rerun (kept per attempt instead), so its trial, receipt
# and worker record never read as the new attempt's. An evals-only rerun re-scores the same attempt and keeps them.
_ATTEMPT_LIVE_KEYS = (
    WORKERS_KEY,
    READ_KEY,
    TRIAL_STATE_KEY,
    WORLD_ACTIONS_KEY,
    "hosted_harness_receipt",
)
# A record past this is not kept (its attempt then reads `not_kept`): the call row is read on every list and detail.
MAX_KEPT_ATTEMPT_BYTES = 64 * 1024


def _attempt_record(metadata: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        key: metadata[key] for key in _ATTEMPT_KEYS if key in metadata
    }
    receipt = metadata.get("hosted_harness_receipt")
    if isinstance(receipt, dict):
        record["hosted_harness_receipt"] = {
            key: receipt[key] for key in _RECEIPT_FIELDS if key in receipt
        }
    actions = metadata.get(WORLD_ACTIONS_KEY)
    if isinstance(actions, list):
        record[WORLD_ACTIONS_KEY] = [
            {key: one[key] for key in _WORLD_ACTION_FIELDS if key in one}
            for one in actions
            if isinstance(one, dict)
        ]
    return record


def transcript_snapshot(call_execution: CallExecution) -> list[dict]:
    """The call's transcript as a rerun snapshot keeps it, with who spoke each actor turn; a chat call's timed messages
    in the same shape, as its worker record reads its turns."""
    chat = timed_messages(call_execution)
    if chat:
        return chat
    return [
        dict(row)
        for row in with_speakers(call_execution.transcripts.all()).values(
            "speaker_role",
            "content",
            "start_time_ms",
            "end_time_ms",
            "confidence_score",
            "speaker_name",
            "actor_id",
        )
    ]


def _kept_attempts(
    metadata: dict[str, Any],
    call_id: Any,
    snapshot_id: Any,
    ending: dict[str, Any] | None,
) -> dict[str, Any]:
    """The call's kept attempts with the one closing now: its record by the snapshot's id, unless past
    `MAX_KEPT_ATTEMPT_BYTES`, and the latest `MAX_KEPT_ATTEMPTS` only."""
    record = _attempt_record(metadata)
    if ending is not None:
        record[ATTEMPT_END_KEY] = ending
    record["kept_at"] = timezone.now().isoformat()
    earlier = metadata.get(ATTEMPTS_KEY)
    attempts = dict(earlier if isinstance(earlier, dict) else {})
    size = len(json.dumps(record, default=str))
    if size > MAX_KEPT_ATTEMPT_BYTES:
        logger.warning(
            "harness_attempt_not_kept",
            call_execution_id=str(call_id),
            snapshot_id=str(snapshot_id),
            bytes=size,
        )
    else:
        attempts[str(snapshot_id)] = record
    # Stored as jsonb, which keeps no key order: the oldest go by when they were kept.
    latest = sorted(
        attempts, key=lambda key: str(attempts[key].get("kept_at") or ""), reverse=True
    )
    return {key: attempts[key] for key in latest[:MAX_KEPT_ATTEMPTS]}


def closed_attempt_metadata(
    metadata: Any,
    *,
    call_id: Any,
    snapshot_id: Any,
    ending: dict[str, Any] | None,
    keep_metadata_keys: tuple[str, ...] = (),
    clear_metadata: bool = False,
) -> dict[str, Any]:
    """A rerun call's metadata from what its locked row holds now: the closing attempt kept by its snapshot's id, and
    the attempt's own keys gone. ``clear_metadata`` keeps only ``row_id``, ``keep_metadata_keys`` and the kept
    attempts; without it, the attempt's own keys (`_ATTEMPT_LIVE_KEYS`) go. Every rerun path writes this, so a new attempt
    never starts with the earlier one's record."""
    current = metadata if isinstance(metadata, dict) else {}
    attempts = _kept_attempts(current, call_id, snapshot_id, ending)
    if clear_metadata:
        kept = {key: current[key] for key in keep_metadata_keys if key in current}
        # The results grid resolves a call's Scenario Information cells via row_id, so it always survives.
        if current.get("row_id"):
            kept["row_id"] = current["row_id"]
    else:
        kept = {
            key: value
            for key, value in current.items()
            if key not in _ATTEMPT_LIVE_KEYS
        }
    if attempts:
        kept[ATTEMPTS_KEY] = attempts
    return kept


def call_snapshot(call_execution: CallExecution) -> CallExecutionSnapshot:
    """The call's whole result as a call-and-eval rerun keeps it, with who spoke each turn. Not saved: single reruns
    save it, bulk reruns create many at once; each then writes `closed_attempt_metadata` by its id."""
    snapshot = CallExecutionSnapshot(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        service_provider_call_id=call_execution.service_provider_call_id,
        status=call_execution.status,
        started_at=call_execution.started_at,
        completed_at=call_execution.completed_at,
        ended_at=call_execution.ended_at,
        duration_seconds=call_execution.duration_seconds,
        recording_url=call_execution.recording_url,
        stereo_recording_url=call_execution.stereo_recording_url,
        cost_cents=call_execution.cost_cents,
        customer_cost_cents=call_execution.customer_cost_cents,
        customer_cost_breakdown=call_execution.customer_cost_breakdown,
        stt_cost_cents=call_execution.stt_cost_cents,
        llm_cost_cents=call_execution.llm_cost_cents,
        tts_cost_cents=call_execution.tts_cost_cents,
        vapi_cost_cents=call_execution.vapi_cost_cents,
        call_summary=call_execution.call_summary,
        ended_reason=call_execution.ended_reason,
        overall_score=call_execution.overall_score,
        response_time_ms=call_execution.response_time_ms,
        assistant_id=call_execution.assistant_id,
        customer_number=call_execution.customer_number,
        call_type=call_execution.call_type,
        analysis_data=call_execution.analysis_data,
        evaluation_data=call_execution.evaluation_data,
        message_count=call_execution.message_count,
        transcript_available=call_execution.transcript_available,
        recording_available=call_execution.recording_available,
        eval_outputs=call_execution.eval_outputs,
        tool_outputs=call_execution.tool_outputs,
        provider_call_data=call_execution.provider_call_data,
        monitor_call_data=call_execution.monitor_call_data,
        avg_agent_latency_ms=call_execution.avg_agent_latency_ms,
        user_interruption_count=call_execution.user_interruption_count,
        user_interruption_rate=call_execution.user_interruption_rate,
        user_wpm=call_execution.user_wpm,
        bot_wpm=call_execution.bot_wpm,
        talk_ratio=call_execution.talk_ratio,
        ai_interruption_count=call_execution.ai_interruption_count,
        ai_interruption_rate=call_execution.ai_interruption_rate,
        avg_stop_time_after_interruption_ms=call_execution.avg_stop_time_after_interruption_ms,
        conversation_metrics_data=call_execution.conversation_metrics_data,
        transcripts=transcript_snapshot(call_execution),
    )
    return snapshot


# What a grader writes and an eval-only rerun snapshots before it clears.
EVAL_FIELDS = (
    "eval_outputs",
    "call_metadata",
    "provider_call_data",
    "overall_score",
    "tool_outputs",
)


def reread_under_lock(call_executions) -> None:
    """Lock the calls' rows and read again what a grader writes.

    A grader may store a verdict after the calls were loaded. Read under the
    lock, that verdict is snapshotted and kept, never saved over. Call inside
    the transaction that clears the calls.
    """
    calls = list(call_executions)
    current = {
        row["id"]: row
        for row in CallExecution.objects.select_for_update()
        .filter(id__in=[call.id for call in calls])
        .order_by("id")
        .values("id", *EVAL_FIELDS)
    }
    for call in calls:
        row = current.get(call.id)
        if row is not None:
            for field in EVAL_FIELDS:
                setattr(call, field, row[field])


def restore_eval_only_rerun_state(call_execution_ids, dispatch_error_message):
    """Put calls back from their eval-only snapshots after the rerun's dispatch failed.

    A slot gets its old row back only while it is as the rerun left it, empty: anything in it now was written since
    (a verdict of a job the dispatch started after all, another request's placeholder) and stays. A job still
    running saves its own copy of the call's verdicts and writes over what is restored here.

    The rows the rerun kept of the verdicts it replaced stay, even for the
    calls put back: the job may have reached Temporal before the error came
    back, and would then grade the calls again.
    """
    with transaction.atomic():
        calls = (
            CallExecution.objects.select_for_update()
            .filter(id__in=call_execution_ids)
            .order_by("id")
        )
        for call_execution in calls:
            snapshot = (
                CallExecutionSnapshot.objects.filter(
                    call_execution=call_execution,
                    rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
                )
                .order_by("-created_at")
                .first()
            )
            outputs = call_execution.eval_outputs
            outputs = dict(outputs) if isinstance(outputs, dict) else {}
            if snapshot:
                for key, row in (snapshot.eval_outputs or {}).items():
                    if not outputs.get(key):
                        outputs[key] = row
            call_execution.eval_outputs = outputs

            metadata = call_execution.call_metadata
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            # A placeholder's writer set both flags with it; a call with a pending slot is not complete.
            if not any(is_pending_placeholder(row) for row in outputs.values()):
                metadata["eval_started"] = bool(outputs)
                metadata["eval_completed"] = bool(outputs)
            metadata["rerun_dispatch_failed"] = dispatch_error_message
            call_execution.call_metadata = metadata
            call_execution.save(update_fields=["eval_outputs", "call_metadata"])


def eval_snapshot(call_execution: CallExecution) -> CallExecutionSnapshot:
    """The call's evaluation results as an eval-only rerun keeps them. Not saved."""
    return CallExecutionSnapshot(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
        eval_outputs=call_execution.eval_outputs,
        provider_call_data=call_execution.provider_call_data,
        overall_score=call_execution.overall_score,
        tool_outputs=call_execution.tool_outputs,
    )


def kept_on_eval_rerun(eval_outputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """What an evaluations-only rerun keeps of a call's ``eval_outputs``: the hosted harness's own results (its
    sub-goal verdicts, and results it filed under a result column). They come from the run's receipt and the rerun
    re-grades only what the platform can, so they stay until a sealed platform verdict replaces one
    (``store_eval_row``)."""
    return {
        key: value
        for key, value in (eval_outputs or {}).items()
        if is_harness_result(value)
    }


def cleared_on_eval_rerun(eval_outputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """What an evaluations-only rerun clears of a call's ``eval_outputs``: every slot ``kept_on_eval_rerun`` does not
    keep. Only these are verdicts the rerun replaces."""
    return {
        key: value
        for key, value in (eval_outputs or {}).items()
        if not is_harness_result(value)
    }


def clear_call_for_rerun(
    call_execution: CallExecution,
    *,
    keep_metadata_keys: tuple[str, ...] = (),
    clear_metadata: bool = True,
) -> None:
    """Snapshot a call's result, then reset the row so a rerun can fill it again.

    ``clear_metadata`` drops ``call_metadata`` except ``row_id`` and ``keep_metadata_keys``; without it, the attempt's
    own keys go. Either way the closing attempt is kept (`closed_attempt_metadata`)."""
    with transaction.atomic():
        # A worker read or a receipt may write the row's metadata meanwhile: read it under the lock, then reset.
        locked = (
            CallExecution.objects.select_for_update()
            .only("call_metadata")
            .get(pk=call_execution.pk)
        )
        call_execution.call_metadata = locked.call_metadata
        ending = attempt_end(call_execution)
        snapshot = call_snapshot(call_execution)
        snapshot.save()
        call_execution.transcripts.all().delete()
        call_execution.reset_to_default(save=False)
        call_execution.call_metadata = closed_attempt_metadata(
            locked.call_metadata,
            call_id=call_execution.id,
            snapshot_id=snapshot.id,
            ending=ending,
            keep_metadata_keys=keep_metadata_keys,
            clear_metadata=clear_metadata,
        )
        call_execution.save()


BULK_RERUN_CLAIM_KEY = "bulk_rerun_claim"
BULK_RERUN_CLAIM_TTL_SECONDS = 300
_BULK_RERUN_CLAIM_SKEW_SECONDS = 60
RERUN_IN_PROGRESS_CODE = "rerun_in_progress"
RERUN_IN_PROGRESS_MESSAGE = "A rerun is already in progress for this execution."
EXECUTION_IN_PROGRESS_MESSAGE = "An execution is already in progress."
PENDING_CALL_RERUN_CONFLICT_MESSAGE = (
    "An earlier call rerun left calls pending; rerun calls or cancel first."
)

NON_RERUNNABLE_EXECUTION_STATUSES = (
    TestExecution.ExecutionStatus.PENDING,
    TestExecution.ExecutionStatus.RUNNING,
    TestExecution.ExecutionStatus.EVALUATING,
    TestExecution.ExecutionStatus.CANCELLING,
)

_LOCK_CONTENTION_SQLSTATES = frozenset({"55P03", "40P01"})
_ACTIVE_CALL_STATUSES = (
    CallExecution.CallStatus.REGISTERED,
    CallExecution.CallStatus.ONGOING,
    CallExecution.CallStatus.ANALYZING,
)


class BulkRerunInProgress(Exception):
    """Raised when a TestExecution already has an active or contending rerun."""

    def __init__(
        self,
        message: str = RERUN_IN_PROGRESS_MESSAGE,
        *,
        code: str = RERUN_IN_PROGRESS_CODE,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class ExpiredBulkRerunClaim:
    token: str
    rerun_type: str | None
    workflow_id: str | None
    claimed_at: datetime


@dataclass(frozen=True)
class PreparedBulkRerun:
    test_execution_id: Any
    pre_rerun_status: str
    target_status: str
    rerun_type: str
    is_hosted: bool
    claim_token: str
    rerun_id: str
    workflow_id: str
    claimed_at: datetime
    successful_reruns: list[str]
    failed_reruns: list[dict[str, Any]]


def _parse_utc_datetime(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = parse_datetime(raw)
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, UTC)
    return parsed


def _parse_bulk_rerun_claim(
    metadata: Any,
) -> tuple[str, str | None, str | None, datetime] | None:
    if not isinstance(metadata, Mapping):
        return None
    claim = metadata.get(BULK_RERUN_CLAIM_KEY)
    if not isinstance(claim, Mapping):
        return None
    token = claim.get("token")
    if not isinstance(token, str) or not token.strip():
        return None
    claimed_at = _parse_utc_datetime(claim.get("claimed_at"))
    if claimed_at is None:
        return None
    raw_mode = claim.get("rerun_type")
    rerun_type = raw_mode if isinstance(raw_mode, str) and raw_mode.strip() else None
    raw_wf = claim.get("workflow_id")
    workflow_id = raw_wf if isinstance(raw_wf, str) and raw_wf.strip() else None
    return token, rerun_type, workflow_id, claimed_at


def has_active_bulk_rerun_claim(metadata: Any, *, now: datetime | None = None) -> bool:
    """Return True when metadata carries an unexpired bulk rerun claim."""
    parsed = _parse_bulk_rerun_claim(metadata)
    if parsed is None:
        return False
    current = now or timezone.now()
    age = (current - parsed[3]).total_seconds()
    return -_BULK_RERUN_CLAIM_SKEW_SECONDS <= age < BULK_RERUN_CLAIM_TTL_SECONDS


def is_expired_bulk_rerun_claim(metadata: Any, *, now: datetime | None = None) -> bool:
    """Return True when metadata carries a bulk rerun claim past its TTL."""
    parsed = _parse_bulk_rerun_claim(metadata)
    if parsed is None:
        return False
    current = now or timezone.now()
    age = (current - parsed[3]).total_seconds()
    return age >= BULK_RERUN_CLAIM_TTL_SECONDS


def has_undispatched_bulk_rerun_claim(metadata: Any) -> bool:
    """Return True when a bulk rerun claim exists with no recorded workflow yet."""
    if _parse_bulk_rerun_claim(metadata) is None:
        return False
    if not isinstance(metadata, Mapping):
        return False
    return not metadata.get("active_rerun_workflow_id")


def _claim_prepare_started_at(metadata: Any) -> datetime | None:
    if not isinstance(metadata, Mapping):
        return None
    claim = metadata.get(BULK_RERUN_CLAIM_KEY)
    if not isinstance(claim, Mapping):
        return None
    return _parse_utc_datetime(claim.get("prepare_started_at"))


def expected_bulk_rerun_workflow_id(
    test_execution_id: Any,
    *,
    rerun_type: str,
    is_hosted: bool,
    rerun_id: str,
) -> str:
    from simulate.temporal.constants import (
        RERUN_COORDINATOR_WORKFLOW_ID_PREFIX,
        SIMULATION_RUNNER_WORKFLOW_ID_PREFIX,
    )

    if is_hosted and rerun_type == "call_and_eval":
        return f"{SIMULATION_RUNNER_WORKFLOW_ID_PREFIX}-{test_execution_id}-{rerun_id}"
    if rerun_type == "eval_only":
        return (
            f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-eval-"
            f"{test_execution_id}-{rerun_id}"
        )
    return f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-{test_execution_id}-{rerun_id}"


def _is_lock_contention_or_deadlock(exc: BaseException) -> bool:
    for candidate in (exc, getattr(exc, "__cause__", None)):
        if candidate is None:
            continue
        code = getattr(candidate, "sqlstate", None) or getattr(
            candidate, "pgcode", None
        )
        if code in _LOCK_CONTENTION_SQLSTATES:
            return True
    return False


def _has_eval_progress_after(call_metadata: Any, since: datetime) -> bool:
    if not isinstance(call_metadata, Mapping):
        return False
    raw_progress = call_metadata.get("eval_progress_at")
    if isinstance(raw_progress, str):
        ts = _parse_utc_datetime(raw_progress)
        return ts is not None and ts > since
    if isinstance(raw_progress, Mapping):
        for val in raw_progress.values():
            ts = _parse_utc_datetime(val)
            if ts is not None and ts > since:
                return True
    return False


def current_activity_workflow_id() -> str | None:
    """Resolve the current Temporal activity's workflow ID, or None outside activity context."""
    from tfc.logging.temporal.context import try_activity_info

    info = try_activity_info()
    if info is None:
        return None
    wf_id = getattr(info, "workflow_id", None)
    return wf_id if isinstance(wf_id, str) and wf_id else None


def is_finalizer_superseded(
    execution: TestExecution,
    caller_workflow_id: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when another rerun workflow or active bulk claim owns this execution."""
    if caller_workflow_id is None:
        return False
    exec_meta = (
        execution.execution_metadata
        if isinstance(execution.execution_metadata, dict)
        else {}
    )
    active_wf = exec_meta.get("active_rerun_workflow_id")
    if isinstance(active_wf, str) and active_wf and active_wf != caller_workflow_id:
        return True
    if (
        execution.status in NON_RERUNNABLE_EXECUTION_STATUSES
        and has_active_bulk_rerun_claim(exec_meta, now=now)
    ):
        parsed = _parse_bulk_rerun_claim(exec_meta)
        if parsed is not None and parsed[2] and parsed[2] != caller_workflow_id:
            return True
    return False


def assert_no_active_bulk_rerun_claim(test_execution_id: Any) -> None:
    """Fail fast with BulkRerunInProgress if a bulk rerun holds or claimed this execution."""
    for attempt in range(2):
        try:
            with transaction.atomic():
                locked = (
                    TestExecution.no_workspace_objects.select_for_update(nowait=True)
                    .filter(id=test_execution_id)
                    .first()
                )
                if locked is None:
                    return
                if (
                    locked.status in NON_RERUNNABLE_EXECUTION_STATUSES
                    and _parse_bulk_rerun_claim(locked.execution_metadata) is not None
                ):
                    raise BulkRerunInProgress()
                return
        except OperationalError as exc:
            if _is_lock_contention_or_deadlock(exc):
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                raise BulkRerunInProgress() from exc
            raise


def save_call_rerun_execution_state_locked(
    test_execution_id: Any,
    *,
    status: str,
    picked_up_by_executor: bool,
    dispatch_error_message: str | None,
    workflow_id: str | None = None,
    merged: bool = False,
) -> None:
    """Update TestExecution metadata/status after a per-call rerun under row lock."""
    with transaction.atomic():
        locked = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if locked is None:
            return
        exec_meta = (
            dict(locked.execution_metadata)
            if isinstance(locked.execution_metadata, dict)
            else {}
        )
        if (
            locked.status in NON_RERUNNABLE_EXECUTION_STATUSES
            and has_active_bulk_rerun_claim(exec_meta)
        ):
            logger.warning(
                "call_rerun_post_dispatch_skipped_active_bulk_claim",
                test_execution_id=str(test_execution_id),
            )
            return
        if dispatch_error_message:
            exec_meta["rerun_dispatch_failed"] = dispatch_error_message
        else:
            exec_meta.pop("rerun_dispatch_failed", None)
            if not merged and workflow_id:
                exec_meta["active_rerun_workflow_id"] = workflow_id
        locked.status = status
        locked.picked_up_by_executor = picked_up_by_executor
        locked.execution_metadata = exec_meta
        locked.save(
            update_fields=[
                "status",
                "picked_up_by_executor",
                "execution_metadata",
                "updated_at",
            ]
        )


def reset_hosted_call_locked(
    call_execution: CallExecution, *, already_reset: bool
) -> None:
    """Reset one hosted call under caller-held TestExecution and CallExecution locks."""
    from simulate.services.alk_simulate_ingestion import (
        HOSTED_RUNNER_RESULT_SINK,
        with_result_sink,
    )

    with transaction.atomic():
        if not already_reset:
            clear_call_for_rerun(call_execution)
        call_execution.call_metadata = with_result_sink(
            call_execution.call_metadata, HOSTED_RUNNER_RESULT_SINK
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.save(update_fields=["call_metadata", "status", "updated_at"])


def adopt_live_bulk_rerun_workflow(
    test_execution_id: Any, *, claim_token: str, workflow_id: str
) -> None:
    """Promote an expired claim whose Temporal workflow is still live."""
    with transaction.atomic():
        locked = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if locked is None:
            return
        exec_meta = (
            dict(locked.execution_metadata)
            if isinstance(locked.execution_metadata, dict)
            else {}
        )
        claim = exec_meta.get(BULK_RERUN_CLAIM_KEY)
        if isinstance(claim, dict) and claim.get("token") == claim_token:
            exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
            if workflow_id:
                exec_meta["active_rerun_workflow_id"] = workflow_id
            locked.execution_metadata = exec_meta
            locked.save(update_fields=["execution_metadata", "updated_at"])


def _best_effort_cancel_dispatched_workflow(
    test_execution_id: Any,
    workflow_id: str,
    *,
    is_hosted_call_rerun: bool,
) -> bool:
    from simulate.temporal import client as temporal_client

    try:
        if workflow_id:
            return bool(
                temporal_client.cancel_workflow(
                    workflow_id, cancel_signal="cancel", max_retries=1
                )
            )
        if is_hosted_call_rerun:
            return bool(
                temporal_client.cancel_simulation_runner_workflow(
                    str(test_execution_id), max_retries=1
                )
            )
        return False
    except Exception:  # noqa: BLE001 - fail-soft best-effort cancel outside DB transaction
        logger.warning(
            "bulk_rerun_best_effort_cancel_failed",
            test_execution_id=str(test_execution_id),
            workflow_id=workflow_id,
            exc_info=True,
        )
        return False


def probe_workflow_running_fail_soft(workflow_id: str) -> bool | None:
    from simulate.temporal import client as temporal_client

    try:
        return bool(temporal_client.is_workflow_running(workflow_id))
    except Exception:  # noqa: BLE001 - Temporal may be unreachable during fail-soft probe
        logger.warning(
            "bulk_rerun_workflow_probe_failed",
            workflow_id=workflow_id,
            exc_info=True,
        )
        return None


def claim_and_prepare_bulk_rerun_execution(
    test_execution_id: Any,
    *,
    rerun_type: str,
    is_hosted: bool,
    prepare_bulk: Callable[..., tuple[list[str], list[dict[str, Any]]]],
    replacement: Any,
    recovery_claim_token: str | None = None,
) -> PreparedBulkRerun | ExpiredBulkRerunClaim | None:
    """Atomically lock TestExecution, prepare all CallExecution rows, and claim the run."""
    for attempt in range(2):
        try:
            with transaction.atomic():
                # Lock bare TestExecution (no outer joins) first to preserve lock order.
                locked_execution = (
                    TestExecution.no_workspace_objects.select_for_update(nowait=True)
                    .filter(id=test_execution_id)
                    .first()
                )
                if locked_execution is None:
                    raise Http404("Test execution not found")

                now = timezone.now()
                exec_meta = (
                    dict(locked_execution.execution_metadata)
                    if isinstance(locked_execution.execution_metadata, dict)
                    else {}
                )
                recovering_claim: (
                    tuple[str, str | None, str | None, datetime] | None
                ) = None

                if locked_execution.status in NON_RERUNNABLE_EXECUTION_STATUSES:
                    if has_active_bulk_rerun_claim(exec_meta, now=now):
                        raise BulkRerunInProgress()
                    parsed_claim = _parse_bulk_rerun_claim(exec_meta)
                    if (
                        parsed_claim is not None
                        and is_expired_bulk_rerun_claim(exec_meta, now=now)
                        and not exec_meta.get("active_rerun_workflow_id")
                    ):
                        c_token, c_mode, c_wf_id, c_claimed_at = parsed_claim
                        if recovery_claim_token is None:
                            return ExpiredBulkRerunClaim(
                                token=c_token,
                                rerun_type=c_mode,
                                workflow_id=c_wf_id,
                                claimed_at=c_claimed_at,
                            )
                        if c_token != recovery_claim_token:
                            raise BulkRerunInProgress()
                        if c_mode == "call_and_eval" and rerun_type == "eval_only":
                            raise BulkRerunInProgress(
                                PENDING_CALL_RERUN_CONFLICT_MESSAGE
                            )
                        recovering_claim = parsed_claim
                    else:
                        raise BulkRerunInProgress()
                else:
                    # Terminal status proves any earlier claim already finished.
                    exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)

                locked_calls = list(
                    CallExecution.objects.select_for_update()
                    .filter(test_execution_id=locked_execution.id)
                    .order_by("id")
                )
                if not locked_calls:
                    return None

                already_reset_ids: set[Any] = set()
                if recovering_claim is not None:
                    _, c_mode, _, c_claimed_at = recovering_claim
                    if c_mode == "eval_only" and rerun_type == "call_and_eval":
                        restore_eval_only_rerun_state(
                            [str(c.id) for c in locked_calls],
                            "Recovered stale eval_only claim before call_and_eval rerun",
                        )
                        locked_calls = list(
                            CallExecution.objects.select_for_update()
                            .filter(test_execution_id=locked_execution.id)
                            .order_by("id")
                        )
                    elif c_mode == rerun_type:
                        if any(c.status in _ACTIVE_CALL_STATUSES for c in locked_calls):
                            raise BulkRerunInProgress()
                        expected_snap_type = (
                            CallExecutionSnapshot.RerunType.EVAL_ONLY
                            if rerun_type == "eval_only"
                            else CallExecutionSnapshot.RerunType.CALL_AND_EVAL
                        )
                        snap_anchor = (
                            _claim_prepare_started_at(exec_meta) or c_claimed_at
                        )
                        recent_snap_ids = set(
                            CallExecutionSnapshot.objects.filter(
                                call_execution_id__in=[c.id for c in locked_calls],
                                rerun_type=expected_snap_type,
                                created_at__gte=snap_anchor
                                - timedelta(seconds=_BULK_RERUN_CLAIM_SKEW_SECONDS),
                            ).values_list("call_execution_id", flat=True)
                        )
                        if rerun_type == "call_and_eval":
                            already_reset_ids = {
                                c.id
                                for c in locked_calls
                                if c.id in recent_snap_ids
                                and c.status == CallExecution.CallStatus.PENDING
                                and c.started_at is None
                                and c.completed_at is None
                            }
                        else:
                            for c in locked_calls:
                                meta = (
                                    c.call_metadata
                                    if isinstance(c.call_metadata, dict)
                                    else {}
                                )
                                if (
                                    c.id in recent_snap_ids
                                    and c.status == CallExecution.CallStatus.COMPLETED
                                    and meta.get("eval_started") is False
                                    and meta.get("eval_completed") is False
                                    and not _has_eval_progress_after(meta, c_claimed_at)
                                    and not cleared_on_eval_rerun(c.eval_outputs)
                                ):
                                    already_reset_ids.add(c.id)

                prepare_started_at = timezone.now()
                if is_hosted and rerun_type == "call_and_eval":
                    successful_reruns: list[str] = []
                    failed_reruns: list[dict[str, Any]] = []
                    for call_execution in locked_calls:
                        try:
                            reset_hosted_call_locked(
                                call_execution,
                                already_reset=call_execution.id in already_reset_ids,
                            )
                            successful_reruns.append(str(call_execution.id))
                        except DatabaseError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - isolate non-DB per-call prepare errors
                            failed_reruns.append(
                                {
                                    "call_execution_id": str(call_execution.id),
                                    "error": str(exc),
                                }
                            )
                else:
                    successful_reruns, failed_reruns = prepare_bulk(
                        locked_calls,
                        rerun_type,
                        replacement=replacement,
                        already_reset_ids=already_reset_ids,
                    )

                if not successful_reruns:
                    return PreparedBulkRerun(
                        test_execution_id=locked_execution.id,
                        pre_rerun_status=locked_execution.status,
                        target_status=locked_execution.status,
                        rerun_type=rerun_type,
                        is_hosted=is_hosted,
                        claim_token="",
                        rerun_id="",
                        workflow_id="",
                        claimed_at=timezone.now(),
                        successful_reruns=[],
                        failed_reruns=failed_reruns,
                    )

                # Stamp claimed_at at the end of Tx1 so a slow prepare never commits an expired claim.
                claimed_at = timezone.now()
                claim_token = uuid.uuid4().hex
                rerun_id = uuid.uuid4().hex[:16]
                expected_wf_id = expected_bulk_rerun_workflow_id(
                    locked_execution.id,
                    rerun_type=rerun_type,
                    is_hosted=is_hosted,
                    rerun_id=rerun_id,
                )
                pre_rerun_status = (
                    TestExecution.ExecutionStatus.COMPLETED
                    if recovering_claim is not None and rerun_type == "eval_only"
                    else locked_execution.status
                )
                target_status = (
                    TestExecution.ExecutionStatus.EVALUATING
                    if rerun_type == "eval_only"
                    else TestExecution.ExecutionStatus.RUNNING
                )
                exec_meta.pop("active_rerun_workflow_id", None)
                exec_meta.pop("rerun_dispatch_failed", None)
                exec_meta[BULK_RERUN_CLAIM_KEY] = {
                    "token": claim_token,
                    "rerun_type": rerun_type,
                    "workflow_id": expected_wf_id,
                    "prepare_started_at": prepare_started_at.isoformat(),
                    "claimed_at": claimed_at.isoformat(),
                }
                locked_execution.status = target_status
                locked_execution.picked_up_by_executor = True
                locked_execution.execution_metadata = exec_meta
                locked_execution.save(
                    update_fields=[
                        "status",
                        "picked_up_by_executor",
                        "execution_metadata",
                        "updated_at",
                    ]
                )

                return PreparedBulkRerun(
                    test_execution_id=locked_execution.id,
                    pre_rerun_status=pre_rerun_status,
                    target_status=target_status,
                    rerun_type=rerun_type,
                    is_hosted=is_hosted,
                    claim_token=claim_token,
                    rerun_id=rerun_id,
                    workflow_id=expected_wf_id,
                    claimed_at=claimed_at,
                    successful_reruns=successful_reruns,
                    failed_reruns=failed_reruns,
                )
        except OperationalError as exc:
            if _is_lock_contention_or_deadlock(exc):
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                raise BulkRerunInProgress() from exc
            raise
    raise BulkRerunInProgress()


def complete_bulk_rerun_dispatch(
    prepared: PreparedBulkRerun,
    *,
    workflow_id: str | None,
    merged: bool = False,
) -> None:
    """Record the dispatched workflow ID and release the bulk rerun claim under row lock."""
    cancel_orphan_wf_id: str | None = None
    with transaction.atomic():
        locked = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=prepared.test_execution_id)
            .first()
        )
        if locked is None:
            return
        exec_meta = (
            dict(locked.execution_metadata)
            if isinstance(locked.execution_metadata, dict)
            else {}
        )
        claim = exec_meta.get(BULK_RERUN_CLAIM_KEY)
        owns_claim = (
            isinstance(claim, dict) and claim.get("token") == prepared.claim_token
        )
        other_claim = (
            isinstance(claim, dict) and claim.get("token") != prepared.claim_token
        )
        active_wf = exec_meta.get("active_rerun_workflow_id")

        if locked.status in (
            TestExecution.ExecutionStatus.CANCELLING,
            TestExecution.ExecutionStatus.CANCELLED,
        ):
            if owns_claim:
                exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
                locked.execution_metadata = exec_meta
                locked.save(update_fields=["execution_metadata", "updated_at"])
            cancel_orphan_wf_id = workflow_id or prepared.workflow_id
        elif locked.status in (
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
        ):
            if owns_claim:
                exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
                locked.execution_metadata = exec_meta
                locked.save(update_fields=["execution_metadata", "updated_at"])
        elif other_claim or (active_wf and active_wf != workflow_id):
            logger.warning(
                "bulk_rerun_dispatch_superseded",
                test_execution_id=str(prepared.test_execution_id),
                workflow_id=workflow_id,
            )
            cancel_orphan_wf_id = workflow_id or prepared.workflow_id
        elif owns_claim or locked.status == prepared.target_status:
            exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
            exec_meta.pop("rerun_dispatch_failed", None)
            if workflow_id and not merged:
                exec_meta["active_rerun_workflow_id"] = workflow_id
            locked.execution_metadata = exec_meta
            locked.save(update_fields=["execution_metadata", "updated_at"])

    if cancel_orphan_wf_id:
        _best_effort_cancel_dispatched_workflow(
            prepared.test_execution_id,
            cancel_orphan_wf_id,
            is_hosted_call_rerun=prepared.is_hosted
            and prepared.rerun_type == "call_and_eval",
        )


def rollback_bulk_rerun_dispatch(
    prepared: PreparedBulkRerun,
    *,
    dispatch_error_message: str,
) -> None:
    """Roll back a failed bulk dispatch, or adopt the workflow if it actually started."""
    # When Temporal confirms the workflow is running after an ambiguous error, adopt it
    # directly rather than sending an async cancel whose delayed cleanup would race rollback/retries.
    workflow_still_live = bool(
        prepared.workflow_id
        and probe_workflow_running_fail_soft(prepared.workflow_id) is True
    )

    with transaction.atomic():
        locked = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=prepared.test_execution_id)
            .first()
        )
        if locked is None:
            return
        exec_meta = (
            dict(locked.execution_metadata)
            if isinstance(locked.execution_metadata, dict)
            else {}
        )
        claim = exec_meta.get(BULK_RERUN_CLAIM_KEY)
        owns_claim = (
            isinstance(claim, dict) and claim.get("token") == prepared.claim_token
        )
        other_claim = (
            isinstance(claim, dict) and claim.get("token") != prepared.claim_token
        )
        active_wf = exec_meta.get("active_rerun_workflow_id")
        if locked.status in (
            TestExecution.ExecutionStatus.CANCELLING,
            TestExecution.ExecutionStatus.CANCELLED,
        ):
            if owns_claim:
                exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
                locked.execution_metadata = exec_meta
                locked.save(update_fields=["execution_metadata", "updated_at"])
            return

        if (
            other_claim
            or active_wf
            or (not owns_claim and locked.status != prepared.target_status)
        ):
            return

        locked_calls = list(
            CallExecution.objects.select_for_update()
            .filter(id__in=prepared.successful_reruns)
            .order_by("id")
        )

        if prepared.rerun_type == "eval_only":
            # Compute progress BEFORE restore_eval_only_rerun_state restores old verdicts/flags.
            any_progressed = any(
                (c.call_metadata or {}).get("eval_completed") is True
                or _has_eval_progress_after(c.call_metadata, prepared.claimed_at)
                or bool(cleared_on_eval_rerun(c.eval_outputs))
                for c in locked_calls
            )
            restore_eval_only_rerun_state(
                prepared.successful_reruns, dispatch_error_message
            )
            exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
            if workflow_still_live or any_progressed:
                if prepared.workflow_id:
                    exec_meta["active_rerun_workflow_id"] = prepared.workflow_id
                locked.execution_metadata = exec_meta
                locked.save(update_fields=["execution_metadata", "updated_at"])
                logger.warning(
                    "bulk_rerun_ambiguous_dispatch_adopted",
                    test_execution_id=str(prepared.test_execution_id),
                    workflow_id=prepared.workflow_id,
                    rerun_type=prepared.rerun_type,
                )
            else:
                exec_meta["rerun_dispatch_failed"] = dispatch_error_message
                locked.status = prepared.pre_rerun_status
                locked.picked_up_by_executor = False
                locked.execution_metadata = exec_meta
                locked.save(
                    update_fields=[
                        "status",
                        "picked_up_by_executor",
                        "execution_metadata",
                        "updated_at",
                    ]
                )
            return

        any_progressed = any(
            c.status
            in (
                CallExecution.CallStatus.REGISTERED,
                CallExecution.CallStatus.ONGOING,
                CallExecution.CallStatus.ANALYZING,
                CallExecution.CallStatus.COMPLETED,
            )
            for c in locked_calls
        )
        exec_meta.pop(BULK_RERUN_CLAIM_KEY, None)
        if workflow_still_live or any_progressed:
            if prepared.workflow_id:
                exec_meta["active_rerun_workflow_id"] = prepared.workflow_id
            locked.execution_metadata = exec_meta
            locked.save(update_fields=["execution_metadata", "updated_at"])
            logger.warning(
                "bulk_rerun_ambiguous_dispatch_adopted",
                test_execution_id=str(prepared.test_execution_id),
                workflow_id=prepared.workflow_id,
                rerun_type=prepared.rerun_type,
            )
            return

        now = timezone.now()
        CreateCallExecution.objects.filter(
            call_execution_id__in=prepared.successful_reruns
        ).delete()
        pending_ids = [
            c.id for c in locked_calls if c.status == CallExecution.CallStatus.PENDING
        ]
        if pending_ids:
            CallExecution.objects.filter(id__in=pending_ids).update(
                status=CallExecution.CallStatus.FAILED,
                completed_at=now,
                ended_at=now,
                ended_reason=f"Rerun dispatch failed: {dispatch_error_message[:1000]}",
                updated_at=now,
            )
        exec_meta["rerun_dispatch_failed"] = dispatch_error_message
        locked.status = TestExecution.ExecutionStatus.FAILED
        locked.picked_up_by_executor = False
        locked.execution_metadata = exec_meta
        locked.save(
            update_fields=[
                "status",
                "picked_up_by_executor",
                "execution_metadata",
                "updated_at",
            ]
        )
