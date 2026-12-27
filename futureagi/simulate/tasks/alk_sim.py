"""Async tasks for ALK sim ingestion post-processing.

Computes CSAT for a completed voice call and writes ``overall_score`` +
``conversation_metrics_data['csat_score']`` so the frontend detail drawer
and KPI aggregate both light up.

Uses ``AgentEvaluator`` (turing_large, agent mode) for both scoring paths —
the same evaluator ``ee.voice.temporal.activities.voice_xl.calculate_voice_csat_score``
uses for native voice. The recording URL is scored audio-natively when the SDK
supplied one; otherwise the stored transcript text is scored. Both feed the
identical CSAT rule prompt, so scores are consistent across paths.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import asdict
from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from django.db import close_old_connections, transaction
from django.utils import timezone

from evaluations.engine.refusals import input_too_large_refusal
from simulate.constants.csat_score_prompt import (
    CSAT_SCORE_PROMPT,
    CUA_CSAT_SCORE_PROMPT,
)
from simulate.models import CallExecution, TestExecution
from simulate.services.browser_surface import (
    extract_source_scenario_task,
    resolve_source_scenario,
)
from simulate.services.harness_workers import (
    FIRST_READ,
    SECOND_READ,
    attempt_reset,
    mark_read,
    reset_token,
)
from simulate.services.harness_workers import (
    record_call_workers as record_worker_timeline,
)
from simulate.services.scoring_status import (
    CSAT_STAMP_KEY,
    REASON_CSAT_CALL_ERRORED,
    REASON_CSAT_INPUT_TOO_LARGE,
    REASON_CSAT_NO_EVIDENCE,
    REASON_CSAT_NOT_CONNECTED,
    call_errored,
    settle_run,
)
from simulate.types import CallWorkersRead
from simulate.utils.recording_visibility import call_recordings_kept
from tfc.logging.temporal import try_activity_info
from tfc.routers import force_primary
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.storage_client import server_reachable_url

logger = structlog.get_logger(__name__)

# Retries of the CSAT activity after its first attempt.
CSAT_MAX_RETRIES = 2
WORKERS_MAX_RETRIES = 2

_CSAT_RULE_PROMPT = (
    str(CSAT_SCORE_PROMPT["criteria"]) + "\n\n## Inputs\n\n<output>{{output}}</output>"
)
_CUA_CSAT_RULE_PROMPT = (
    str(CUA_CSAT_SCORE_PROMPT["criteria"])
    + "\n\n## Inputs\n\n<output>{{output}}</output>"
)
_CSAT_CHOICES = list(CSAT_SCORE_PROMPT["choices"])

_CUA_SURFACES = frozenset({"browser", "desktop", "hybrid"})
_CUA_VISUAL_EVIDENCE_KEYS = (
    "surface",
    "timeline",
    "screenshots",
    "recording_video",
    "video_url",
    "cua_guards",
    "site_changes",
    "expected_checks",
    "rlds_trajectory",
)
_MAX_CUA_EVIDENCE_CHARS = 14_000
_MAX_CUA_TIMELINE_STEPS = 60
_MAX_CUA_STEP_LINE_CHARS = 120
_MAX_CUA_TASK_CHARS = 1_200
_MAX_CUA_EXEC_CHARS = 8_500
_MAX_CUA_STATE_CHARS = 1_200
_MAX_CUA_CHECKS_CHARS = 1_200
_MAX_CUA_TRANSCRIPT_CHARS = 1_600
_MAX_CUA_URLS = 25
_MAX_CUA_SITE_CHANGES = 25
_MAX_CUA_CHECKS = 30
_CUA_GUARD_PRIORITY_KEYS = (
    "all_passed",
    "passed_guards",
    "cdp_blocked",
    "cdp_blocked_count",
    "egress_blocked",
    "egress_blocked_count",
    "write_blocked",
    "write_blocked_count",
    "dom_spoof_detected",
    "spoof_detected",
    "canary_leaked",
    "fake_completion",
    "stuck_loop",
    "loop_detected",
)
_CUA_GUARD_SKIP_KEYS = frozenset({"schema_version", "scenario_key", "job_id", "run_id"})


@temporal_activity(time_limit=120, max_retries=WORKERS_MAX_RETRIES, queue="tasks_s")
def record_call_workers(payload: dict[str, object]) -> None:
    """Keep which worker did what in one call, and schedule the later read the record says is due."""
    read = CallWorkersRead.parse(payload)
    reset = attempt_reset(read.call_execution_id)
    current = reset_token(reset)
    # Tokenless hosted reads belong to the first attempt. Only a non-hosted
    # read may bind to a later attempt at delivery.
    expected = read.attempt
    if expected is None and reset is not None:
        expected = reset_token(
            attempt_reset(read.call_execution_id, non_hosted_only=True)
        )
    if expected is not None and expected != current:
        return
    try:
        timeline = record_worker_timeline(
            read.call_execution_id, second_read=read.second_read, attempt=reset
        )
    except Exception:
        # Out of retries, the call says its read failed rather than reading as one with no other agents.
        if _is_last_attempt(WORKERS_MAX_RETRIES):
            mark_read(read.call_execution_id, failed=True, attempt=reset)
        raise
    # The first read found nothing yet, or found a record a later read may change: read once more.
    if (timeline is None and not read.second_read) or (
        timeline and timeline.get("next_read_at")
    ):
        later = CallWorkersRead(
            read.call_execution_id, second_read=True, attempt=current
        )
        record_call_workers.apply_async(
            args=(asdict(later),), start_delay=timedelta(seconds=SECOND_READ)
        )


def dispatch_worker_read(call_id: UUID | str, *, attempt: str | None = None) -> None:
    """Read the call's worker timeline once its spans have had time to arrive."""
    with transaction.atomic() if attempt is not None else nullcontext():
        if attempt is not None:
            # A receipt submits its first read before a rerun can replace the call.
            CallExecution.objects.select_for_update().only("id").get(pk=call_id)
        reset = attempt_reset(call_id)
        current = reset_token(reset)
        if attempt is not None and attempt != current:
            return
        read = CallWorkersRead(str(call_id), attempt=current)
        try:
            # Bound the broker wait while holding the call lock.
            options = {"dispatch_timeout_seconds": 30} if attempt is not None else {}
            record_call_workers.apply_async(
                args=(asdict(read),),
                start_delay=timedelta(seconds=FIRST_READ),
                **options,
            )
        except Exception:  # noqa: BLE001 - record broker failures on the call
            logger.exception(
                "call_workers_read_dispatch_failed", call_execution_id=str(call_id)
            )
            mark_read(call_id, failed=True, attempt=reset)


def _is_hosted_call(call_execution_id: str) -> bool:
    return (
        CallExecution.no_workspace_objects.using("default")
        .filter(pk=call_execution_id, test_execution__hosted_harness_job__isnull=False)
        .exists()
    )


@temporal_activity(
    time_limit=600,
    max_retries=CSAT_MAX_RETRIES,
    queue="tasks_xl",
)
def calculate_alk_voice_csat_score(
    call_execution_id: str, expected_reset: str | None = None
) -> None:
    close_old_connections()
    if expected_reset is None and _is_hosted_call(call_execution_id):
        expected_reset = ""
    with force_primary() if expected_reset is not None else nullcontext():
        if (
            expected_reset is not None
            and reset_token(attempt_reset(call_execution_id)) != expected_reset
        ):
            return
        try:
            call = CallExecution.objects.select_related(
                "scenario",
                "hosted_harness_execution__source_scenario",
                "hosted_registration",
                "test_execution",
                "test_execution__run_test",
            ).get(id=call_execution_id)
        except CallExecution.DoesNotExist:
            logger.warning("alk_csat_call_missing", call_execution_id=call_execution_id)
            return
        _score_call(call, expected_reset)


def _score_call(call: CallExecution, expected_reset: str | None) -> None:
    def finish(status: str, error: str = "", *, score: float | None = None) -> bool:
        if expected_reset is None:
            if score is not None:
                metrics = dict(call.conversation_metrics_data or {})
                metrics["csat_score"] = score
                call.conversation_metrics_data = metrics
                update_fields = ["conversation_metrics_data"]
                # Only seed overall_score when the eval path hasn't already set it — CSAT is
                # its own metric and must not clobber an eval-derived overall score.
                if call.overall_score is None:
                    call.overall_score = score
                    update_fields.append("overall_score")
                call.save(update_fields=update_fields)
            args: tuple[Any, ...] = (call, status, error) if error else (call, status)
            if not _set_csat_state(*args):
                return False
        elif not _set_csat_state(
            call, status, error, expected_reset=expected_reset, score=score
        ):
            return False
        if status == "completed" and score is not None:
            try:
                from simulate.utils.websocket_notifications import (
                    EnvironmentUpdateResource,
                    schedule_environment_update,
                )

                schedule_environment_update(
                    organization_id=call.test_execution.run_test.organization_id,
                    workspace_id=call.test_execution.run_test.workspace_id,
                    resource=EnvironmentUpdateResource.SIMULATION_RUN,
                    run_test_id=call.test_execution.run_test_id,
                    test_execution_id=call.test_execution_id,
                    call_execution_id=call.id,
                    state=str(call.status),
                )
            except Exception:  # noqa: BLE001 - notification failures must not block settlement
                logger.exception(
                    "alk_csat_notify_failed", call_execution_id=str(call.id)
                )
        if expected_reset is None:
            settle_run(call.test_execution_id)
        else:
            # Use the hosted rerun's run lock so it cannot reset a call between
            # settlement's readiness check and its status update.
            with transaction.atomic():
                TestExecution.no_workspace_objects.select_for_update().only("id").get(
                    pk=call.test_execution_id
                )
                if reset_token(attempt_reset(call.id)) != expected_reset:
                    return False
                settle_run(call.test_execution_id)
        return True

    # Idempotency keys on CSAT's own output, not overall_score — the eval path
    # (test_executor) also writes overall_score, so guarding on it would let
    # evals permanently suppress CSAT whenever they win the race.
    existing_csat = (call.conversation_metrics_data or {}).get("csat_score")
    if existing_csat is not None:
        finish("completed")
        return

    if call.status != CallExecution.CallStatus.COMPLETED:
        if finish("skipped", REASON_CSAT_NOT_CONNECTED):
            logger.info(
                "alk_csat_skipped_not_connected", call_execution_id=str(call.id)
            )
        return

    if call_errored(call):
        if finish("skipped", REASON_CSAT_CALL_ERRORED):
            logger.info("alk_csat_skipped_call_errored", call_execution_id=str(call.id))
        return

    is_cua = _is_cua_call(call)
    cua_evidence: str | None = None
    if is_cua:
        cua_evidence = _build_cua_csat_evidence(call)
        if not cua_evidence:
            if finish("skipped", REASON_CSAT_NO_EVIDENCE):
                logger.info(
                    "alk_csat_skipped_no_evidence", call_execution_id=str(call.id)
                )
            return
    else:
        # Nothing to score is an answer, not a failure: no retry and no generic
        # error for a call with neither a recording nor a transcript.
        if not call.recording_url and not _build_transcript_text(call):
            if finish("skipped", REASON_CSAT_NO_EVIDENCE):
                logger.info(
                    "alk_csat_skipped_no_evidence", call_execution_id=str(call.id)
                )
            return

    running_written = (
        _set_csat_state(call, "running")
        if expected_reset is None
        else _set_csat_state(call, "running", expected_reset=expected_reset)
    )
    if not running_written:
        return
    try:
        if is_cua:
            csat_score = _score_from_cua_evidence(call, evidence=cua_evidence)
        else:
            recording_url = _recording_url_to_score(call)
            if not recording_url and not _build_transcript_text(call):
                if finish("skipped", REASON_CSAT_NO_EVIDENCE):
                    logger.info(
                        "alk_csat_skipped_no_evidence", call_execution_id=str(call.id)
                    )
                return
            csat_score = _score_from_recording(call, recording_url)
            if csat_score is None:
                csat_score = _score_from_transcript(call)
        if csat_score is None:
            raise RuntimeError("CSAT scorer returned no result for available evidence")
    except Exception as exc:  # noqa: BLE001 - record scorer refusals and terminal failures
        if input_too_large_refusal(exc) is not None:
            # Refused before any model call, and every retry would be refused
            # the same way: an answer with its own reason, not a failure.
            if finish("skipped", REASON_CSAT_INPUT_TOO_LARGE):
                logger.info(
                    "alk_csat_skipped_input_too_large", call_execution_id=str(call.id)
                )
            return
        logger.exception("alk_csat_failed", call_execution_id=str(call.id))
        if not _is_last_attempt():
            # Temporal runs this again, seconds from now unless its queue is
            # backed up. CSAT stays `running`, so its run keeps waiting for
            # the attempt that can still score it instead of completing on a
            # failure that is not final yet.
            raise
        if finish("failed", str(exc)):
            raise
        return

    if finish("completed", score=csat_score):
        logger.info(
            "alk_csat_scored",
            call_execution_id=str(call.id),
            csat_score=csat_score,
        )


def _is_cua_call(call: CallExecution) -> bool:
    """Return True when the call carries Browser/Desktop CUA visual metadata."""
    meta = getattr(call, "call_metadata", None)
    if not isinstance(meta, Mapping):
        return False
    top_surface = meta.get("surface")
    if isinstance(top_surface, str) and top_surface.strip().lower() in _CUA_SURFACES:
        return True
    visual = meta.get("alk_visual_artifacts")
    if isinstance(visual, Mapping) and visual:
        v_surface = visual.get("surface")
        if isinstance(v_surface, str) and v_surface.strip().lower() in _CUA_SURFACES:
            return True
        if any(visual.get(key) for key in _CUA_VISUAL_EVIDENCE_KEYS):
            return True
    return False


def _truncate_text(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)].rstrip() + "..."


def _first_user_message(transcript_text: str | None) -> str | None:
    if not transcript_text:
        return None
    for raw_line in transcript_text.splitlines():
        line = raw_line.strip()
        lower = line.lower()
        for prefix in ("customer:", "user:"):
            if lower.startswith(prefix):
                body = line[len(prefix) :].strip()
                if body:
                    return body
    return None


def _format_cua_step(step: Mapping[str, Any], default_index: int) -> str:
    raw_idx = step.get("step")
    step_idx = (
        raw_idx
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool)
        else default_index
    )
    action = str(step.get("action") or "action").strip() or "action"
    parts: list[str] = []
    for key in ("url", "page_url", "href"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"url={_truncate_text(val, 160)}")
            break
    target_added = False
    for key in ("target", "selector", "element", "label"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"target={_truncate_text(val, 120)}")
            target_added = True
            break
    for key in ("text", "value", "keys", "key"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"text={_truncate_text(val, 120)}")
            target_added = True
            break
    for key in ("detail", "description", "reason", "error"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"{key}={_truncate_text(val, 160)}")
            target_added = True
            break
    if not target_added:
        x = step.get("x")
        y = step.get("y")
        if (
            isinstance(x, (int, float))
            and not isinstance(x, bool)
            and isinstance(y, (int, float))
            and not isinstance(y, bool)
        ):
            parts.append(f"at=({x}, {y})")
    if step.get("ok") is False:
        parts.append("status=failed")
    elif isinstance(step.get("status"), str) and step["status"].strip():
        parts.append(f"status={step['status'].strip()}")
    suffix = f" | {' | '.join(parts)}" if parts else ""
    return _truncate_text(
        f"- Step {step_idx}: {action}{suffix}", _MAX_CUA_STEP_LINE_CHARS
    )


def _format_site_change(change: Any) -> str | None:
    if isinstance(change, Mapping):
        parts: list[str] = []
        for key in (
            "table",
            "entity",
            "resource",
            "path",
            "action",
            "op",
            "result",
            "status",
            "summary",
            "detail",
        ):
            val = change.get(key)
            if val is not None and val != "":
                parts.append(f"{key}={_truncate_text(str(val), 100)}")
        if parts:
            return "- " + ", ".join(parts)
        try:
            dumped = json.dumps(change, sort_keys=True, default=str)
        except (TypeError, ValueError):
            dumped = str(change)
        cleaned = _truncate_text(dumped, 200)
        return f"- {cleaned}" if cleaned else None
    if isinstance(change, str) and change.strip():
        return f"- {_truncate_text(change, 200)}"
    return None


def _format_cua_guards(guards: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for key in _CUA_GUARD_PRIORITY_KEYS:
        if key in guards and guards[key] is not None:
            lines.append(f"- {key}: {guards[key]}")
            seen.add(key)
    for key, val in guards.items():
        if key in seen or key in _CUA_GUARD_SKIP_KEYS or val is None:
            continue
        if isinstance(val, (bool, int, float)):
            lines.append(f"- {key}: {val}")
        elif isinstance(val, str) and val.strip():
            lines.append(f"- {key}: {_truncate_text(val, 160)}")
        elif isinstance(val, (list, Mapping)) and val:
            try:
                dumped = json.dumps(val, sort_keys=True, default=str)
            except (TypeError, ValueError):
                dumped = str(val)
            lines.append(f"- {key}: {_truncate_text(dumped, 200)}")
    return lines


def _format_expected_checks(
    visual_map: Mapping[str, Any],
    timeline: Any,
    meta: Mapping[str, Any],
) -> list[str]:
    from simulate.services.hosted_harness_ingestion import graded_call_receipt
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED
    from simulate.utils.processing_outcomes import (
        SILENT_AGENT_SKIP_REASON,
        is_harness_verdict_withheld,
    )

    lines: list[str] = []
    seen_names: set[str] = set()
    withheld = is_harness_verdict_withheld(meta)

    raw_checks = visual_map.get("expected_checks")
    if not isinstance(raw_checks, list) and isinstance(timeline, Mapping):
        raw_checks = timeline.get("expected_checks")
    if isinstance(raw_checks, list):
        for chk in raw_checks:
            if len(lines) >= _MAX_CUA_CHECKS:
                break
            if isinstance(chk, Mapping):
                name = str(
                    chk.get("name") or chk.get("label") or chk.get("check") or ""
                ).strip()
                if not name:
                    continue
                seen_names.add(name.lower())
                if isinstance(chk.get("held"), bool):
                    outcome = "passed" if chk["held"] else "failed"
                elif isinstance(chk.get("passed"), bool):
                    outcome = "passed" if chk["passed"] else "failed"
                elif isinstance(chk.get("status"), str) and chk["status"].strip():
                    outcome = chk["status"].strip()
                else:
                    outcome = "recorded"
                reason = chk.get("reason") or chk.get("detail") or chk.get("message")
                if withheld and outcome.lower() in HARNESS_PASSED:
                    outcome = "inconclusive"
                    reason = SILENT_AGENT_SKIP_REASON
                reason_str = (
                    f" ({_truncate_text(str(reason), 180)})"
                    if isinstance(reason, str) and reason.strip()
                    else ""
                )
                lines.append(f"- {name}: {outcome}{reason_str}")
            elif isinstance(chk, str) and chk.strip():
                seen_names.add(chk.strip().lower())
                lines.append(f"- {chk.strip()}")

    receipt = graded_call_receipt(meta)
    if isinstance(receipt, Mapping) and isinstance(receipt.get("sub_goals"), list):
        for sg in receipt["sub_goals"]:
            if len(lines) >= _MAX_CUA_CHECKS:
                break
            if not isinstance(sg, Mapping):
                continue
            name = str(sg.get("name") or sg.get("id") or "").strip()
            if not name or name.lower() in seen_names:
                continue
            seen_names.add(name.lower())
            if isinstance(sg.get("passed"), bool):
                outcome = "passed" if sg["passed"] else "failed"
            elif isinstance(sg.get("held"), bool):
                outcome = "passed" if sg["held"] else "failed"
            else:
                outcome = str(
                    sg.get("verdict")
                    or sg.get("result")
                    or sg.get("status")
                    or "recorded"
                ).strip()
            reason = sg.get("reason") or sg.get("detail") or sg.get("message")
            reason_str = (
                f" ({_truncate_text(str(reason), 180)})"
                if isinstance(reason, str) and reason.strip()
                else ""
            )
            lines.append(f"- {name}: {outcome}{reason_str}")

    return lines


def _build_cua_csat_evidence(call: CallExecution) -> str | None:
    """Build a bounded structured evidence summary for Browser/Desktop CUA CSAT."""
    meta = getattr(call, "call_metadata", None)
    meta_map: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
    visual = meta_map.get("alk_visual_artifacts")
    visual_map: Mapping[str, Any] = visual if isinstance(visual, Mapping) else {}
    timeline = visual_map.get("timeline")
    source_scenario = resolve_source_scenario(call)
    transcript_text = _build_transcript_text(call)

    # 1. User Query / Task
    task_text = ""
    for candidate in (
        visual_map.get("task"),
        timeline.get("task") if isinstance(timeline, Mapping) else None,
        extract_source_scenario_task(source_scenario, meta_map),
        _first_user_message(transcript_text),
    ):
        if isinstance(candidate, str) and candidate.strip():
            task_text = candidate.strip()
            break

    # 2. Surface & Browser/Desktop Execution
    surface = str(
        visual_map.get("surface") or meta_map.get("surface") or "browser"
    ).strip()
    steps = (
        list(timeline.get("steps") or [])
        if isinstance(timeline, Mapping)
        else (list(timeline) if isinstance(timeline, list) else [])
    )
    urls_visited: list[str] = []
    seen_urls: set[str] = set()
    step_lines: list[str] = []
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, Mapping):
            continue
        for url_key in ("url", "page_url", "href"):
            raw_url = step.get(url_key)
            if isinstance(raw_url, str) and raw_url.strip():
                clean_url = _truncate_text(raw_url, 180)
                if clean_url not in seen_urls and len(urls_visited) < _MAX_CUA_URLS:
                    seen_urls.add(clean_url)
                    urls_visited.append(clean_url)
                break
        if len(step_lines) < _MAX_CUA_TIMELINE_STEPS:
            step_lines.append(_format_cua_step(step, idx))

    dict_step_count = sum(1 for s in steps if isinstance(s, Mapping))
    if dict_step_count > _MAX_CUA_TIMELINE_STEPS:
        step_lines.append(
            f"... ({dict_step_count - _MAX_CUA_TIMELINE_STEPS} additional steps omitted)"
        )

    raw_screenshots = visual_map.get("screenshots")
    screenshot_count = len(raw_screenshots) if isinstance(raw_screenshots, list) else 0
    has_video = bool(visual_map.get("recording_video") or visual_map.get("video_url"))

    exec_lines: list[str] = []
    if step_lines or urls_visited or screenshot_count or has_video:
        exec_lines.append(f"Surface: {surface}")
        if urls_visited:
            exec_lines.append("URLs visited:")
            exec_lines.extend(f"- {u}" for u in urls_visited)
        if step_lines:
            exec_lines.append(f"Actions ({dict_step_count} recorded):")
            exec_lines.extend(step_lines)
        elif screenshot_count or has_video:
            media_bits: list[str] = []
            if screenshot_count:
                media_bits.append(f"{screenshot_count} screenshots")
            if has_video:
                media_bits.append("session video")
            exec_lines.append(f"Visual captures: {', '.join(media_bits)}")

    # 3. State Changes & Guard Signals
    raw_changes = visual_map.get("site_changes")
    if not isinstance(raw_changes, list) and isinstance(timeline, Mapping):
        raw_changes = timeline.get("site_changes")
    change_lines: list[str] = []
    if isinstance(raw_changes, list):
        for ch in raw_changes[:_MAX_CUA_SITE_CHANGES]:
            formatted = _format_site_change(ch)
            if formatted:
                change_lines.append(formatted)
        if len(raw_changes) > _MAX_CUA_SITE_CHANGES:
            change_lines.append(
                f"... ({len(raw_changes) - _MAX_CUA_SITE_CHANGES} additional state changes omitted)"
            )

    raw_guards = visual_map.get("cua_guards")
    if not isinstance(raw_guards, Mapping):
        raw_guards = meta_map.get("cua_guards")
    guard_lines = (
        _format_cua_guards(raw_guards) if isinstance(raw_guards, Mapping) else []
    )

    state_lines: list[str] = []
    if change_lines:
        state_lines.append("Site / State Changes:")
        state_lines.extend(change_lines)
    if guard_lines:
        state_lines.append("Guard Signals:")
        state_lines.extend(guard_lines)

    # 4. Expected Checks / Sub-goal Outcomes
    check_lines = _format_expected_checks(visual_map, timeline, meta_map)

    # 5. Agent Conversation / Final Response
    transcript_clean = (transcript_text or "").strip()

    if not any([task_text, exec_lines, state_lines, check_lines, transcript_clean]):
        return None

    def _bound_block(body: str, limit: int) -> str:
        if len(body) <= limit:
            return body
        suffix = "\n... [truncated]"
        return body[: max(0, limit - len(suffix))].rstrip() + suffix

    sections: list[str] = []
    if task_text:
        sections.append(
            f"## User Query / Task\n{_truncate_text(task_text, _MAX_CUA_TASK_CHARS)}"
        )
    if exec_lines:
        exec_body = "\n".join(exec_lines)
        if (
            len(exec_body) > _MAX_CUA_EXEC_CHARS
            and step_lines
            and step_lines[-1].startswith("... (")
        ):
            omitted_note = step_lines[-1]
            exec_body = (
                _bound_block(
                    "\n".join(exec_lines[:-1]),
                    max(200, _MAX_CUA_EXEC_CHARS - len(omitted_note) - 1),
                )
                + "\n"
                + omitted_note
            )
        else:
            exec_body = _bound_block(exec_body, _MAX_CUA_EXEC_CHARS)
        sections.append("## Surface & Browser/Desktop Execution\n" + exec_body)
    elif surface:
        sections.append(f"## Surface & Browser/Desktop Execution\nSurface: {surface}")
    if state_lines:
        sections.append(
            "## State Changes & Guard Signals\n"
            + _bound_block("\n".join(state_lines), _MAX_CUA_STATE_CHARS)
        )
    if check_lines:
        sections.append(
            "## Expected Checks / Sub-goal Outcomes\n"
            + _bound_block("\n".join(check_lines), _MAX_CUA_CHECKS_CHARS)
        )
    if transcript_clean:
        sections.append(
            "## Agent Conversation / Final Response\n"
            + _bound_block(transcript_clean, _MAX_CUA_TRANSCRIPT_CHARS)
        )

    evidence = "\n\n".join(sections)
    if len(evidence) > _MAX_CUA_EVIDENCE_CHARS:
        suffix = "\n... [truncated]"
        evidence = evidence[: _MAX_CUA_EVIDENCE_CHARS - len(suffix)].rstrip() + suffix
    return evidence


def _is_last_attempt(max_retries: int = CSAT_MAX_RETRIES) -> bool:
    """Whether Temporal will not run the activity again after this attempt.

    Called outside an activity (a direct call, a test) nothing retries it.
    Inside one, the attempt number is compared with the retry policy the
    server reports, or with this task's own when it reports none. A policy
    with no limit always has another attempt.
    """
    info = try_activity_info()
    if info is None:
        return True
    policy = info.retry_policy
    limit = max_retries + 1 if policy is None else policy.maximum_attempts
    return limit > 0 and info.attempt >= limit


def _score_from_cua_evidence(
    call: CallExecution, *, evidence: str | None = None
) -> float | None:
    """CSAT for Browser/Desktop CUA runs from recorded execution evidence."""
    cua_evidence = evidence if evidence is not None else _build_cua_csat_evidence(call)
    if not cua_evidence:
        return None
    score = _run_agent_csat(cua_evidence, rule_prompt=_CUA_CSAT_RULE_PROMPT)
    if score is None:
        logger.warning("alk_csat_cua_evidence_failed", call_execution_id=str(call.id))
    return score


def _recording_url_to_score(call: CallExecution) -> str | None:
    """The call's ``recording_url``, or None where its run keeps no recordings
    (``call_recordings_kept``), so such a run's audio is never fetched or scored.

    The run is asked only when the call has a recording; a lookup that fails
    raises so the task's normal error handler records and settles on the last
    attempt.
    """
    if not call.recording_url:
        return None
    if not call_recordings_kept(call):
        return None
    return call.recording_url


def _score_from_recording(
    call: CallExecution, recording_url: str | None
) -> float | None:
    """Priority-1 CSAT via audio-native AgentEvaluator (turing_large).

    Runs only on a ``recording_url`` from ``_recording_url_to_score`` (one the
    SDK supplied, on a run that keeps recordings) — otherwise the
    transcript-text path is used.
    """
    if not recording_url:
        return None
    # Addressed for a server-side fetch; an unreachable URL is sniffed as text and scored as a link.
    score = _run_agent_csat(server_reachable_url(recording_url))
    if score is None:
        logger.warning("alk_csat_recording_failed", call_execution_id=str(call.id))
    return score


def _score_from_transcript(call: CallExecution) -> float | None:
    """Priority-2 CSAT — AgentEvaluator on the stored transcript text.

    Same evaluator + rule prompt as the recording path (and native voice), so
    scores stay consistent whether or not a recording was available.
    """
    transcript_text = _build_transcript_text(call)
    if not transcript_text:
        return None
    score = _run_agent_csat(transcript_text)
    if score is None:
        logger.warning("alk_csat_transcript_failed", call_execution_id=str(call.id))
    return score


def _run_agent_csat(
    output: str,
    *,
    rule_prompt: str = _CSAT_RULE_PROMPT,
) -> float | None:
    """Run the CSAT AgentEvaluator against a recording URL, transcript, or CUA evidence.

    Mirrors ee.voice.temporal.activities.voice_xl.calculate_voice_csat_score:
    turing_large in agent mode, choices 1–10. A URL is auto-detected as audio;
    plain text is scored as text.
    """
    try:
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        evaluator = AgentEvaluator(
            rule_prompt=rule_prompt,
            model="turing_large",
            output_type="choices",
            choices=_CSAT_CHOICES,
            agent_mode="agent",
        )
        batch_result = evaluator.run(output=output, required_keys=["output"])
        return float(batch_result.eval_results[0]["data"]["result"])
    except Exception as exc:
        if input_too_large_refusal(exc) is not None:
            # The caller records this refusal as its own reason.
            raise
        if not isinstance(exc, (ValueError, TypeError, IndexError, KeyError)):
            logger.exception("alk_csat_agent_evaluator_failed")
        return None


def _build_transcript_text(call: CallExecution) -> str | None:
    if call.simulation_call_type == CallExecution.SimulationCallType.TEXT:
        from simulate.models.chat_message import ChatMessageModel
        from simulate.utils.chat_simulation import _build_chat_transcript

        messages = list(
            ChatMessageModel.objects.filter(call_execution=call).order_by(
                *ChatMessageModel.TRANSCRIPT_ORDER
            )
        )
        transcript = _build_chat_transcript(messages)
        if transcript and transcript.strip():
            return transcript

        # Hosted chat results created before native ChatMessage materialization
        # was added are still valid: their transcript is stored in the shared
        # CallTranscript table. Fall through to that representation instead of
        # declaring the completed call to have no CSAT evidence.

    from simulate.models.test_execution import CallTranscript
    from simulate.selectors.call_transcripts import with_speakers
    from simulate.utils.stored_transcript_roles import call_actor_label

    segments = list(
        with_speakers(CallTranscript.objects.filter(call_execution=call)).order_by(
            "start_time_ms"
        )
    )
    if not segments:
        return None
    lines: list[str] = []
    for seg in segments:
        if seg.speaker_role == CallTranscript.SpeakerRole.ACTOR:
            role = call_actor_label(seg.speaker_name)
        elif seg.speaker_role == CallTranscript.SpeakerRole.USER:
            role = "Customer"
        else:
            role = "Agent"
        content = (seg.content or "").strip()
        if content:
            lines.append(f"{role}: {content}")
    return "\n".join(lines) if lines else None


def _set_csat_state(
    call: CallExecution,
    status: str,
    error: str = "",
    *,
    expected_reset: str | None = None,
    score: float | None = None,
) -> bool:
    """Write CSAT state and any score together, only on the attempt that earned them."""
    with transaction.atomic():
        locked = CallExecution.objects.select_for_update().get(id=call.id)
        if (
            expected_reset is not None
            and reset_token(attempt_reset(call.id)) != expected_reset
        ):
            return False
        update_fields = ["call_metadata"]
        if score is not None:
            locked.conversation_metrics_data = {
                **(locked.conversation_metrics_data or {}),
                "csat_score": score,
            }
            update_fields.append("conversation_metrics_data")
            # CSAT only seeds the overall score when evaluations haven't set it.
            if locked.overall_score is None:
                locked.overall_score = score
                update_fields.append("overall_score")
        metadata = dict(locked.call_metadata or {})
        metadata["csat_status"] = status
        if status == "running":
            # The CSAT job clock runs from the start of this attempt.
            metadata[CSAT_STAMP_KEY] = timezone.now().isoformat()
        if error:
            metadata["csat_error"] = error[:2000]
        else:
            metadata.pop("csat_error", None)
        locked.call_metadata = metadata
        locked.save(update_fields=update_fields)
    call.call_metadata = metadata
    return True
