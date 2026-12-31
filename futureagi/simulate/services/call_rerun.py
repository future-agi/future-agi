import copy
import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import structlog
from django.db import transaction
from django.db.models import JSONField
from django.db.models.expressions import RawSQL
from django.utils import timezone

from simulate.constants.hosted_harness import (
    ALK_ONGOING_AT_KEY,
    ALK_REPORTED_DURATION_KEY,
    TRIAL_STATE_KEY,
)
from simulate.models import CallExecution, TestExecution
from simulate.models.call_log_entry import CallLogEntry
from simulate.models.chat_message import ChatMessageModel
from simulate.models.chat_simulator import SDKPromptChatSend
from simulate.models.test_execution import CallExecutionSnapshot, CallTranscript
from simulate.selectors.call_transcripts import with_speakers
from simulate.services.eval_result_store import ClearedVerdicts, Replacement
from simulate.services.harness_run_evals import (
    EVAL_QUEUED_KEY,
    parse_stamp,
    stamp_eval_queued,
)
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
    timed_messages_by_call,
)
from simulate.services.hosted_harness_ingestion import WORLD_ACTIONS_KEY
from simulate.temporal.constants import (
    RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX,
    RERUN_COORDINATOR_WORKFLOW_ID_PREFIX,
)
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY
from simulate.utils.recording_visibility import (
    call_recording_source,
    call_recordings_kept,
    recording_urls_in,
    without_recordings,
)
from simulate.utils.verdicts import is_harness_result, is_pending_placeholder

logger = structlog.get_logger(__name__)

# What an earlier attempt's worker answer and its trial view read, kept per attempt (`keep_attempt`); the receipt and
# the world's actions only in the fields they read.
_ATTEMPT_KEYS = (
    WORKERS_KEY,
    READ_KEY,
    TRIAL_STATE_KEY,
    "sub_goals",
    HARNESS_VERDICT_WITHHELD_KEY,
)
_RECEIPT_FIELDS = ("sub_goals", "failure")
_WORLD_ACTION_FIELDS = ("actor_id", "action", "name", "refusal_code", "handoff")
EVAL_ONLY_CLAIM_KEY = "eval_only_rerun_claim"
EVAL_ONLY_CLAIM_TTL_SECONDS = 300
EVAL_ONLY_STAGED_AT_KEY = "eval_only_staged_at"
EVAL_ONLY_RERUN_ID_KEY = "eval_only_rerun_id"
EVAL_ONLY_PRIOR_STATUS_KEY = "eval_only_prior_status"
EVAL_ONLY_RERUN_ID_PREFIX = "e"
EVAL_ONLY_RERUN_WORKFLOW_ID_PREFIX = f"{RERUN_COORDINATOR_WORKFLOW_ID_PREFIX}-eval-"
_CHILD_RELAUNCH_SUFFIX_RE = re.compile(r"-r\d+$")

# The closing attempt's own keys, gone from the call on a call rerun (kept per attempt instead), so its trial, receipt
# and worker record never read as the new attempt's. An evals-only rerun re-scores the same attempt and keeps them.
_ATTEMPT_LIVE_KEYS = (
    WORKERS_KEY,
    READ_KEY,
    TRIAL_STATE_KEY,
    WORLD_ACTIONS_KEY,
    HARNESS_VERDICT_WITHHELD_KEY,
    "hosted_harness_receipt",
    "provider_end_reason",
    "ttfw_ms",
    "media_connected_offset_ms",
    ALK_ONGOING_AT_KEY,
    ALK_REPORTED_DURATION_KEY,
    EVAL_ONLY_RERUN_ID_KEY,
    EVAL_ONLY_PRIOR_STATUS_KEY,
    EVAL_ONLY_STAGED_AT_KEY,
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
    strip_recordings: bool = False,
    recording_urls: Iterable[str] | None = None,
) -> dict[str, Any]:
    """A rerun call's metadata from what its locked row holds now: the closing attempt kept by its snapshot's id, and
    the attempt's own keys gone. ``clear_metadata`` keeps only ``row_id``, ``keep_metadata_keys`` and the kept
    attempts; without it, the attempt's own keys (`_ATTEMPT_LIVE_KEYS`) go. Every rerun path writes this, so a new attempt
    never starts with the earlier one's record.

    When ``strip_recordings`` is True, recording links are stripped from the carried metadata and kept attempt record.
    """
    current = metadata if isinstance(metadata, dict) else {}
    if strip_recordings:
        urls = frozenset(recording_urls or ()) | recording_urls_in(current)
        scrubbed = without_recordings(current, urls)
        current = scrubbed if isinstance(scrubbed, dict) else {}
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


def _snapshot_recording_urls(call_execution: CallExecution) -> frozenset[str]:
    """Recording URL keys already present on ``call_execution`` across its
    recording fields, provider payloads and metadata."""
    return frozenset(
        recording_urls_in(
            {
                **call_recording_source(call_execution),
                "monitor_call_data": call_execution.monitor_call_data,
                "analysis_data": call_execution.analysis_data,
                "evaluation_data": call_execution.evaluation_data,
                "eval_outputs": call_execution.eval_outputs,
                "tool_outputs": call_execution.tool_outputs,
            }
        )
    )


def _has_recording_data(call_execution: CallExecution, urls: frozenset[str]) -> bool:
    return bool(
        urls
        or call_execution.recording_url
        or call_execution.stereo_recording_url
        or call_execution.recording_available
    )


def _strip_recordings_if_needed(
    call_execution: CallExecution,
    recordings_memo: dict[Any, Any] | None = None,
) -> tuple[bool, frozenset[str]]:
    """Whether recording links must be omitted from rerun state for
    ``call_execution``, and the call's recording URL keys to strip."""
    urls = _snapshot_recording_urls(call_execution)
    if not _has_recording_data(call_execution, urls):
        return False, frozenset()
    if call_recordings_kept(call_execution, recordings_memo):
        return False, frozenset()
    return True, urls


def _build_call_snapshot(
    call_execution: CallExecution,
    *,
    strip_recordings: bool,
    recording_urls: frozenset[str],
    transcripts: list[dict] | None = None,
) -> CallExecutionSnapshot:
    recording_url = None if strip_recordings else call_execution.recording_url
    stereo_recording_url = (
        None if strip_recordings else call_execution.stereo_recording_url
    )
    recording_available = (
        False if strip_recordings else call_execution.recording_available
    )
    analysis_data = call_execution.analysis_data
    evaluation_data = call_execution.evaluation_data
    eval_outputs = call_execution.eval_outputs
    tool_outputs = call_execution.tool_outputs
    provider_call_data = call_execution.provider_call_data
    monitor_call_data = call_execution.monitor_call_data
    if strip_recordings:
        analysis_data = without_recordings(analysis_data, recording_urls)
        evaluation_data = without_recordings(evaluation_data, recording_urls)
        eval_outputs = without_recordings(eval_outputs, recording_urls)
        tool_outputs = without_recordings(tool_outputs, recording_urls)
        provider_call_data = without_recordings(provider_call_data, recording_urls)
        monitor_call_data = without_recordings(monitor_call_data, recording_urls)
    snapshot = CallExecutionSnapshot(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        service_provider_call_id=call_execution.service_provider_call_id,
        customer_call_id=getattr(call_execution, "customer_call_id", None),
        status=call_execution.status,
        started_at=call_execution.started_at,
        completed_at=call_execution.completed_at,
        ended_at=call_execution.ended_at,
        duration_seconds=call_execution.duration_seconds,
        recording_url=recording_url,
        stereo_recording_url=stereo_recording_url,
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
        analysis_data=analysis_data,
        evaluation_data=evaluation_data,
        message_count=call_execution.message_count,
        transcript_available=call_execution.transcript_available,
        recording_available=recording_available,
        eval_outputs=eval_outputs,
        tool_outputs=tool_outputs,
        provider_call_data=provider_call_data,
        monitor_call_data=monitor_call_data,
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
        transcripts=(
            transcripts
            if transcripts is not None
            else transcript_snapshot(call_execution)
        ),
    )
    return snapshot


def call_snapshot(
    call_execution: CallExecution,
    *,
    recordings_memo: dict[Any, Any] | None = None,
) -> CallExecutionSnapshot:
    """The call's whole result as a call-and-eval rerun keeps it, with who spoke each turn. Not saved: single reruns
    save it, bulk reruns create many at once; each then writes `closed_attempt_metadata` by its id.

    Recording links are omitted when the call's run keeps no recordings.
    """
    strip_recordings, urls = _strip_recordings_if_needed(
        call_execution, recordings_memo
    )
    return _build_call_snapshot(
        call_execution,
        strip_recordings=strip_recordings,
        recording_urls=urls,
    )


# What a grader writes and an eval-only rerun snapshots before it clears.
EVAL_FIELDS = (
    "eval_outputs",
    "call_metadata",
    "provider_call_data",
    "overall_score",
    "tool_outputs",
    "status",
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


_EVAL_ONLY_CLAIM_SKEW_SECONDS = 60
_STAGE_BATCH_SIZE = 500
_CALL_PHASE_STATUSES = (
    CallExecution.CallStatus.PENDING,
    CallExecution.CallStatus.REGISTERED,
    CallExecution.CallStatus.ONGOING,
)
_TERMINAL_CALL_STATUSES = (
    CallExecution.CallStatus.COMPLETED,
    CallExecution.CallStatus.FAILED,
    CallExecution.CallStatus.CANCELLED,
)


def _is_eval_only_rerun_id(value: str | None) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(EVAL_ONLY_RERUN_ID_PREFIX)
        and len(value) > 1
        and value[1].isdigit()
        and value[1:].isalnum()
    )


def new_eval_only_rerun_id(now: Any = None) -> str:
    ts = now if now is not None else timezone.now()
    ms = int(ts.timestamp() * 1000)
    return f"{EVAL_ONLY_RERUN_ID_PREFIX}{ms}{uuid.uuid4().hex[:8]}"


def is_eval_only_coordinator_workflow_id(workflow_id: str | None) -> bool:
    return isinstance(workflow_id, str) and workflow_id.startswith(
        EVAL_ONLY_RERUN_WORKFLOW_ID_PREFIX
    )


def extract_eval_only_child_rerun_id(workflow_id: str | None) -> str | None:
    prefix = f"{RERUN_CALL_EXECUTION_WORKFLOW_ID_PREFIX}-"
    if not isinstance(workflow_id, str) or not workflow_id.startswith(prefix):
        return None
    normalized = _CHILD_RELAUNCH_SUFFIX_RE.sub("", workflow_id)
    suffix = normalized.rsplit("-", 1)[-1]
    return suffix if _is_eval_only_rerun_id(suffix) else None


def extract_eval_only_coordinator_rerun_id(workflow_id: str | None) -> str | None:
    if not is_eval_only_coordinator_workflow_id(workflow_id):
        return None
    assert workflow_id is not None
    suffix = workflow_id.rsplit("-", 1)[-1]
    return suffix if _is_eval_only_rerun_id(suffix) else None


def has_active_eval_only_rerun(
    metadata: Mapping[str, Any] | None,
    *,
    now: Any = None,
) -> bool:
    active_wf = (
        metadata.get("active_rerun_workflow_id")
        if isinstance(metadata, Mapping)
        else None
    )
    return has_active_eval_only_claim(
        metadata, now=now
    ) or is_eval_only_coordinator_workflow_id(active_wf)


def resolve_eval_only_prior_status(
    call_metadata: Mapping[str, Any] | None,
    fallback_status: str | None = None,
) -> str:
    candidates: list[Any] = []
    if isinstance(call_metadata, Mapping):
        candidates.append(call_metadata.get(EVAL_ONLY_PRIOR_STATUS_KEY))
    candidates.append(fallback_status)
    for status in candidates:
        if isinstance(status, str) and status in _TERMINAL_CALL_STATUSES:
            return status
    return str(CallExecution.CallStatus.COMPLETED)


def is_eval_only_child_owner(
    *,
    call_status: str,
    call_metadata: Mapping[str, Any] | None,
    test_execution_status: str,
    test_execution_metadata: Mapping[str, Any] | None,
    child_rerun_id: str | None,
    now: Any = None,
) -> bool:
    """Whether an eval-only child workflow still owns writes on this call."""
    if child_rerun_id is None:
        return True
    if call_status in _CALL_PHASE_STATUSES:
        return False
    if test_execution_status in (
        TestExecution.ExecutionStatus.CANCELLING,
        TestExecution.ExecutionStatus.CANCELLED,
    ):
        return False
    call_meta = call_metadata if isinstance(call_metadata, Mapping) else {}
    if call_meta.get(EVAL_ONLY_RERUN_ID_KEY) != child_rerun_id:
        return False
    exec_meta = (
        test_execution_metadata if isinstance(test_execution_metadata, Mapping) else {}
    )
    active_wf = exec_meta.get("active_rerun_workflow_id")
    if active_wf:
        return extract_eval_only_coordinator_rerun_id(active_wf) == child_rerun_id
    if has_active_eval_only_claim(exec_meta, now=now):
        claim = exec_meta.get(EVAL_ONLY_CLAIM_KEY)
        return isinstance(claim, Mapping) and claim.get("rerun_id") == child_rerun_id
    return False


def clear_eval_only_rerun_stamps(queryset: Any) -> int:
    return int(
        queryset.filter(
            call_metadata__has_any_keys=[
                EVAL_ONLY_RERUN_ID_KEY,
                EVAL_ONLY_PRIOR_STATUS_KEY,
            ]
        ).update(
            call_metadata=RawSQL(
                "call_metadata - %s::text - %s::text",
                [EVAL_ONLY_RERUN_ID_KEY, EVAL_ONLY_PRIOR_STATUS_KEY],
                output_field=JSONField(),
            )
        )
    )


def has_active_eval_only_claim(
    metadata: Mapping[str, Any] | None,
    *,
    now: Any = None,
) -> bool:
    """Whether ``metadata`` carries an unexpired eval-only rerun claim token."""
    if not isinstance(metadata, Mapping):
        return False
    claim = metadata.get(EVAL_ONLY_CLAIM_KEY)
    if not isinstance(claim, Mapping):
        return False
    token = claim.get("token")
    if not isinstance(token, str) or not token:
        return False
    claimed_at = parse_stamp(claim.get("claimed_at"))
    if claimed_at is None:
        return False
    current = now if now is not None else timezone.now()
    age_seconds = (current - claimed_at).total_seconds()
    return -_EVAL_ONLY_CLAIM_SKEW_SECONDS <= age_seconds < EVAL_ONLY_CLAIM_TTL_SECONDS


def has_newer_eval_stamp(metadata: Mapping[str, Any], stamped_at: Any) -> bool:
    if stamped_at is None:
        return False
    staged_at = parse_stamp(metadata.get(EVAL_ONLY_STAGED_AT_KEY))
    if staged_at is not None and staged_at > stamped_at:
        return True
    stamps = metadata.get(EVAL_QUEUED_KEY)
    if not isinstance(stamps, Mapping):
        return False
    for raw_stamp in stamps.values():
        parsed = parse_stamp(raw_stamp)
        if parsed is not None and parsed > stamped_at:
            return True
    return False


def _unverified_result_reason(call_execution: CallExecution) -> str | None:
    """Why the graders would refuse this call's stored result, else ``None``."""
    try:
        from ee.voice.services.result_verification import (
            verify_stored_call_result_for_eval,
        )
    except ImportError:
        return None
    return verify_stored_call_result_for_eval(call_execution)


def stage_eval_only_calls_locked(
    call_executions: Sequence[CallExecution],
    *,
    rerun_eval_ids: list[str],
    replacement: Replacement,
    now: Any = None,
    rerun_id: str | None = None,
) -> tuple[list[str], list[dict[str, str]], dict[str, Any]]:
    """Lock calls, snapshot & keep cleared platform verdicts, and clear slots atomically.

    Caller must hold the enclosing transaction (and parent TestExecution row lock).
    Non-DB per-call preparation errors isolate the failing call; DatabaseError aborts the tx.
    """
    calls = list(call_executions)
    if not calls:
        return [], [], {}

    stamped_at = now if now is not None else timezone.now()
    reread_under_lock(calls)
    cleared = ClearedVerdicts(
        replaced_by=replacement.by,
        replacement_id=replacement.id,
        replaced_at=replacement.at,
    )
    successful_ids: list[str] = []
    failed_reruns: list[dict[str, str]] = []
    snapshots_to_create: list[CallExecutionSnapshot] = []
    calls_to_update: list[CallExecution] = []

    for call_execution in calls:
        # The graders refuse such a call, so clearing it would lose its scores
        # with nothing to replace them.
        unverified_reason = _unverified_result_reason(call_execution)
        if unverified_reason is not None:
            failed_reruns.append(
                {
                    "call_execution_id": str(call_execution.id),
                    "error": unverified_reason,
                }
            )
            continue
        try:
            snapshot = eval_snapshot(call_execution)
            cleared_slots = cleared_on_eval_rerun(call_execution.eval_outputs)
            metadata = copy.deepcopy(call_execution.call_metadata or {})
            metadata["eval_started"] = False
            metadata["eval_completed"] = False
            metadata[EVAL_ONLY_STAGED_AT_KEY] = stamped_at.isoformat()
            stamp_eval_queued(metadata, rerun_eval_ids, now=stamped_at)
            if rerun_id is not None:
                metadata[EVAL_ONLY_RERUN_ID_KEY] = rerun_id
                if call_execution.status in _TERMINAL_CALL_STATUSES:
                    metadata[EVAL_ONLY_PRIOR_STATUS_KEY] = call_execution.status
                else:
                    metadata.pop(EVAL_ONLY_PRIOR_STATUS_KEY, None)
            else:
                metadata.pop(EVAL_ONLY_RERUN_ID_KEY, None)
                metadata.pop(EVAL_ONLY_PRIOR_STATUS_KEY, None)
            cleared.add(call_execution, slots=cleared_slots)
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            copy.Error,
        ) as exc:
            logger.error(
                "eval_only_stage_call_failed",
                call_execution_id=str(call_execution.id),
                error=str(exc),
            )
            failed_reruns.append(
                {"call_execution_id": str(call_execution.id), "error": str(exc)}
            )
            continue
        snapshots_to_create.append(snapshot)
        call_execution.eval_outputs = kept_on_eval_rerun(call_execution.eval_outputs)
        call_execution.call_metadata = metadata
        calls_to_update.append(call_execution)
        successful_ids.append(str(call_execution.id))

    snapshot_ids_by_call: dict[str, Any] = {}
    if snapshots_to_create:
        created = CallExecutionSnapshot.objects.bulk_create(
            snapshots_to_create, batch_size=_STAGE_BATCH_SIZE
        )
        snapshot_ids_by_call = {
            str(snap.call_execution_id): snap.id for snap in created
        }
    cleared.keep()
    if calls_to_update:
        CallExecution.objects.bulk_update(
            calls_to_update,
            ["eval_outputs", "call_metadata"],
            batch_size=_STAGE_BATCH_SIZE,
        )
    return successful_ids, failed_reruns, snapshot_ids_by_call


def _has_newer_kept_attempt(metadata: Mapping[str, Any], stamped_at: Any) -> bool:
    if stamped_at is None:
        return False
    attempts = metadata.get(ATTEMPTS_KEY)
    if not isinstance(attempts, Mapping):
        return False
    for attempt in attempts.values():
        if not isinstance(attempt, Mapping):
            continue
        kept_at = parse_stamp(attempt.get("kept_at"))
        if kept_at is not None and kept_at > stamped_at:
            return True
    return False


def restore_eval_only_rerun_state(
    call_execution_ids,
    dispatch_error_message,
    *,
    snapshot_ids: Mapping[str, Any],
    stamped_at: Any = None,
    rerun_id: str | None = None,
) -> None:
    """Put calls back from this request's eval-only snapshots after dispatch fails or is aborted.

    A slot gets its old row back only while it is as the rerun left it, empty: anything in it now was written since
    (a verdict of a job the dispatch started after all, another request's placeholder) and stays. A call re-staged
    by a newer request, reset for a newer call-and-eval attempt, or back in a call phase is skipped completely so its
    slots and flags are left alone.

    The rows the rerun kept of the verdicts it replaced stay, even for the
    calls put back: the job may have reached Temporal before the error came
    back, and would then grade the calls again.
    """
    with transaction.atomic():
        calls = list(
            CallExecution.objects.select_for_update()
            .filter(id__in=call_execution_ids)
            .order_by("id")
        )
        newer_call_rerun_ids: set[Any] = set()
        if stamped_at is not None and calls:
            newer_call_rerun_ids = set(
                CallExecutionSnapshot.objects.filter(
                    call_execution_id__in=[call.id for call in calls],
                    rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                    snapshot_timestamp__gt=stamped_at,
                ).values_list("call_execution_id", flat=True)
            )
        for call_execution in calls:
            metadata = call_execution.call_metadata
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            if (
                call_execution.status in _CALL_PHASE_STATUSES
                or has_newer_eval_stamp(metadata, stamped_at)
                or call_execution.id in newer_call_rerun_ids
                or _has_newer_kept_attempt(metadata, stamped_at)
                or (
                    rerun_id is not None
                    and metadata.get(EVAL_ONLY_RERUN_ID_KEY) not in (None, rerun_id)
                )
            ):
                continue

            snap_id = snapshot_ids.get(str(call_execution.id))
            snapshot = (
                CallExecutionSnapshot.objects.filter(
                    id=snap_id,
                    call_execution_id=call_execution.id,
                ).first()
                if snap_id is not None
                else None
            )
            outputs = call_execution.eval_outputs
            outputs = dict(outputs) if isinstance(outputs, dict) else {}
            if snapshot:
                for key, row in (snapshot.eval_outputs or {}).items():
                    if not outputs.get(key):
                        outputs[key] = row
            call_execution.eval_outputs = outputs

            # A placeholder's writer set both flags with it; a call with a pending slot is not complete.
            if not any(is_pending_placeholder(row) for row in outputs.values()):
                metadata["eval_started"] = bool(outputs)
                metadata["eval_completed"] = bool(outputs)
            metadata.pop(EVAL_ONLY_RERUN_ID_KEY, None)
            prior_status = metadata.pop(EVAL_ONLY_PRIOR_STATUS_KEY, None)
            metadata["rerun_dispatch_failed"] = dispatch_error_message
            call_execution.call_metadata = metadata
            update_fields = ["eval_outputs", "call_metadata"]
            if call_execution.status == CallExecution.CallStatus.ANALYZING:
                # A terminated eval-only child leaves ANALYZING behind without cleanup.
                snap_status = snapshot.status if snapshot is not None else None
                call_execution.status = resolve_eval_only_prior_status(
                    {EVAL_ONLY_PRIOR_STATUS_KEY: snap_status},
                    fallback_status=prior_status,
                )
                update_fields.append("status")
            call_execution.save(update_fields=update_fields)


def eval_snapshot(call_execution: CallExecution) -> CallExecutionSnapshot:
    """The call's evaluation results as an eval-only rerun keeps them. Not saved.

    Recording links are omitted when the call's run keeps no recordings.
    """
    eval_outputs = call_execution.eval_outputs
    provider_call_data = call_execution.provider_call_data
    tool_outputs = call_execution.tool_outputs
    urls = _snapshot_recording_urls(call_execution)
    if urls and not call_recordings_kept(call_execution):
        eval_outputs = without_recordings(eval_outputs, urls)
        provider_call_data = without_recordings(provider_call_data, urls)
        tool_outputs = without_recordings(tool_outputs, urls)
    return CallExecutionSnapshot(
        call_execution=call_execution,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
        status=call_execution.status,
        eval_outputs=eval_outputs,
        provider_call_data=provider_call_data,
        overall_score=call_execution.overall_score,
        tool_outputs=tool_outputs,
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


def hide_earlier_call_logs(call_ids: Iterable[Any]) -> int:
    """Hide the stored log entries of calls being reset for a rerun, of every source: marked deleted at one time, not
    removed. Entries already hidden keep their mark. Call inside the reset's transaction."""
    now = timezone.now()
    return CallLogEntry.no_workspace_objects.filter(
        call_execution_id__in=list(call_ids)
    ).update(deleted=True, deleted_at=now, updated_at=now)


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
        strip_recordings, urls = _strip_recordings_if_needed(call_execution)
        snapshot = _build_call_snapshot(
            call_execution,
            strip_recordings=strip_recordings,
            recording_urls=urls,
        )
        snapshot.save()
        call_execution.transcripts.all().delete()
        call_execution.chat_messages.all().delete()
        SDKPromptChatSend.objects.filter(call_execution=call_execution).delete()
        from tracer.services.simulation_investigation import retire_call_investigations

        retire_call_investigations([call_execution.id])
        hide_earlier_call_logs([call_execution.id])
        call_execution.reset_to_default(save=False)
        call_execution.call_metadata = closed_attempt_metadata(
            locked.call_metadata,
            call_id=call_execution.id,
            snapshot_id=snapshot.id,
            ending=ending,
            keep_metadata_keys=keep_metadata_keys,
            clear_metadata=clear_metadata,
            strip_recordings=strip_recordings,
            recording_urls=urls,
        )
        call_execution.save()


CLEAR_CALLS_BATCH_SIZE = 500


def _transcript_snapshots_by_call(
    call_executions: Sequence[CallExecution],
    *,
    batch_size: int = CLEAR_CALLS_BATCH_SIZE,
) -> dict[Any, list[dict]]:
    """`transcript_snapshot` for many calls in bounded batch queries: per chunk, one query for the chat calls' timed
    messages and one for the stored transcripts of the calls that have none."""
    call_ids = list(dict.fromkeys(call.id for call in call_executions))
    by_call: dict[Any, list[dict]] = {call_id: [] for call_id in call_ids}
    for start in range(0, len(call_ids), batch_size):
        chunk_ids = call_ids[start : start + batch_size]
        chat_by_call = timed_messages_by_call(chunk_ids)
        need_db_ids: list[Any] = []
        for call_id in chunk_ids:
            chat = chat_by_call.get(call_id)
            if chat:
                by_call[call_id] = chat
            else:
                need_db_ids.append(call_id)
        if not need_db_ids:
            continue
        for row in with_speakers(
            CallTranscript.objects.filter(call_execution_id__in=need_db_ids)
        ).values(
            "call_execution_id",
            "speaker_role",
            "content",
            "start_time_ms",
            "end_time_ms",
            "confidence_score",
            "speaker_name",
            "actor_id",
        ):
            call_id = row.pop("call_execution_id")
            by_call[call_id].append(dict(row))
    return by_call


def clear_calls_for_rerun(
    call_executions: Sequence[CallExecution],
    *,
    keep_metadata_keys: tuple[str, ...] = (),
    clear_metadata: bool = True,
    batch_size: int = CLEAR_CALLS_BATCH_SIZE,
) -> list[CallExecutionSnapshot]:
    """Snapshot and reset many calls for rerun using set-based batched queries.

    Preserves the exact per-call snapshot, transcript/log/investigation cleanup,
    and ``closed_attempt_metadata`` semantics of ``clear_call_for_rerun`` while
    avoiding O(N) per-call locks, savepoints, inserts, deletes, and updates.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    # A call listed twice is still snapshotted and reset once.
    unique: dict[Any, CallExecution] = {}
    for call in call_executions:
        unique.setdefault(call.id, call)
    calls = list(unique.values())
    if not calls:
        return []

    call_ids = sorted(unique)
    from tracer.services.simulation_investigation import retire_call_investigations

    with transaction.atomic():
        locked_metadata: dict[Any, Any] = {}
        for start in range(0, len(call_ids), batch_size):
            chunk_ids = call_ids[start : start + batch_size]
            locked_metadata.update(
                CallExecution.objects.select_for_update()
                .filter(pk__in=chunk_ids)
                .order_by("id")
                .values_list("id", "call_metadata")
            )

        for call in calls:
            if call.id in locked_metadata:
                call.call_metadata = locked_metadata[call.id]

        transcripts_by_call = _transcript_snapshots_by_call(
            calls, batch_size=batch_size
        )
        recordings_memo: dict[Any, Any] = {}
        snapshots: list[CallExecutionSnapshot] = []
        closing: list[
            tuple[CallExecution, Any, dict[str, Any] | None, bool, frozenset[str], Any]
        ] = []

        for call in calls:
            raw_metadata = call.call_metadata
            ending = attempt_end(call)
            strip_recordings, urls = _strip_recordings_if_needed(call, recordings_memo)
            snapshot = _build_call_snapshot(
                call,
                strip_recordings=strip_recordings,
                recording_urls=urls,
                transcripts=transcripts_by_call.get(call.id, []),
            )
            snapshots.append(snapshot)
            closing.append(
                (call, raw_metadata, ending, strip_recordings, urls, snapshot.id)
            )

        CallExecutionSnapshot.objects.bulk_create(snapshots, batch_size=batch_size)

        for start in range(0, len(call_ids), batch_size):
            chunk_ids = call_ids[start : start + batch_size]
            CallTranscript.objects.filter(call_execution_id__in=chunk_ids).delete()
            # The earlier attempt's chat turns, kept in the snapshot: left on the call, the next attempt's turns
            # would be read together with them.
            ChatMessageModel.objects.filter(call_execution_id__in=chunk_ids).delete()
            SDKPromptChatSend.objects.filter(call_execution_id__in=chunk_ids).delete()
            retire_call_investigations(chunk_ids)
            hide_earlier_call_logs(chunk_ids)

        now = timezone.now()
        for call, raw_metadata, ending, strip_recordings, urls, snapshot_id in closing:
            call.reset_to_default(save=False)
            call.call_metadata = closed_attempt_metadata(
                raw_metadata,
                call_id=call.id,
                snapshot_id=snapshot_id,
                ending=ending,
                keep_metadata_keys=keep_metadata_keys,
                clear_metadata=clear_metadata,
                strip_recordings=strip_recordings,
                recording_urls=urls,
            )
            call.updated_at = now

        update_fields = list(
            dict.fromkeys([*CallExecution.RESET_FIELDS, "call_metadata", "updated_at"])
        )
        CallExecution.objects.bulk_update(calls, update_fields, batch_size=batch_size)

    return snapshots
