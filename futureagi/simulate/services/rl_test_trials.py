"""Blind test evaluation, ``policy_only``: play each (test task, trial) of an evaluation as its own RL session.

A server-driven copy of what a Path A trainer does: open a session, ``/create`` the task, read
the prompt and the tools in OpenAI's format, and call the checkpoint for each turn, relaying
its tool calls to the session's sandbox and its replies to the customer through the speech
tool, until the terminal tool returns the graded reward. Every relayed call is recorded on the
session as a trainer's is (``rl_sessions.record_call``), so moves, reward and the one episode
charge land exactly as on train. The loop runs here, never in a sandbox, and the checkpoint's
key never enters one.

* One session per trial (``RlSession`` holds one episode), opened with the evaluation's starting
  key, so the sweep's key and unlock checks stop it as they stop a trainer's.
* At most ``RL_TEST_EVALUATION_PARALLELISM`` trials at once; a full organization is waited out.
* Charging: once when the terminal call finishes the episode, whatever the sandbox's
  answer says about grading or failure, and never on an infra fault the server sees
  (``_PlatformFault``), which never reaches a terminal call that finishes. So a checkpoint
  fault after the customer spoke still ends the episode with its terminal call and charges.
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import requests
import structlog
import urllib3.exceptions
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import (
    HostedHarnessSecret,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
)
from simulate.services import rl_sessions, sandbox_relay
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import SANDBOX_ISOLATION_UNAVAILABLE

logger = structlog.get_logger(__name__)

Trial = RlEvaluationTrial
# A platform failure gets one more attempt with a new session.
MAX_ATTEMPTS = 2
# A rate-limited checkpoint (429) gets this many Retry-After waits before ending as checkpoint_busy.
MAX_CHECKPOINT_WAITS = 2
# A trial whose worker has said nothing for this long is lost: the activity's own limit (2100 s)
# plus a minute.
LOST_AFTER = timedelta(seconds=2160)
ADMISSIONS_RETRY = timedelta(seconds=60)
CHECKPOINT_RETRY_SECONDS = 5
MAX_CHECKPOINT_BYTES = 1024 * 1024
# Reasons a session's sweep cancels it for; the evaluation ends CANCELED with the same reason.
CANCEL_REASONS = frozenset(
    {"key_revoked", "unlocked", "environment_deleted", "release_removed"}
)
# A checkpoint that cannot be reached. The SSRF-safe session raises the builtin ConnectionError for a host
# that does not resolve or resolves to a private address, which is not a requests.ConnectionError.
_UNREACHABLE = (requests.ConnectionError, ConnectionError)
# A read of the answer that stopped: too slow, or the connection broke.
_READ_TIMEOUTS = (requests.Timeout, urllib3.exceptions.ReadTimeoutError, TimeoutError)
_READ_BROKEN = (
    requests.ConnectionError,
    urllib3.exceptions.ProtocolError,
    urllib3.exceptions.HTTPError,
    OSError,
)
# The speech tool is named by the environment's sandbox: ``say``, with underscores added when a
# world tool already has that name. Used only when the tool listing does not name it.
_SPEECH_NAME = re.compile(r"^say_*$")
# The activity's time_limit (simulate.tasks.rl_evaluations.play_rl_test_trial). A trial stops
# starting new work with enough left for its slowest last checkpoint turn and the judged terminal
# call, so it ends before the limit and a late write cannot follow a re-claim.
TRIAL_SECONDS = 2100
_TERMINAL_RESERVE_SECONDS = 360
DEFAULT_PROMPT = (
    "You are an agent helping a customer. Use the tools to act. {speech_line}"
    "When the conversation is over, call {terminal}."
)
CORPUS_SYSTEM_PROMPT = "Follow the instructions in the prompt carefully and provide your final answer directly."
CHECKPOINT_VISION_UNSUPPORTED = "checkpoint_vision_unsupported"
MAX_RETAINED_SCREENSHOTS = 3
_EARLIER_SCREENSHOT_PLACEHOLDER = "[earlier screenshot omitted]"
# 1x1 transparent PNG used for screen-environment vision preflight checks.
_PROBE_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_AUDIO_MARKER_RE = re.compile(r"^\s*\[audio clip,[^\]]*\]\s*$")

# Verbatim parity with alk/src/fi/alk/trainer_adapters/_core.py:clean_speech_text.
_REASONING_TAGS = ("think", "thought", "reasoning", "scratchpad", "reflection")
_TOOL_TAGS = ("tool_call", "function_call", "invoke")
_REASONING_PATTERNS = tuple(
    (
        f"</{tag}>",
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"^.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*$", re.IGNORECASE | re.DOTALL),
    )
    for tag in _REASONING_TAGS
)
_TOOL_PATTERNS = tuple(
    (
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"<{tag}(?:\s[^>]*)?>.*$", re.IGNORECASE | re.DOTALL),
    )
    for tag in _TOOL_TAGS
)


def clean_speech_text(text: str) -> str:
    """Strip reasoning blocks and unparsed tool markup before forwarding plain text to ``speech_tool``.

    Handles ``<think>``, ``<thought>``, ``<reasoning>``, ``<scratchpad>``, ``<reflection>``, ``<tool_call>``,
    ``<function_call>``, and ``<invoke>`` blocks (including unclosed or leading-close fragments). When a plain-text
    turn contains only reasoning/tool markup, the returned string is empty and the adapter ends the episode.
    """
    cleaned = text
    for close_tag, full_re, leading_re, unclosed_re in _REASONING_PATTERNS:
        cleaned = full_re.sub("", cleaned)
        if close_tag in cleaned.lower():
            cleaned = leading_re.sub("", cleaned)
        cleaned = unclosed_re.sub("", cleaned)
    for full_re, unclosed_re in _TOOL_PATTERNS:
        cleaned = full_re.sub("", cleaned)
        cleaned = unclosed_re.sub("", cleaned)
    return cleaned.strip()


class _Wait(Exception):
    """Not now: the trial goes back to pending until ``after``, no attempt spent."""

    def __init__(self, after: timedelta, *, busy: bool = False) -> None:
        super().__init__("wait")
        self.after = after
        self.busy = busy


class _PlatformFault(Exception):
    """The sandbox or the platform failed, not the checkpoint: another attempt, never a charge."""


ISOLATION_OUTAGE = SANDBOX_ISOLATION_UNAVAILABLE


class _Ungraded(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Stop(Exception):
    """The evaluation stops: its key was revoked, its lock unlocked, its credits ran out."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _CheckpointFault(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _code_for(reason: str) -> str:
    """The ungraded code a stopped evaluation's unplayed trials get."""
    return "canceled" if reason in CANCEL_REASONS else reason


def _state_for(reason: str) -> str:
    if reason in CANCEL_REASONS:
        return RlEvaluation.State.CANCELED
    return RlEvaluation.State.FAILED


# --- starting --------------------------------------------------------------------------------


def begin(evaluation: RlEvaluation, test_keys: list[str], unserved) -> None:
    """Start a policy_only evaluation, in its creating transaction: one pending trial per (test
    task, trial); a task a built sandbox said it cannot serve is ungraded at once."""
    now = timezone.now()
    evaluation.state = RlEvaluation.State.RUNNING
    evaluation.started_at = now
    evaluation.deadline_at = now + timedelta(
        seconds=int(settings.RL_TEST_EVALUATION_MAX_SECONDS)
    )
    evaluation.save(update_fields=["state", "started_at", "deadline_at"])
    Trial.no_workspace_objects.bulk_create(
        [
            Trial(
                evaluation=evaluation,
                task=task,
                trial_index=index,
                **(
                    {"state": Trial.State.UNGRADED, "ungraded_code": "task_unservable"}
                    if task in unserved
                    else {}
                ),
            )
            for task in test_keys
            for index in range(evaluation.trials)
        ]
    )
    evaluation_id = str(evaluation.id)
    transaction.on_commit(lambda: _kick(evaluation_id))


def _kick(evaluation_id: str) -> None:
    from simulate.tasks.rl_evaluations import advance_rl_test_evaluation

    try:
        advance_rl_test_evaluation.apply_async(
            args=[evaluation_id], task_id=f"rl-test-eval-advance-{evaluation_id}-start"
        )
    except Exception:
        # The 30-second schedule moves it along anyway.
        logger.exception("rl_test_evaluation_kick_failed", evaluation_id=evaluation_id)


# --- stopping --------------------------------------------------------------------------------


def stop_reason_of(evaluation: RlEvaluation) -> str | None:
    """Why the evaluation must stop now, or None: the sweep's own conditions, checked on the
    evaluation, so one between trials stops too."""
    from accounts.models.user import OrgApiKey
    from simulate.models.harness_versioning import HarnessLockedVersion

    now = timezone.now()
    if (
        evaluation.api_key_id is None
        or not OrgApiKey.no_workspace_objects.filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now),
            id=evaluation.api_key_id,
            enabled=True,
            deleted=False,
        ).exists()
    ):
        return "key_revoked"
    if evaluation.locked_version_id is not None:
        lock = (
            HarnessLockedVersion.no_workspace_objects.filter(
                id=evaluation.locked_version_id
            )
            .values("unlocked_at", "environment__deleted")
            .first()
        )
        if lock is None or lock["unlocked_at"] is not None:
            return "unlocked"
        if lock["environment__deleted"]:
            return "environment_deleted"
    elif evaluation.suite_release_id is None:
        return "release_removed"
    else:
        from simulate.models import HarnessSuiteRelease

        suite = (
            HarnessSuiteRelease.no_workspace_objects.select_related("environment")
            .filter(id=evaluation.suite_release_id)
            .first()
        )
        if suite is None or rl_sessions.is_ready_withheld(suite):
            return "release_removed"
    return None


def _begin_stop(evaluation: RlEvaluation, reason: str) -> None:
    """Mark the evaluation stopping: its unplayed trials are ungraded, and on a cancel its live
    sessions end. Trials still running finish on their own; ``advance`` then ends it."""
    evaluation.stop_reason = reason
    evaluation.save(update_fields=["stop_reason"])
    evaluation.trial_rows.filter(state=Trial.State.PENDING).update(
        state=Trial.State.UNGRADED, ungraded_code=_code_for(reason)
    )
    if reason in CANCEL_REASONS:
        rl_sessions.cancel_sessions(
            evaluation.test_sessions.all(),
            reason if reason != "release_removed" else "closed",
        )


# --- moving it along -------------------------------------------------------------------------


def counts(evaluation: RlEvaluation):
    from simulate.services.rl_evaluations import Counts

    result = Counts()
    for task, state, reward, code in evaluation.trial_rows.filter(
        state__in=(Trial.State.GRADED, Trial.State.UNGRADED)
    ).values_list("task", "state", "reward", "ungraded_code"):
        result.add(
            reward if state == Trial.State.GRADED else None,
            code,
            task_key=task,
        )
    return result


def _adopt(trial: Trial, session: RlSession) -> None:
    """A finished session's outcome is its trial's, whoever finished it; written only while the
    trial is still the claim that was read, so a worker that settled meanwhile wins."""
    if session.reward is not None:
        _fenced(
            trial,
            trial.claimed_at,
            state=Trial.State.GRADED,
            reward=session.reward,
            ungraded_code="",
        )
    else:
        _fenced(
            trial,
            trial.claimed_at,
            state=Trial.State.UNGRADED,
            ungraded_code="not_graded",
        )


def _recover_lost(trial: Trial) -> None:
    """Hand a lost worker's trial back. Fenced by the claim that was read: if the worker settles
    first, the trial keeps its outcome and its session is left alone."""
    session = trial.session
    if session is not None and session.finished_at is not None:
        _adopt(trial, session)
        return
    attempts = trial.attempts + 1
    if attempts < MAX_ATTEMPTS:
        recovered = _fenced(
            trial,
            trial.claimed_at,
            attempts=attempts,
            session=None,
            state=Trial.State.PENDING,
        )
    else:
        recovered = _fenced(
            trial,
            trial.claimed_at,
            attempts=attempts,
            session=None,
            state=Trial.State.UNGRADED,
            ungraded_code="worker_lost",
        )
    if recovered and session is not None:
        rl_sessions.cancel_sessions(
            RlSession.no_workspace_objects.filter(id=session.id), "closed"
        )


def advance(evaluation: RlEvaluation) -> None:
    """One step of a running policy_only evaluation, under its row lock: stop it if it must,
    recover lost workers, dispatch pending trials up to the parallelism, end it once done."""
    from simulate.services.rl_evaluations import _finalize

    now = timezone.now()
    if not evaluation.stop_reason:
        reason = stop_reason_of(evaluation)
        if reason is None and evaluation.deadline_at and now >= evaluation.deadline_at:
            reason = "evaluation_timeout"
        if reason is not None:
            _begin_stop(evaluation, reason)
    trials = evaluation.trial_rows
    for lost in trials.filter(
        state=Trial.State.RUNNING, claimed_at__lt=now - LOST_AFTER
    ).select_related("session"):
        _recover_lost(lost)
    if evaluation.stop_reason:
        # A trial a lost worker handed back is not played again once stopping.
        trials.filter(state=Trial.State.PENDING).update(
            state=Trial.State.UNGRADED, ungraded_code=_code_for(evaluation.stop_reason)
        )
        if not trials.filter(state=Trial.State.RUNNING).exists():
            _finalize(
                evaluation,
                _state_for(evaluation.stop_reason),
                counts(evaluation),
                evaluation.stop_reason,
            )
        return
    if settings.RL_ADMISSIONS_OPEN:
        free = min(
            int(settings.RL_TEST_EVALUATION_PARALLELISM)
            - trials.filter(state=Trial.State.RUNNING).count(),
            _org_room(evaluation.organization_id),
        )
        if free > 0:
            ready = trials.filter(
                Q(not_before__isnull=True) | Q(not_before__lte=now),
                state=Trial.State.PENDING,
            ).order_by("trial_index", "task")[:free]
            for trial in ready:
                trial.state, trial.claimed_at = Trial.State.RUNNING, now
                trial.save(update_fields=["state", "claimed_at"])
                trial_id, claimed = str(trial.id), now

                def _schedule(tid: str = trial_id, at: Any = claimed) -> None:
                    _dispatch(tid, at)

                transaction.on_commit(_schedule)
    if not trials.filter(state__in=(Trial.State.PENDING, Trial.State.RUNNING)).exists():
        from simulate.services.rl_evaluations import finalize_finished

        finalize_finished(evaluation, counts(evaluation))


def _org_room(organization_id) -> int:
    """How many more test trials the organization may run now. Taken under an organization
    lock held to the end of the caller's transaction, so two evaluations advancing at once
    cannot both take the last place."""
    from simulate.services.harness_agent_versions import advisory_xact_lock

    advisory_xact_lock(f"rl-test-trials-org:{organization_id}")
    running = Trial.no_workspace_objects.filter(
        evaluation__organization_id=organization_id, state=Trial.State.RUNNING
    ).count()
    return int(settings.RL_TEST_EVALUATION_ORG_SANDBOXES) - running


def _dispatch(trial_id: str, claimed_at: datetime) -> None:
    from temporalio.common import WorkflowIDConflictPolicy

    from simulate.tasks.rl_evaluations import play_rl_test_trial

    try:
        play_rl_test_trial.apply_async(
            args=[trial_id, claimed_at.isoformat()],
            task_id=f"rl-test-trial-{trial_id}-{int(claimed_at.timestamp() * 1000)}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except Exception:
        logger.exception("rl_test_trial_dispatch_failed", trial_id=trial_id)
        Trial.no_workspace_objects.filter(
            id=trial_id, state=Trial.State.RUNNING, claimed_at=claimed_at
        ).update(state=Trial.State.PENDING, claimed_at=None)


# --- one trial -------------------------------------------------------------------------------


def play_trial(trial_id: str, claimed_at: datetime) -> None:
    """Play one claimed trial. A repeat of the same dispatch finds it no longer claimed by
    ``claimed_at`` and does nothing; every write is fenced by the claim, so a worker that
    outlived its claim never overwrites the attempt that replaced it."""
    trial = (
        Trial.no_workspace_objects.select_related("evaluation", "session")
        .filter(id=trial_id, state=Trial.State.RUNNING, claimed_at=claimed_at)
        .first()
    )
    if trial is None:
        return
    evaluation = trial.evaluation
    try:
        last_start = _last_start(claimed_at)
        if time.monotonic() >= last_start:
            # The claim waited in the queue too long to fit a turn and the terminal call before
            # it counts as lost: hand it back now, no attempt spent.
            raise _Wait(timedelta(0))
        reward, code = _play(trial, evaluation, last_start)
        _settle(trial, claimed_at, reward=reward, code=code)
        # The episode is over: the sweep deletes its sandbox now, not after the idle timeout.
        _safe_close(trial)
    except _Wait as wait:
        session = trial.session
        updates: dict[str, Any] = {
            "state": Trial.State.PENDING,
            "claimed_at": None,
            "not_before": timezone.now() + wait.after,
            "session": None,
        }
        if wait.busy:
            updates["busy_waits"] = trial.busy_waits + 1
        if _fenced(trial, claimed_at, **updates) and session is not None:
            session.refresh_from_db(fields=["grading", "finished_at"])
            rl_sessions.emit_interrupted_usage(session)
        _safe_close(trial)
    except _Ungraded as ungraded:
        _settle(trial, claimed_at, reward=None, code=ungraded.code)
        _safe_close(trial)
    except _Stop as stop:
        session = trial.session
        if (
            _settle(trial, claimed_at, reward=None, code=_code_for(stop.reason))
            and session is not None
            and stop.reason != "release_removed"
        ):
            session.refresh_from_db(fields=["grading", "finished_at"])
            rl_sessions.emit_interrupted_usage(session)
        _safe_close(trial)
        _stop(evaluation.id, stop.reason)
    except Exception as exc:
        if not isinstance(exc, _PlatformFault):
            logger.exception("rl_test_trial_failed", trial_id=str(trial.id))
        evaluation.refresh_from_db(fields=["stop_reason"])
        if evaluation.stop_reason:
            _settle(
                trial, claimed_at, reward=None, code=_code_for(evaluation.stop_reason)
            )
        elif isinstance(exc, _PlatformFault) and exc.args[0] == ISOLATION_OUTAGE:
            _settle(trial, claimed_at, reward=None, code=ISOLATION_OUTAGE)
            _stop(evaluation.id, ISOLATION_OUTAGE)
        elif trial.attempts + 1 < MAX_ATTEMPTS:
            _fenced(
                trial,
                claimed_at,
                attempts=trial.attempts + 1,
                state=Trial.State.PENDING,
                claimed_at=None,
                session=None,
            )
        else:
            _fenced(
                trial,
                claimed_at,
                attempts=trial.attempts + 1,
                state=Trial.State.UNGRADED,
                reward=None,
                ungraded_code="sandbox_failed",
            )
        _safe_close(trial)
    finally:
        from simulate.services.rl_evaluations import advance_one

        try:
            advance_one(evaluation.id)
        except Exception:
            logger.exception(
                "rl_test_evaluation_advance_failed", evaluation_id=str(evaluation.id)
            )


def _fenced(trial: Trial, claim: datetime | None, /, **fields: Any) -> bool:
    """Write ``fields`` only while the trial is still the claim ``claim``; False when another
    attempt holds it (the write is dropped). ``fields`` may itself reset ``claimed_at``."""
    written = Trial.no_workspace_objects.filter(
        id=trial.id, state=Trial.State.RUNNING, claimed_at=claim
    ).update(**fields)
    if not written:
        logger.warning("rl_test_trial_write_dropped", trial_id=str(trial.id))
    return bool(written)


def _settle(
    trial: Trial, claimed_at: datetime, *, reward: float | None, code: str | None
) -> bool:
    if reward is not None:
        return _fenced(
            trial,
            claimed_at,
            state=Trial.State.GRADED,
            reward=reward,
            ungraded_code="",
            session=trial.session,
        )
    return _fenced(
        trial,
        claimed_at,
        state=Trial.State.UNGRADED,
        reward=None,
        ungraded_code=code or "not_graded",
        session=trial.session,
    )


def _close(trial: Trial) -> None:
    if trial.session is not None:
        rl_sessions.close_session(trial.session)


def _safe_close(trial: Trial) -> None:
    try:
        _close(trial)
    except Exception:
        logger.exception("rl_test_trial_close_failed", trial_id=str(trial.id))


def _stop(evaluation_id, reason: str) -> None:
    with transaction.atomic():
        evaluation = (
            RlEvaluation.no_workspace_objects.select_for_update()
            .filter(id=evaluation_id, state=RlEvaluation.State.RUNNING)
            .first()
        )
        if evaluation is not None and not evaluation.stop_reason:
            _begin_stop(evaluation, reason)


def _playable(evaluation: RlEvaluation) -> rl_sessions.Playable:
    lock = evaluation.locked_version
    if lock is not None:
        return rl_sessions.Playable.of(lock)
    if evaluation.suite_release is None or rl_sessions.is_ready_withheld(
        evaluation.suite_release
    ):
        raise _Stop("release_removed")
    return rl_sessions.Playable.of_release(evaluation.suite_release)


def _touch(session: RlSession) -> RlSession:
    """Keep the session alive; a session that ended is a stop when the sweep cancelled it for
    its key or lock, and a platform fault otherwise."""
    try:
        rl_sessions.touch_session(session)
    except HostedHarnessError as exc:
        session.refresh_from_db()
        if session.cancel_reason in CANCEL_REASONS:
            raise _Stop(session.cancel_reason) from exc
        raise _PlatformFault(exc.code) from exc
    session.refresh_from_db()
    return session


def _open(trial: Trial, evaluation: RlEvaluation, playable) -> RlSession:
    """A new session for this attempt. A claimed trial never carries one: every wait and retry
    hands the trial back with its session cleared."""
    try:
        session = rl_sessions.open_session_for(
            playable,
            organization=evaluation.organization,
            api_key=evaluation.api_key,
            test_evaluation=evaluation,
        )
    except HostedHarnessError as exc:
        if exc.code == "rl_admissions_closed":
            raise _Wait(ADMISSIONS_RETRY) from exc
        if exc.code == "out_of_credits":
            raise _Stop("out_of_credits") from exc
        raise
    trial.session = session
    Trial.no_workspace_objects.filter(
        id=trial.id, state=Trial.State.RUNNING, claimed_at=trial.claimed_at
    ).update(session=session)
    return session


def _boot(session: RlSession) -> RlSession:
    try:
        ready = rl_sessions.ensure_booting(session)
    except HostedHarnessError as exc:
        if exc.code in {"rl_session_limit", "sandbox_capacity_full"}:
            raise _Wait(timedelta(seconds=rl_sessions.CAPACITY_RETRY_SECONDS)) from exc
        if exc.code == "rl_admissions_closed":
            raise _Wait(ADMISSIONS_RETRY) from exc
        if exc.code == "out_of_credits":
            raise _Stop("out_of_credits") from exc
        raise _PlatformFault(exc.code) from exc
    while not ready:
        time.sleep(rl_sessions.STARTING_RETRY_SECONDS)
        session = _touch(session)
        ready = session.state == RlSession.State.READY
    # The relay addresses the sandbox the boot recorded on the row.
    return _touch(session)


def _relay(session, method: str, path: str, body: bytes = b"", query: str = ""):
    try:
        status, content, _ = rl_sessions.relay_buffered(
            session, method, path, body, query=query
        )
    except HostedHarnessError as exc:
        raise _PlatformFault(exc.code) from exc
    return status, content


def _json_of(status: int, content: bytes) -> Any:
    if not 200 <= status < 300:
        raise _PlatformFault(f"sandbox_status_{status}")
    try:
        return json.loads(content)
    except ValueError as exc:
        raise _PlatformFault("sandbox_bad_answer") from exc


def _audio_format(mime_type: str | None) -> str:
    lower = str(mime_type or "audio/wav").strip().lower()
    if lower in ("audio/wav", "audio/x-wav", "audio/wave"):
        return "wav"
    if lower in ("audio/mpeg", "audio/mp3"):
        return "mp3"
    if "/" in lower:
        return lower.split("/", 1)[1]
    return "wav"


def _strip_audio_marker(text: str) -> str:
    """Remove Track C's fallback audio marker text (``[audio clip, ...]``)."""
    if not text:
        return ""
    lines = [line for line in text.splitlines() if not _AUDIO_MARKER_RE.match(line)]
    return "\n".join(lines).strip()


def _block_to_media_part(block: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a single ORS media block (image or audio-carrying text block) to an OpenAI content part."""
    block_type = str(block.get("type") or "").strip().lower()
    if block_type == "image":
        raw_data = str(block.get("data") or "").strip()
        if not raw_data:
            return None
        if raw_data.startswith("data:"):
            url = raw_data
        else:
            mime = (
                str(
                    block.get("mimeType") or block.get("mime_type") or "image/png"
                ).strip()
                or "image/png"
            )
            url = f"data:{mime};base64,{raw_data}"
        return {"type": "image_url", "image_url": {"url": url}}
    detail = block.get("detail")
    if isinstance(detail, dict):
        audio = detail.get("futureagi_audio")
        if isinstance(audio, dict):
            raw_audio = str(audio.get("data") or "").strip()
            if raw_audio:
                return {
                    "type": "input_audio",
                    "input_audio": {
                        "data": raw_audio,
                        "format": _audio_format(
                            audio.get("mimeType") or audio.get("mime_type")
                        ),
                    },
                }
    if block_type == "audio":
        raw_audio = str(block.get("data") or "").strip()
        if raw_audio:
            return {
                "type": "input_audio",
                "input_audio": {
                    "data": raw_audio,
                    "format": _audio_format(
                        block.get("mimeType") or block.get("mime_type")
                    ),
                },
            }
    return None


def _blocks_to_openai_content(
    blocks: list[Any] | None, *, text_separator: str = "\n\n"
) -> str | list[dict[str, Any]]:
    """Convert ORS blocks into either a plain string (when text-only, preserving exact
    legacy request bodies) or a list of OpenAI multimodal content parts (stripping audio
    fallback marker text)."""
    raw_blocks = [b for b in (blocks or []) if isinstance(b, dict)]
    parts: list[dict[str, Any]] = []
    text_only_pieces: list[str] = []
    has_media = False
    for block in raw_blocks:
        media_part = _block_to_media_part(block)
        if media_part is not None:
            has_media = True
            parts.append(media_part)
            continue
        raw_text = str(block.get("text") or "")
        cleaned = _strip_audio_marker(raw_text)
        if raw_text and not cleaned and _AUDIO_MARKER_RE.match(raw_text):
            continue
        text_only_pieces.append(raw_text)
        if cleaned:
            parts.append({"type": "text", "text": cleaned})
    if not has_media:
        return text_separator.join(text_only_pieces)
    return parts


def _media_parts_of(answer: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extract OpenAI media content parts (``image_url`` / ``input_audio``) from an ORS tool answer."""
    if not answer or not answer.get("ok"):
        return []
    output = answer.get("output") or {}
    parts: list[dict[str, Any]] = []
    for block in output.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        media_part = _block_to_media_part(block)
        if media_part is not None:
            parts.append(media_part)
    return parts


def _trim_screenshot_history(
    messages: list[dict[str, Any]],
    *,
    max_screenshots: int = MAX_RETAINED_SCREENSHOTS,
) -> list[dict[str, Any]]:
    """Keep all initial prompt images (message 1) and the last ``max_screenshots``
    subsequent screenshots, replacing older screenshots with a short text placeholder."""
    image_positions: list[tuple[int, int]] = []
    for msg_idx, msg in enumerate(messages):
        if msg.get("role") != "user" or msg_idx == 1:
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part_idx, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "image_url":
                image_positions.append((msg_idx, part_idx))
    if len(image_positions) <= max_screenshots:
        return messages
    drop_positions = set(
        image_positions[:-max_screenshots] if max_screenshots > 0 else image_positions
    )
    trimmed: list[dict[str, Any]] = []
    for msg_idx, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list):
            trimmed.append(msg)
            continue
        new_content = [
            {"type": "text", "text": _EARLIER_SCREENSHOT_PLACEHOLDER}
            if (msg_idx, part_idx) in drop_positions
            else part
            for part_idx, part in enumerate(content)
        ]
        trimmed.append({**msg, "content": new_content})
    return trimmed


def _is_screen_environment(playable: rl_sessions.Playable) -> bool:
    """True when the playable runs a visual screen/browser/desktop surface requiring vision."""
    if playable.lock is not None:
        from simulate.services.browser_surface import detect_surface_kind
        from simulate.services.hosted_harness import authored_contract_data

        environment = playable.lock.environment
        payload = getattr(environment, "payload", None)
        contract = authored_contract_data(environment)
        if detect_surface_kind(payload, contract=contract, is_payload=True) in (
            "browser",
            "desktop",
        ):
            return True
    env_rel = getattr(playable, "environment_release", None)
    manifest = getattr(env_rel, "manifest", None) if env_rel is not None else None
    if isinstance(manifest, dict):
        if str(manifest.get("surface") or "").strip().lower() in ("browser", "desktop"):
            return True
        needs = manifest.get("environment_needs") or []
        if isinstance(needs, (list, tuple)) and any(
            str(item).strip().lower() in ("browser", "desktop") for item in needs
        ):
            return True
    return False


def _text_of(answer: dict[str, Any] | None) -> str:
    if answer is None:
        return json.dumps({"error": "tool_failed"})
    if not answer.get("ok"):
        return json.dumps(
            {"error": answer.get("error"), "reason": answer.get("reason")}
        )
    output = answer.get("output") or {}
    pieces: list[str] = []
    for block in output.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        if _block_to_media_part(block) is not None:
            continue
        raw_text = str(block.get("text") or "")
        if _AUDIO_MARKER_RE.match(raw_text):
            continue
        pieces.append(raw_text)
    return "\n".join(pieces)


def _finished(answer: dict[str, Any] | None) -> bool:
    return bool(
        answer and answer.get("ok") and (answer.get("output") or {}).get("finished")
    )


def _mark_checkpoint_asked(trial: Trial) -> None:
    """Record, once, that the checkpoint was sent this trial's test prompt: from then on the
    evaluation's place under the caps is never given back."""
    if trial.checkpoint_asked_at is None:
        trial.checkpoint_asked_at = timezone.now()
        Trial.no_workspace_objects.filter(
            id=trial.id, checkpoint_asked_at__isnull=True
        ).update(checkpoint_asked_at=trial.checkpoint_asked_at)


def _message_parts(message: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """The content and tool calls of a checkpoint message, or ``checkpoint_bad_output`` when its
    shape is not a chat completion's: the trainer's side, never a platform failure."""
    raw_calls = message.get("tool_calls")
    if raw_calls is not None and not isinstance(raw_calls, list):
        raise _CheckpointFault("checkpoint_bad_output")
    calls = [call for call in raw_calls or [] if isinstance(call, dict)]
    for call in calls:
        function = call.get("function")
        if function is not None and not isinstance(function, dict):
            raise _CheckpointFault("checkpoint_bad_output")
        arguments = (function or {}).get("arguments")
        if arguments is not None and not isinstance(arguments, str):
            raise _CheckpointFault("checkpoint_bad_output")
    try:
        # The message is sent back on the next turn, so it must encode.
        json.dumps(message)
    except (ValueError, TypeError, RecursionError) as exc:
        raise _CheckpointFault("checkpoint_bad_output") from exc
    return message.get("content"), calls


def _arguments(function: dict[str, Any]) -> dict[str, Any] | None:
    """A tool call's arguments, or None when they do not parse to an object."""
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (ValueError, RecursionError):
        return None
    return arguments if isinstance(arguments, dict) else None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    return ""


class _Episode:
    """One episode's relay: each call numbered, recorded on the session, replay-safe."""

    def __init__(self, trial: Trial, session: RlSession, name: str) -> None:
        self.trial, self.session, self.name, self.calls = trial, session, name, 0

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        self.session = _touch(self.session)
        body = json.dumps(
            {
                "name": tool,
                "input": arguments,
                # Replaying the same id replays the stored result rather than acting twice.
                "task_id": str(
                    uuid.uuid5(self.trial.id, f"{self.trial.attempts}:{self.calls}")
                ),
            }
        ).encode()
        if len(body) > sandbox_relay.MAX_REQUEST_BYTES:
            raise _CheckpointFault("checkpoint_bad_output")
        self.calls += 1
        status, content = _relay(self.session, "POST", f"{self.name}/call", body)
        if status != 200:
            raise _PlatformFault(f"sandbox_status_{status}")
        rl_sessions.record_call(self.session.id, body, content)
        return rl_sessions._answer_of(content)


def _set_raw_socket_timeout(response, remaining: float) -> None:
    raw = getattr(response, "raw", None)
    conn = getattr(raw, "_connection", None)
    sock = getattr(conn, "sock", None)
    if sock is None:
        fp = getattr(raw, "_fp", None)
        sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(max(0.001, remaining))


@contextlib.contextmanager
def _deadline_guard(http, deadline: float):
    """Enforce one monotonic total deadline across connect, TLS, headers, and body by
    shutting down and closing any in-flight connection socket the moment ``deadline`` expires."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise requests.Timeout("checkpoint deadline exceeded")
    aborted = threading.Event()
    lock = threading.Lock()
    conns: list[Any] = []
    restores: list[tuple[Any, str, Any]] = []

    def _abort() -> None:
        aborted.set()
        with lock:
            snapshot = list(conns)
        for conn in snapshot:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    if isinstance(http, requests.Session):
        wrapped_pools: set[int] = set()

        def _wrap_pool(pool):
            if id(pool) in wrapped_pools:
                return pool
            wrapped_pools.add(id(pool))
            orig_get_conn = pool._get_conn

            def _tracked_get_conn(timeout=None):
                if aborted.is_set():
                    raise requests.Timeout("checkpoint deadline exceeded")
                conn = orig_get_conn(timeout=timeout)
                with lock:
                    conns.append(conn)
                if aborted.is_set():
                    _abort()
                    raise requests.Timeout("checkpoint deadline exceeded")
                return conn

            pool._get_conn = _tracked_get_conn
            restores.append((pool, "_get_conn", orig_get_conn))
            return pool

        for adapter in http.adapters.values():
            if hasattr(adapter, "get_connection_with_tls_context"):
                orig_get_pool = adapter.get_connection_with_tls_context

                def _tracked_get_pool(*args, _orig=orig_get_pool, **kwargs):
                    return _wrap_pool(_orig(*args, **kwargs))

                adapter.get_connection_with_tls_context = _tracked_get_pool
                restores.append(
                    (adapter, "get_connection_with_tls_context", orig_get_pool)
                )

    timer = threading.Timer(remaining, _abort)
    timer.daemon = True
    timer.start()
    try:
        yield aborted
    finally:
        timer.cancel()
        for obj, attr, orig in reversed(restores):
            setattr(obj, attr, orig)


def _post_bounded(http, url: str, *, deadline: float, aborted=None, **kwargs):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or (aborted is not None and aborted.is_set()):
        raise requests.Timeout("checkpoint deadline exceeded")
    try:
        response = http.post(
            url,
            timeout=(min(10.0, remaining), remaining),
            allow_redirects=False,
            stream=True,
            **kwargs,
        )
    except requests.RequestException as exc:
        if (aborted is not None and aborted.is_set()) or time.monotonic() >= deadline:
            raise requests.Timeout("checkpoint deadline exceeded") from exc
        raise
    if (aborted is not None and aborted.is_set()) or time.monotonic() >= deadline:
        response.close()
        raise requests.Timeout("checkpoint deadline exceeded")
    return response


def _read_bounded(response, deadline: float, max_bytes: int, *, aborted=None) -> bytes:
    chunks: list[bytes] = []
    total = 0
    raw = getattr(response, "raw", None)
    reader = getattr(raw, "read1", None) or getattr(raw, "read", None)
    if not callable(reader):
        raise _CheckpointFault("checkpoint_unreadable")
    is_read1 = hasattr(raw, "read1")
    while total <= max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (aborted is not None and aborted.is_set()):
            raise requests.Timeout("checkpoint response deadline exceeded")
        if is_read1:
            _set_raw_socket_timeout(response, remaining)
        read_size = min(8192, max_bytes + 1 - total)
        try:
            chunk = reader(read_size, decode_content=True)
        except requests.ConnectionError as exc:
            cause = exc.__cause__ or (exc.args[0] if exc.args else None)
            if (
                isinstance(cause, _READ_TIMEOUTS)
                or (aborted is not None and aborted.is_set())
                or time.monotonic() >= deadline
            ):
                raise requests.Timeout("checkpoint response deadline exceeded") from exc
            raise
        except (*_READ_BROKEN, OSError) as exc:
            if (
                aborted is not None and aborted.is_set()
            ) or time.monotonic() >= deadline:
                raise requests.Timeout("checkpoint response deadline exceeded") from exc
            raise
        if (aborted is not None and aborted.is_set()) or time.monotonic() >= deadline:
            raise requests.Timeout("checkpoint response deadline exceeded")
        if not chunk:
            break
        total += len(chunk)
        chunks.append(chunk)
        if not is_read1 and len(chunk) < read_size:
            break
    return b"".join(chunks)


def _ask(
    evaluation: RlEvaluation, key: str, trial: Trial, messages, tools
) -> dict[str, Any]:
    """One checkpoint turn: its assistant message, or the fault that ends the trial."""
    from agentcc.services.url_safety import build_ssrf_safe_session

    turn_timeout = float(settings.RL_TEST_EVALUATION_CHECKPOINT_TIMEOUT_SECONDS)
    last = "checkpoint_unreachable"
    busy: timedelta | None = None
    with build_ssrf_safe_session(
        "the checkpoint endpoint is not a public address"
    ) as http:
        for attempt in range(2):
            if attempt:
                time.sleep(CHECKPOINT_RETRY_SECONDS)
            deadline = time.monotonic() + turn_timeout
            try:
                with _deadline_guard(http, deadline) as aborted:
                    try:
                        response = _post_bounded(
                            http,
                            f"{evaluation.policy_base_url}/chat/completions",
                            deadline=deadline,
                            aborted=aborted,
                            json={
                                "model": evaluation.policy_model,
                                "messages": messages,
                                "tools": tools,
                                "tool_choice": "auto",
                            },
                            headers={"Authorization": f"Bearer {key}"},
                        )
                    except _UNREACHABLE:
                        busy = None
                        last = "checkpoint_unreachable"
                        continue
                    except requests.Timeout:
                        busy = None
                        last = "checkpoint_timeout"
                        continue
                    try:
                        if response.status_code == 429:
                            busy = _retry_after(response)
                            continue
                        if response.status_code >= 500:
                            busy = None
                            last = "checkpoint_unreachable"
                            continue
                        if response.status_code >= 300:
                            raise _CheckpointFault("checkpoint_refused")
                        try:
                            raw = _read_bounded(
                                response,
                                deadline,
                                MAX_CHECKPOINT_BYTES,
                                aborted=aborted,
                            )
                        except _READ_TIMEOUTS as exc:
                            raise _CheckpointFault("checkpoint_timeout") from exc
                        except _READ_BROKEN as exc:
                            if aborted.is_set() or time.monotonic() >= deadline:
                                raise _CheckpointFault("checkpoint_timeout") from exc
                            raise _CheckpointFault("checkpoint_unreachable") from exc
                    finally:
                        response.close()
            except requests.Timeout:
                busy = None
                last = "checkpoint_timeout"
                continue
            if len(raw) > MAX_CHECKPOINT_BYTES:
                raise _CheckpointFault("checkpoint_bad_output")
            try:
                message = json.loads(raw)["choices"][0]["message"]
            except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
                raise _CheckpointFault("checkpoint_bad_output") from exc
            if not isinstance(message, dict):
                raise _CheckpointFault("checkpoint_bad_output")
            return message
    if busy is not None:
        raise _Wait(busy, busy=True)
    raise _CheckpointFault(last)


def _preflight(
    evaluation: RlEvaluation, key: str, *, requires_vision: bool = False
) -> str | None:
    """One tiny completion before the first sandbox boots: None when the checkpoint answers,
    else the code the evaluation stops with. A 400 or 422 still proves it is up (some servers
    refuse ``max_tokens``); the real turns judge its answers. When ``requires_vision`` is true,
    sends a 1x1 PNG probe and refuses with ``checkpoint_vision_unsupported`` if the policy
    rejects image input (never grading a blind model)."""
    from agentcc.services.url_safety import build_ssrf_safe_session

    turn_timeout = float(settings.RL_TEST_EVALUATION_CHECKPOINT_TIMEOUT_SECONDS)
    busy: timedelta | None = None
    probe_content: Any = (
        [
            {"type": "text", "text": "ping"},
            {"type": "image_url", "image_url": {"url": _PROBE_PNG_DATA_URI}},
        ]
        if requires_vision
        else "ping"
    )
    with build_ssrf_safe_session(
        "the checkpoint endpoint is not a public address"
    ) as http:
        for attempt in range(2):
            if attempt:
                time.sleep(CHECKPOINT_RETRY_SECONDS)
            deadline = time.monotonic() + turn_timeout
            try:
                with _deadline_guard(http, deadline) as aborted:
                    payload: dict[str, Any] = {
                        "model": evaluation.policy_model,
                        "messages": [{"role": "user", "content": probe_content}],
                        "max_tokens": 1,
                    }
                    response = _post_bounded(
                        http,
                        f"{evaluation.policy_base_url}/chat/completions",
                        deadline=deadline,
                        aborted=aborted,
                        json=payload,
                        headers={"Authorization": f"Bearer {key}"},
                    )
                    status = response.status_code
                    busy = _retry_after(response) if status == 429 else None
                    response.close()
                    if requires_vision and status in (400, 422):
                        # Re-probe without max_tokens so a server that only dislikes
                        # max_tokens passes, while one rejecting image_url fails cleanly.
                        retry_payload = {
                            "model": evaluation.policy_model,
                            "messages": [{"role": "user", "content": probe_content}],
                        }
                        retry_resp = _post_bounded(
                            http,
                            f"{evaluation.policy_base_url}/chat/completions",
                            deadline=deadline,
                            aborted=aborted,
                            json=retry_payload,
                            headers={"Authorization": f"Bearer {key}"},
                        )
                        status = retry_resp.status_code
                        busy = _retry_after(retry_resp) if status == 429 else None
                        retry_resp.close()
                        if status in (400, 422):
                            return CHECKPOINT_VISION_UNSUPPORTED
            except (*_UNREACHABLE, requests.Timeout):
                busy = None
                continue
            if status < 300 or (not requires_vision and status in (400, 422)):
                return None
            if status == 429 or status >= 500:
                continue
            return "checkpoint_refused"
    if busy is not None:
        raise _Wait(busy, busy=True)
    return "checkpoint_unreachable"


def _retry_after(response) -> timedelta:
    """How long a rate-limited checkpoint asks us to wait: its ``Retry-After`` seconds, kept
    between 5 s and 5 min; 30 s when it names none (or names a date)."""
    try:
        seconds = int(response.headers.get("Retry-After", ""))
    except ValueError:
        seconds = 30
    return timedelta(seconds=min(max(seconds, 5), 300))


def _last_start(claimed_at: datetime) -> float:
    """The latest monotonic time a new checkpoint turn or tool call may start. Measured from the
    claim, as the lost timer is, so time spent waiting in the queue counts: the slowest turn (two
    attempts at the full read timeout, plus the pause) and the terminal call still end within
    TRIAL_SECONDS of the claim, before LOST_AFTER re-queues it."""
    turn = 2 * (10 + int(settings.RL_TEST_EVALUATION_CHECKPOINT_TIMEOUT_SECONDS)) + 5
    left = (claimed_at - timezone.now()).total_seconds() + TRIAL_SECONDS
    return time.monotonic() + left - turn - _TERMINAL_RESERVE_SECONDS


def _speech_of(listing: dict[str, Any], tools: list[dict[str, Any]]) -> str | None:
    """The tool that speaks to the simulated customer, or None when the episode has no customer.
    The listing's ``speech_tool`` when it names one; else the tool the sandbox names ``say``."""
    named = listing.get("speech_tool")
    if isinstance(named, dict):
        named = named.get("name")
    if isinstance(named, str) and named:
        return named
    # The sandbox lists the speech tool after the world's tools, so a world tool that happens to
    # match the name comes first: take the last match.
    return next(
        (
            tool["function"]["name"]
            for tool in reversed(tools)
            if _SPEECH_NAME.match(str((tool.get("function") or {}).get("name") or ""))
            and ((tool.get("function") or {}).get("parameters") or {}).get("required")
            == ["message"]
        ),
        None,
    )


def system_prompt_for(
    agent_prompt: str | None,
    listing: dict[str, Any],
    *,
    speech: str | None,
    terminal: str,
    terminal_arg: str | None,
) -> str:
    """The system prompt a checkpoint is evaluated under.

    The caller's own ``agent_prompt`` wins. Otherwise it is the environment's agent brief when the
    tool listing serves one (``agent_brief``: the agent's role, the world's clock, its policy),
    then how to speak and end, in the words agent-learning-kit's trainer adapter trains under
    (``fi/alk/trainer_adapters/trl.py`` ``_default_system_prompt``; the two strings are pinned in
    both repos' tests).

    One difference from the kit remains: an episode that takes its answer in the terminal call
    *and* publishes a speech tool gets the customer line here, and the corpus line in the kit
    (which looks at the terminal argument alone).
    """
    if agent_prompt:
        return agent_prompt
    if terminal_arg is not None and speech is None:
        how = CORPUS_SYSTEM_PROMPT
    else:
        how = DEFAULT_PROMPT.format(
            speech_line=(
                f"Speak to the customer only by calling {speech}. " if speech else ""
            ),
            terminal=terminal,
        )
    brief = str(listing.get("agent_brief") or "").strip()
    return f"{brief}\n\n{how}" if brief else how


def _play(
    trial: Trial, evaluation: RlEvaluation, last_start: float
) -> tuple[float | None, str | None]:
    """Play the trial to its graded reward; raises for anything that is not one. No new turn
    or tool call starts after ``last_start`` (monotonic)."""
    evaluation.refresh_from_db(fields=["state", "stop_reason", "deadline_at"])
    if evaluation.state != RlEvaluation.State.RUNNING or evaluation.stop_reason:
        raise _Ungraded(_code_for(evaluation.stop_reason or "canceled"))
    if evaluation.deadline_at and timezone.now() >= evaluation.deadline_at:
        raise _Ungraded("evaluation_timeout")
    if (reason := stop_reason_of(evaluation)) is not None:
        raise _Stop(reason)
    if not settings.RL_ADMISSIONS_OPEN:
        raise _Wait(ADMISSIONS_RETRY)
    playable = _playable(evaluation)
    try:
        rl_sessions.require_rl_usage(playable.lock, evaluation.organization_id)
    except HostedHarnessError as exc:
        if exc.code == "out_of_credits":
            raise _Stop("out_of_credits") from exc
        raise
    secret = HostedHarnessSecret.no_workspace_objects.filter(
        organization_id=evaluation.organization_id, name=evaluation.policy_secret
    ).first()
    if not evaluation.policy_secret or secret is None:
        raise _PlatformFault("policy_key_missing")
    key = secret.get_value()
    if not evaluation.trial_rows.filter(state=Trial.State.GRADED).exists():
        # Until one trial is graded, prove the checkpoint answers before booting a sandbox:
        # a checkpoint that is down fails the evaluation now, with nothing booted.
        requires_vision = _is_screen_environment(playable)
        try:
            if (
                fault := _preflight(evaluation, key, requires_vision=requires_vision)
            ) is not None:
                raise _Stop(fault)
        except _Wait as wait:
            if wait.busy and trial.busy_waits >= MAX_CHECKPOINT_WAITS:
                raise _Stop("checkpoint_busy") from None
            raise

    session = _open(trial, evaluation, playable)
    try:
        vetted = rl_sessions.check_create(
            {"task_spec": trial.task}, playable, test_task=True
        )
    except HostedHarnessError as exc:
        if exc.code == "task_unservable":
            raise _Ungraded("task_unservable") from exc
        raise
    session = _boot(session)
    status, content = _relay(session, "POST", "create", json.dumps(vetted).encode())
    if status == 400:
        # The sandbox refuses a task it cannot serve as a real episode.
        raise _Ungraded("task_unservable")
    _json_of(status, content)
    rl_sessions.record_start(session, vetted, playable, split="test")
    name = playable.name
    prompt = _json_of(*_relay(session, "GET", f"{name}/prompt"))
    listing = _json_of(
        *_relay(session, "GET", f"{name}/task_tools", query="format=openai")
    )
    tools = list(listing.get("tools") or [])
    terminal_spec = listing.get("terminal_tool") or {}
    terminal = str(terminal_spec.get("name") or "")
    raw_terminal_arg = terminal_spec.get("arg")
    terminal_arg = (
        str(raw_terminal_arg).strip() or None
        if isinstance(raw_terminal_arg, str)
        else None
    )
    if not terminal:
        raise _PlatformFault("no_terminal_tool")
    speech = _speech_of(listing, tools)
    prompt_content = _blocks_to_openai_content(prompt, text_separator="\n\n")
    # An episode with a simulated customer (it publishes a speech tool) opens with the
    # customer's first line, so a customer turn has already run.
    customer_spoke = speech is not None
    if customer_spoke:
        rl_sessions.mark_customer_turn(session)
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": system_prompt_for(
                evaluation.agent_prompt,
                listing,
                speech=speech,
                terminal=terminal,
                terminal_arg=terminal_arg,
            ),
        },
        {"role": "user", "content": prompt_content},
    ]
    episode = _Episode(trial, session, name)
    began = time.monotonic()
    finished = False
    for _turn in range(int(settings.RL_TEST_EVALUATION_MAX_TURNS)):
        if time.monotonic() - began > int(settings.RL_TEST_EVALUATION_EPISODE_SECONDS):
            break
        if time.monotonic() >= last_start or (
            evaluation.deadline_at and timezone.now() >= evaluation.deadline_at
        ):
            if customer_spoke:
                episode.call(terminal, {terminal_arg: ""} if terminal_arg else {})
            raise _Ungraded("evaluation_timeout")
        episode.session = _touch(episode.session)
        _mark_checkpoint_asked(trial)
        try:
            outbound_messages = _trim_screenshot_history(messages)
            try:
                message = _ask(evaluation, key, trial, outbound_messages, tools)
            except _Wait as wait:
                if wait.busy and trial.busy_waits >= MAX_CHECKPOINT_WAITS:
                    raise _CheckpointFault("checkpoint_busy") from None
                raise
            content, tool_calls = _message_parts(message)
            messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    **({"tool_calls": tool_calls} if tool_calls else {}),
                }
            )
            if not tool_calls:
                text = _content_text(content)
                if speech:
                    if not text.strip():
                        break
                    answer = episode.call(speech, {"message": text})
                    if not customer_spoke:
                        customer_spoke = True
                        rl_sessions.mark_customer_turn(episode.session)
                    if _finished(answer):
                        finished = True
                        break
                    reply_media = _media_parts_of(answer)
                    reply_text = _text_of(answer)
                    if reply_media:
                        user_parts: list[dict[str, Any]] = []
                        if reply_text:
                            user_parts.append({"type": "text", "text": reply_text})
                        user_parts.extend(reply_media)
                        messages.append({"role": "user", "content": user_parts})
                    else:
                        messages.append({"role": "user", "content": reply_text})
                    continue
                if terminal_arg is not None:
                    cleaned = clean_speech_text(text)
                    answer = episode.call(terminal, {terminal_arg: cleaned})
                    if not _finished(answer):
                        raise _PlatformFault("terminal_not_finished")
                    finished = True
                    break
                break
            turn_media_parts: list[dict[str, Any]] = []
            for call in tool_calls:
                if time.monotonic() >= last_start or (
                    evaluation.deadline_at and timezone.now() >= evaluation.deadline_at
                ):
                    if customer_spoke:
                        episode.call(
                            terminal, {terminal_arg: ""} if terminal_arg else {}
                        )
                    raise _Ungraded("evaluation_timeout")
                function = call.get("function") or {}
                tool = str(function.get("name") or "")
                arguments = _arguments(function)
                if arguments is None:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "content": json.dumps({"error": "invalid_arguments"}),
                        }
                    )
                    continue
                answer = episode.call(tool, arguments)
                if tool == speech and not customer_spoke:
                    customer_spoke = True
                    rl_sessions.mark_customer_turn(episode.session)
                if _finished(answer):
                    finished = True
                    break
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": _text_of(answer),
                    }
                )
                turn_media_parts.extend(_media_parts_of(answer))
            if not finished and turn_media_parts:
                messages.append({"role": "user", "content": turn_media_parts})
        except _CheckpointFault as fault:
            if customer_spoke:
                # A customer turn ran, so the episode is charged once; its reward is not
                # the checkpoint's, so it is not counted.
                episode.call(terminal, {terminal_arg: ""} if terminal_arg else {})
            raise _Ungraded(fault.code) from fault
        if finished:
            break
    if not finished:
        # The rollout ended (the model stopped, or a limit was reached): the world grades what
        # happened, as for a trainer's rollout that ran out of turns.
        answer = episode.call(terminal, {terminal_arg: ""} if terminal_arg else {})
        if not _finished(answer):
            raise _PlatformFault("terminal_not_finished")
    session = episode.session
    session.refresh_from_db(fields=["finished_at", "reward"])
    if session.finished_at is None:
        raise _PlatformFault("episode_not_recorded")
    return (
        (session.reward, None) if session.reward is not None else (None, "not_graded")
    )


__all__ = [
    "CHECKPOINT_VISION_UNSUPPORTED",
    "CORPUS_SYSTEM_PROMPT",
    "advance",
    "begin",
    "clean_speech_text",
    "counts",
    "play_trial",
    "stop_reason_of",
]
