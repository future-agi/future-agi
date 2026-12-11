import json
from collections.abc import Iterable, Mapping
from typing import Any

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.models import CallExecution
from simulate.models.test_execution import CallExecutionSnapshot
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
) -> tuple[bool, frozenset[str]]:
    """Whether recording links must be omitted from rerun state for
    ``call_execution``, and the call's recording URL keys to strip."""
    urls = _snapshot_recording_urls(call_execution)
    if not _has_recording_data(call_execution, urls):
        return False, frozenset()
    if call_recordings_kept(call_execution):
        return False, frozenset()
    return True, urls


def _build_call_snapshot(
    call_execution: CallExecution,
    *,
    strip_recordings: bool,
    recording_urls: frozenset[str],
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
        transcripts=transcript_snapshot(call_execution),
    )
    return snapshot


def call_snapshot(call_execution: CallExecution) -> CallExecutionSnapshot:
    """The call's whole result as a call-and-eval rerun keeps it, with who spoke each turn. Not saved: single reruns
    save it, bulk reruns create many at once; each then writes `closed_attempt_metadata` by its id.

    Recording links are omitted when the call's run keeps no recordings.
    """
    strip_recordings, urls = _strip_recordings_if_needed(call_execution)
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
